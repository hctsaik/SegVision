"""Phase 1 + 2 journeys A–D through NativeApp, the production UI and FakeBackend."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import pytest
from nativeapp_grant_fixture import folder_grant_manager
from PIL import Image
from test_desktop_annotation_loop import ROOT, UI, _free_port, _launch_chromium, _stop, _wait_http


def _capture(page, name):
    where = os.environ.get("SEGVISION_P12_SCREENSHOTS")
    if where:
        page.screenshot(path=Path(where) / f"local-{name}.png")


def _post(page, suffix, action, op=None):
    with page.expect_response(
        lambda r: (
            urlsplit(r.url).path.endswith(suffix)
            and r.request.method == "POST"
            and (op is None or r.request.post_data_json.get("op") == op)
        )
    ) as info:
        action()
    result = info.value.json()
    assert info.value.ok, result
    return result


def _local(page, op, button):
    return _post(page, "/local-edits", button.click, op)


def _point(page, x, y):
    return page.wait_for_function(
        """([x,y]) => {
            const node = document.querySelector('[data-testid=annotation-canvas]');
            const rect = node.getBoundingClientRect(), data = node.dataset;
            if (Math.round(rect.width) !== Number(data.viewWidth) ||
                Math.round(rect.height) !== Number(data.viewHeight)) return false;
            return [rect.x + Number(data.panX) + (x+.5)*Number(data.zoom),
                    rect.y + Number(data.panY) + (y+.5)*Number(data.zoom)];
        }""",
        arg=[int(x), int(y)],
    ).json_value()


def _asset(page, token):
    data = page.evaluate(
        """async token => {
        const asset = await window.__SEGVISION_CIM_HOST__.loadAsset(token);
        try { return Array.from(new Uint8Array(await (await fetch(asset.url)).arrayBuffer())); }
        finally { if(asset.revoke) URL.revokeObjectURL(asset.url); }
    }""",
        token,
    )
    with Image.open(io.BytesIO(bytes(data))) as image:
        return np.asarray(image.convert("L")) == 255


def _mask(page, snapshot):
    mask = _asset(page, snapshot["assets"]["mask"])
    if mask.shape == (120, 160):
        return mask
    x, y, u, v = snapshot["crop_rect_full"]
    full = np.zeros((120, 160), bool)
    full[y:v, x:u] = mask
    return full


@pytest.fixture
def workbench(tmp_path):
    yield from _workspace(tmp_path)


def _workspace(tmp_path, extra=0):
    from playwright.sync_api import expect, sync_playwright

    native = Path(
        os.environ.get("NATIVEAPP_V2_ROOT", ROOT.parent / "NativeApp-SegVision-Alignment")
    ).resolve()
    wrapper = native / "integrations" / "segvision" / "http_server.py"
    dist = Path(os.environ.get("SEGVISION_P12_DIST", UI / "dist")).resolve()
    assert wrapper.is_file() and (dist / "index.html").is_file()
    inputs, outputs = tmp_path / "photos", tmp_path / "annotations"
    inputs.mkdir()
    outputs.mkdir()
    rgb = np.full((120, 160, 3), [213, 224, 244], dtype=np.uint8)
    rgb[32:84, 47:108] = (184, 37, 28)
    rgb[84:102, 64:80] = (0, 0, 0)
    fixture = inputs / "target.png"
    Image.fromarray(rgb).save(fixture)
    source = fixture.read_bytes()
    for i in range(extra):
        sample = rgb.copy()
        sample[0, 0, 0] = i
        Image.fromarray(sample).save(inputs / f"z{i:03}.png")
    invalid, destination = tmp_path / "nonempty", tmp_path / "export"
    invalid.mkdir()
    destination.mkdir()
    (invalid / "keep.txt").write_text("do not overwrite")
    port = _free_port()
    origin = f"http://127.0.0.1:{port}"
    with (
        folder_grant_manager(inputs, outputs, invalid, destination) as (api, _),
        (tmp_path / "host.log").open("w") as log,
    ):
        env = {
            **os.environ,
            "NATIVEAPP_API": api,
            "NATIVEAPP_APP_ID": "segvision",
            "NATIVEAPP_INSTANCE_ID": "parity-instance",
            "NATIVEAPP_INSTANCE_TOKEN": "parity-fixture-instance-token",
            "SEGVISION_SOURCE": str(ROOT),
            "SEGVISION_UI_DIST": str(dist),
            "SEGVISION_OUTPUT": str(outputs),
            "SEGVISION_ACTOR": "scripted_test",
            "SEGVISION_PREFER_REAL": "0",
        }
        host = subprocess.Popen(
            [sys.executable, str(wrapper), "--port", str(port), "--root", str(ROOT)],
            cwd=native,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            _wait_http(origin + "/health", timeout=20)
            with sync_playwright() as playwright:
                browser = _launch_chromium(playwright)
                page = browser.new_page(
                    viewport={"width": 1440, "height": 900}, device_scale_factor=2
                )
                page.set_default_timeout(12000 if extra else 6500)
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(origin)
                tool = page.get_by_test_id
                tool("open-dataset").click()
                expect(tool("workflow-state")).to_have_attribute("data-state", "IMAGE_OPEN")
                tool("choose-output").click()
                expect(tool("output-grant")).to_contain_text("annotations")
                expect(tool("annotation-canvas")).to_have_attribute("data-image-width", "160")
                expect(tool("workflow-state")).to_have_attribute("data-state", "IMAGE_OPEN")
                tool("tool-roi").click()
                page.mouse.click(*_point(page, 45, 36))
                page.mouse.click(*_point(page, 107, 86))
                expect(tool("candidate-3")).to_be_visible()
                _post(page, "/select", tool("candidate-2").click)
                selected = _post(page, "/select", tool("candidate-1").click)
                tool("viewer-fit").click()
                yield page, outputs, selected, rgb
                browser.close()
                assert not errors, errors
                assert fixture.read_bytes() == source
        finally:
            _stop(host)


def _draw(page, box):
    surface = page.get_by_test_id("lasso-surface")
    rect = surface.bounding_box()
    assert rect and surface.get_attribute("viewBox") == "0 0 160 120"
    x, y, u, v = box
    for i, (a, b) in enumerate(((x, y), (u, y), (u, v), (x, v))):
        page.mouse.move(rect["x"] + rect["width"] * a / 160, rect["y"] + rect["height"] * b / 120)
        if i == 0:
            page.mouse.down()
    page.mouse.up()


def _assert_alpha(page, expected, rgb):
    page.get_by_test_id("cutout-full-view").click()
    data = page.wait_for_function(
        """n=>{
        const cv=document.querySelector('[data-testid=cutout-preview-canvas]');
        if(!cv || cv.width!==160 || cv.height!==120 || cv.getAttribute('aria-hidden')==='true')return false;
        const data=cv.getContext('2d').getImageData(0,0,160,120).data;
        if(data.filter((v,i)=>i%4===3 && v).length!==n)return false;
        return Array.from(data);
    }""",
        arg=int(expected.sum()),
    ).json_value()
    rgba = np.asarray(data, dtype=np.uint8).reshape((120, 160, 4))
    np.testing.assert_array_equal(rgba[:, :, 3], expected * 255)
    np.testing.assert_array_equal(rgba[expected, :3], rgb[expected])


def test_a_lasso_and_local_sam(workbench):
    from playwright.sync_api import expect

    page, outputs, selected, rgb = workbench
    tool = page.get_by_test_id
    canvas = tool("annotation-canvas")
    for width, height in ((1280, 720), (1920, 1080), (1440, 900)):
        page.set_viewport_size({"width": width, "height": height})
        tool("concentrate").click()
        tool("focus-object").click()
        expect(tool("focus-object")).to_have_attribute("aria-pressed", "true")
        canvas.focus()
        page.keyboard.down("v")
        expect(tool("view-original")).to_have_attribute("aria-pressed", "true")
        page.keyboard.up("v")
        expect(tool("view-original")).to_have_attribute("aria-pressed", "false")
        assert float(canvas.get_attribute("data-zoom")) > 2
        _capture(page, f"focus-{width}")
        page.keyboard.press("Escape")
        expect(tool("focus-object")).to_have_attribute("aria-pressed", "false")
        expect(tool("concentrate")).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("Escape")
        expect(tool("concentrate")).to_have_attribute("aria-pressed", "false")
    tool("viewer-fit").click()
    _, top, right, bottom = selected["crop_rect_full"]
    protected = (right - 1, top + 32)
    for tool_name, target, suffix in (
        ("tool-brush", protected, "/edits"),
        ("tool-point", (60, 42), "/refinements"),
        ("tool-point-remove", (right - 2, top + 25), "/refinements"),
    ):
        tool(tool_name).click()
        if tool_name == "tool-brush":
            tool("brush-radius-0").click()
        selected = _post(
            page, suffix, lambda target=target: page.mouse.click(*_point(page, *target))
        )
        assert _mask(page, selected)[protected[1], protected[0]]
    initial = _mask(page, selected)
    assert bottom < 101 and initial[42, 60] and not initial[top + 25, right - 2]
    tool("open-cutout-preview").click()
    tool("open-preview-lasso").click()
    editor = page.get_by_role("dialog", name="套索修補")

    def button(name):
        return editor.get_by_role("button", name=name, exact=True)

    button("查看全圖").click()
    _draw(page, (64, 82, 80, 101))
    _local(page, "propose", button("局部重新分割 · SAM"))
    button("建議 2").click()
    sam = _local(page, "preview", button("補回這一區"))
    assert sam["added"] > 0 and not sam["removed"]
    expect(button("確認套用")).to_be_enabled()
    _capture(page, "sam")
    _local(page, "cancel", button("取消預覽"))
    button("改用手修").click()
    preview = _local(page, "preview", button("補回這一區"))
    expected = initial.copy()
    expected[82:101, 64:80] = True
    np.testing.assert_array_equal(_asset(page, preview["add_token"]), expected & ~initial)
    assert not preview["removed"] and not preview["can_refine"]
    assert preview["old_crop"] == selected["crop_rect_full"]
    assert preview["new_crop"] == [*selected["crop_rect_full"][:3], 101]
    expect(button("確認套用")).to_be_enabled()
    _capture(page, "cross-crop")
    result = _local(page, "apply", button("確認套用"))
    assert result["crop_rect_full"] == preview["new_crop"]
    np.testing.assert_array_equal(_mask(page, result), expected)
    expect(editor).not_to_be_visible()
    if tool("cutout-preview-dialog").is_visible():
        tool("close-cutout-preview").click()
    undone = _post(page, "/undo", tool("undo").click)
    np.testing.assert_array_equal(_mask(page, undone), initial)
    assert undone["crop_rect_full"] == preview["old_crop"]
    redone = _post(page, "/redo", tool("redo").click)
    np.testing.assert_array_equal(_mask(page, redone), expected)
    restored = _post(page, "/drafts/load", page.get_by_text("target.png", exact=True).click)[
        "snapshot"
    ]
    assert restored["crop_rect_full"] == preview["new_crop"]
    np.testing.assert_array_equal(_mask(page, restored), expected)
    tool("open-cutout-preview").click()
    _assert_alpha(page, expected, rgb)
    tool("close-cutout-preview").click()
    expect(tool("save-bar-accept")).to_be_disabled()
    _capture(page, "warning")
    tool("save-bar").get_by_role("checkbox", name="已檢查邊緣").check()
    _post(page, "/accept", tool("save-bar-accept").click)
    expect(tool("workflow-state")).to_have_attribute("data-state", "ACCEPTED")
    (sidecar,) = outputs.glob("*.json")
    record = json.loads(sidecar.read_bytes())
    assert "TOUCHES_WORK_CROP_EDGE" in record["acknowledgements"]
    writes = [
        op
        for op in record["operations"]
        if op["parameters"].get("source_operation") == "local_repair"
    ]
    assert len(writes) == 1 and writes[0]["kind"] == "brush"
    assert writes[0]["parameters"]["pixels"] == int((expected & ~initial).sum())
    png = outputs / record["mask"]["filename"]
    assert hashlib.sha256(png.read_bytes()).hexdigest() == record["mask"]["sha256"]
    np.testing.assert_array_equal(np.asarray(Image.open(png).convert("L")), expected * 255)


def _host_local(page, snapshot, body):
    return page.evaluate(
        """async ([sid,revision,body])=>{
       try {
          const result=await window.__SEGVISION_CIM_HOST__.localEdits(sid,revision,body);
          return {ok:true,result};
       } catch(error){return {ok:false,error:String(error)}}
    }""",
        [snapshot["protocol_session_id"], snapshot["revision"], body],
    )


def test_b_parameter_commands(workbench):
    from playwright.sync_api import expect

    page, outputs, selected, _ = workbench
    tool = page.get_by_test_id
    editor = page.get_by_role("dialog", name="指令預覽")
    command = editor.get_by_label("輸入指令")

    def open_commands():
        tool("open-actions").click()
        page.get_by_role("button", name="指令預覽", exact=True).click()
        expect(editor).to_be_visible()

    def button(name):
        return editor.get_by_role("button", name=name, exact=True)

    open_commands()
    command.dispatch_event("compositionstart")
    command.fill("向下延伸 20px")
    expect(button("確認延伸")).not_to_be_visible()
    command.dispatch_event("compositionend")
    expect(button("確認延伸")).to_be_enabled()
    _capture(page, "command-extension")
    page.keyboard.press("Escape")
    expect(editor).not_to_be_visible()
    open_commands()
    command.fill("只保留紅衣")
    expect(editor).to_contain_text("不支援辨識衣物或人物")
    expect(button("預覽差異")).not_to_be_visible()
    command.fill("邊界收縮 1px")
    old = _local(page, "preview", button("預覽差異"))
    assert old["old_crop"] == selected["crop_rect_full"] and old["removed"] > 0
    expect(button("確認套用")).to_be_enabled()
    _local(page, "cancel", button("關閉"))
    # A second client can hold an outstanding preview while the first client
    # changes candidates. Unlike closing the dialog, switching must invalidate
    # that preview even if neither client explicitly cancels it.
    pending = _host_local(
        page,
        selected,
        {
            "op": "preview",
            "candidate_id": selected["selected_candidate_id"],
            "scope": "crop",
            "action": "shrink",
            "amount": 1,
        },
    )
    assert pending["ok"] and pending["result"]["changes"] == old["changes"]
    selected = _post(page, "/select", tool("candidate-2").click)
    invalid = _host_local(
        page, selected, {"op": "apply", "preview_id": pending["result"]["preview_id"]}
    )
    assert invalid["ok"] is False and "TypeError" not in invalid["error"]
    # Make an isolated sliver from the deterministic candidate without painting
    # over it. The manually erased separation line must remain protected.
    tool("viewer-fit").click()
    tool("tool-erase").click()
    tool("brush-radius-0").click()
    before = _mask(page, selected)
    ys, xs = np.nonzero(before)
    x = int(xs.min() + 2)

    def split():
        page.mouse.move(*_point(page, x, ys.min() - 1))
        page.mouse.down()
        page.mouse.move(*_point(page, x, ys.max() + 1), steps=int(ys.max() - ys.min() + 2))
        page.mouse.up()

    split_result = _post(page, "/edits", split)
    current = before.copy()
    current[:, x] = False
    np.testing.assert_array_equal(_mask(page, split_result), current)
    expected = current.copy()
    expected[:, :x] = False
    removed = int((current & ~expected).sum())
    threshold = removed + 1
    open_commands()
    sentence = f"移除小於 {threshold}px 的碎片"
    command.fill(sentence)
    typed = _local(page, "preview", button("預覽差異"))
    assert typed["removed"] == removed and not typed["added"]
    np.testing.assert_array_equal(_asset(page, typed["remove_token"]), current & ~expected)
    _local(page, "cancel", button("取消預覽"))
    editor.get_by_text("從工具與參數填入", exact=True).click()
    editor.get_by_label("指令工具").select_option("remove_fragment")
    editor.get_by_label("數值").fill(str(threshold))
    button("填入指令").click()
    expect(command).to_have_value(sentence)
    form = _local(page, "preview", button("預覽差異"))
    for key in ("removed", "added", "changes", "old_crop", "new_crop", "bbox"):
        assert typed[key] == form[key]
    np.testing.assert_array_equal(_asset(page, form["remove_token"]), current & ~expected)
    expect(button("確認套用")).to_be_enabled()
    _capture(page, "command-fragment")
    with page.expect_request(
        lambda r: r.url.endswith("/local-edits") and r.post_data_json.get("op") == "apply"
    ) as send:
        applied = _local(page, "apply", button("確認套用"))
    np.testing.assert_array_equal(_mask(page, applied), expected)
    replay = _host_local(
        page,
        split_result,
        {
            "op": "apply",
            "preview_id": form["preview_id"],
            "request_id": send.value.post_data_json["request_id"],
        },
    )
    assert replay["ok"] and replay["result"] == applied
    undone = _post(page, "/undo", tool("undo").click)
    np.testing.assert_array_equal(_mask(page, undone), current)
    assert not list(outputs.glob("*.json"))


@pytest.fixture
def dataset_workspace(tmp_path):
    yield from _workspace(tmp_path, extra=65)


def _files(root):
    return {
        p.relative_to(root): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }


def _explore(page):
    panel = page.get_by_test_id("explorer")
    page.get_by_test_id("open-explorer").click()
    panel.locator("[data-item]").first.wait_for()
    return panel, lambda name: panel.get_by_role("button", name=name, exact=True)


def test_c_choose_across_pages_and_review_draft(dataset_workspace, tmp_path):
    from playwright.sync_api import expect

    page, outputs, _, _ = dataset_workspace
    images = {p: p.read_bytes() for p in (tmp_path / "photos").glob("*.png")}
    original = _files(outputs)
    panel, button = _explore(page)
    button("清單").click()
    expect(panel.locator("[data-item]")).to_have_count(64)
    # The app-wide full-width button rule must not stack toolbar controls.
    assert panel.locator("header").bounding_box()["height"] < 75
    assert button("勾選本頁").bounding_box()["y"] == button("全選符合項目").bounding_box()["y"]
    panel.get_by_label("選取 z001.png").check()
    button("下一頁").click()
    panel.get_by_label("選取 z064.png").check()
    expect(panel.get_by_text("已選 2 / 符合 66")).to_be_visible()
    panel.get_by_label("批次操作").select_option("propose")
    expect(button("預檢批次")).to_be_disabled()
    panel.get_by_label("沿用目前黃框").check()
    plan = _post(page, "/workspace", button("預檢批次").click, "plan")
    assert plan["counts"]["pending"] == 2, plan
    _capture(page, "plan")
    _post(page, "/workspace", button("確認開始").click, "start")
    expect(panel.get_by_text("成功 2", exact=True)).to_be_visible()
    button("新批次").click()
    button("檢視預算候選").click()
    expect(button("採用 1 為手修草稿")).to_be_enabled()
    _capture(page, "suggestions")
    adopted = _post(page, "/workspace", button("採用 1 為手修草稿").click, "adopt")
    assert adopted["workflow_state"] == "LOCAL_EDITING"
    assert adopted["draft"]["state"] == "saved"
    assert not (adopted.get("persist") or {}).get("kind")
    expect(page.get_by_test_id("workflow-state")).to_have_attribute("data-state", "LOCAL_EDITING")
    # A controlled single-pixel hole makes this a positive QA localization case.
    mask = _mask(page, adopted)
    y, x = np.nonzero(mask)
    px, py = int(np.median(x)), int(np.median(y))
    assert mask[py - 1 : py + 2, px - 1 : px + 2].all()
    page.get_by_test_id("viewer-fit").click()
    page.get_by_test_id("tool-erase").click()
    page.get_by_test_id("brush-radius-0").click()
    hole = _post(page, "/edits", lambda: page.mouse.click(*_point(page, px, py)))
    assert not _mask(page, hole)[py, px]
    _explore(page)
    expect(panel.get_by_label("選取 z064.png")).to_be_checked()
    expect(panel.locator(".dataset-counts")).to_contain_text("可供訓練 0")
    button("取消選取").click()
    panel.get_by_label("檢查來源").select_option("draft")
    panel.get_by_label("搜尋全部影像").fill("z064")
    expect(panel.locator("[data-item]")).to_have_count(1)
    panel.get_by_label("選取 z064.png").check()
    panel.get_by_label("批次操作").select_option("scan")
    _post(page, "/workspace", button("預檢批次").click, "plan")
    _post(page, "/workspace", button("確認開始").click, "start")
    expect(panel.get_by_text("成功 1", exact=True)).to_be_visible()
    expect(panel.locator("article")).to_contain_text("已檢查")
    _capture(page, "scanned")
    panel.locator("article summary").click()
    panel.locator("article details button").filter(has_text="孔洞").first.click()
    expect(panel).not_to_be_visible()
    found = page.get_by_test_id("qa-issues").locator('button[aria-pressed="true"]')
    expect(found).to_contain_text(f"{px}, {py}")
    _explore(page)
    expect(panel.get_by_label("選取 z064.png")).to_be_checked()
    assert _files(outputs) == original
    assert all(p.read_bytes() == b for p, b in images.items())


def test_d_authorized_export_bad_destination_then_success(dataset_workspace, tmp_path):
    from playwright.sync_api import expect

    from segvision.adapters.png_sidecar import AcceptedStore

    page, outputs, _, _ = dataset_workspace
    tool = page.get_by_test_id
    acknowledgement = tool("save-bar").get_by_role("checkbox", name="已檢查邊緣")
    if acknowledgement.is_visible():
        acknowledgement.check()
    _post(page, "/accept", tool("save-bar-accept").click)
    expect(tool("workflow-state")).to_have_attribute("data-state", "ACCEPTED")
    before = _files(outputs), _files(tmp_path / "photos")
    panel, button = _explore(page)
    button("清單").click()
    button("全選符合項目").click()
    panel.get_by_label("批次操作").select_option("export")
    button("另選匯出資料夾").click()
    expect(panel.get_by_text("nonempty", exact=True)).to_be_visible()
    button("預檢批次").click()
    expect(panel.get_by_role("alert")).to_be_visible()
    assert (tmp_path / "nonempty/keep.txt").read_bytes() == b"do not overwrite"
    button("另選匯出資料夾").click()
    expect(panel.get_by_text("export", exact=True)).to_be_visible()
    plan = _post(page, "/workspace", button("預檢批次").click, "plan")
    assert plan["counts"]["pending"] == 1
    assert not list((tmp_path / "export").iterdir())
    _post(page, "/workspace", button("確認開始").click, "start")
    expect(panel.get_by_text("已匯出 1 對", exact=False)).to_be_visible()
    _capture(page, "export")
    button("返回標註").click()
    expect(tool("output-grant")).to_contain_text("annotations")
    (report,) = (tmp_path / "export").glob("*/manifest.json")
    manifest = json.loads(report.read_bytes())
    assert manifest["counts"] == {"exported": 1, "excluded": 65}
    (row,) = manifest["items"]
    for field in ("mask", "sidecar"):
        dest = report.parent / row[field]
        assert dest.read_bytes() == (outputs / dest.name).read_bytes()
        assert hashlib.sha256(dest.read_bytes()).hexdigest() == row[field + "_sha256"]
    pair = AcceptedStore(dest.parent, read_only=True)._load_pair(dest)
    assert pair and pair.sidecar["class_id"] == row["class_id"]
    assert before == (_files(outputs), _files(tmp_path / "photos"))


def test_c_failed_scan_retries_only_damaged_item(dataset_workspace, tmp_path):
    """A failed image must not trigger a replay of an already scanned image."""
    from playwright.sync_api import expect

    page, outputs, current, _ = dataset_workspace
    broken = tmp_path / "photos/z063.png"
    broken.write_bytes(b"synthetic invalid image")
    before = _files(outputs), _files(tmp_path / "photos")
    panel, button = _explore(page)
    button("清單").click()
    button("下一頁").click()
    button("勾選本頁").click()
    plan = _post(page, "/workspace", button("預檢批次").click, "plan")
    assert plan["counts"]["pending"] == 2
    button("取消預檢").click()
    assert before == (_files(outputs), _files(tmp_path / "photos"))
    _post(page, "/workspace", button("預檢批次").click, "plan")
    _post(page, "/workspace", button("確認開始").click, "start")
    button("返回標註").click()
    page.get_by_test_id("viewer-fit").click()
    expect(page.get_by_test_id("annotation-canvas")).to_have_attribute(
        "data-session-id", current["protocol_session_id"]
    )
    _explore(page)
    expect(panel.get_by_text("失敗 1", exact=True)).to_be_visible()
    expect(panel.get_by_text("成功 1", exact=True)).to_be_visible()
    _post(page, "/workspace", button("重試失敗項").click, "retry")
    details = panel.locator(".batch-detail")
    expect(details.filter(has_text="z063.png")).to_contain_text("失敗 第 2 次")
    expect(details.filter(has_text="z064.png")).to_contain_text("成功 第 1 次")
    assert before == (_files(outputs), _files(tmp_path / "photos"))
