"""Run the production workspace through NativeApp's managed SegVision adapter."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import pytest
from nativeapp_grant_fixture import folder_grant_manager
from PIL import Image
from test_desktop_annotation_loop import ROOT, UI, _free_port, _launch_chromium, _stop, _wait_http


def _source_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.skipif(
    not os.environ.get("NATIVEAPP_V2_ROOT"),
    reason="set NATIVEAPP_V2_ROOT to run the managed NativeApp workspace journey",
)
def test_managed_workspace_preserves_annotation_tools_and_saved_result(tmp_path: Path):
    from playwright.sync_api import expect, sync_playwright

    nativeapp_root = Path(os.environ["NATIVEAPP_V2_ROOT"]).resolve()
    wrapper = nativeapp_root / "integrations" / "segvision" / "http_server.py"
    assert wrapper.is_file()
    assert (UI / "dist" / "index.html").is_file(), "build the SegVision production UI first"
    input_dir = tmp_path / "photos"
    output_dir = tmp_path / "annotations"
    input_dir.mkdir()
    output_dir.mkdir()
    fixture = input_dir / "target.png"
    rgb = np.zeros((120, 160, 3), dtype=np.uint8)
    rgb[32:84, 47:108] = (30, 150, 80)
    Image.fromarray(rgb).save(fixture)
    original_source_hash = _source_hash(fixture)
    app_port = _free_port()
    app_origin = f"http://127.0.0.1:{app_port}"
    log_path = tmp_path / "segvision-wrapper.log"

    with folder_grant_manager(input_dir, output_dir, input_dir, output_dir) as (
        manager_url,
        manager_calls,
    ):
        env = {
            **os.environ,
            "NATIVEAPP_API": manager_url,
            "NATIVEAPP_APP_ID": "segvision",
            "NATIVEAPP_INSTANCE_ID": "parity-instance",
            "NATIVEAPP_INSTANCE_TOKEN": "parity-fixture-instance-token",
            "SEGVISION_SOURCE": str(ROOT),
            "SEGVISION_UI_DIST": str(UI / "dist"),
            "SEGVISION_OUTPUT": str(output_dir),
            "SEGVISION_ACTOR": "scripted_test",
            "SEGVISION_PREFER_REAL": "0",
        }

        def start_host() -> subprocess.Popen:
            with log_path.open("a", encoding="utf-8") as log:
                return subprocess.Popen(
                    [sys.executable, str(wrapper), "--port", str(app_port), "--root", str(ROOT)],
                    cwd=nativeapp_root,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )

        def await_ready() -> None:
            try:
                _wait_http(app_origin + "/health", timeout=20)
            except RuntimeError as exc:
                pytest.fail(f"{exc}\n{log_path.read_text(encoding='utf-8', errors='replace')}")

        host = start_host()
        try:
            await_ready()
            with sync_playwright() as playwright:
                browser = _launch_chromium(playwright)
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                api_requests = []
                page_errors = []
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                page.on(
                    "request",
                    lambda request: api_requests.append(request) if "/v1/" in request.url else None,
                )
                page.goto(app_origin)
                build_version = page.get_by_test_id("build-version")
                build_stamp = page.locator('meta[name="segvision-build-version"]').get_attribute("content")
                assert build_stamp is not None and re.fullmatch(r"\d{6}_\d{4}", build_stamp)
                expect(build_version).to_be_visible()
                expect(build_version).to_have_text(f"版本 {build_stamp}")
                requested_version = os.environ.get("SEGVISION_BUILD_VERSION")
                if requested_version:
                    assert build_stamp == requested_version
                expect(page.get_by_test_id("revision")).to_have_text("版次 0")
                canvas = page.get_by_test_id("annotation-canvas")
                state = page.get_by_test_id("workflow-state")
                dialog = page.get_by_test_id("cutout-preview-dialog")
                preview_canvas = dialog.get_by_test_id("cutout-preview-canvas")
                open_preview = page.get_by_test_id("open-cutout-preview")
                full_view = dialog.get_by_test_id("cutout-full-view")
                focus_toggle = dialog.get_by_test_id("cutout-focus")

                def open_folders() -> None:
                    page.get_by_test_id("open-dataset").click()
                    expect(page.get_by_text("target.png", exact=True)).to_be_visible()
                    page.get_by_text("target.png", exact=True).click()
                    page.get_by_test_id("choose-output").click()
                    expect(page.get_by_test_id("output-grant")).to_contain_text("annotations")
                    expect(canvas).to_have_attribute("data-image-width", "160")

                def point(x: int, y: int) -> tuple[float, float]:
                    # Warning bars can resize the stage after a stroke or undo.
                    # Read one coherent transform after ResizeObserver settles.
                    bounds = page.wait_for_function(
                        """() => {
                            const node = document.querySelector('[data-testid=annotation-canvas]');
                            if (!node?.dataset.imageWidth) return false;
                            const rect = node.getBoundingClientRect();
                            const data = node.dataset;
                            if (Math.round(rect.width) !== Number(data.viewWidth) ||
                                Math.round(rect.height) !== Number(data.viewHeight)) return false;
                            return {x: rect.x, y: rect.y, panX: Number(data.panX),
                                    panY: Number(data.panY), zoom: Number(data.zoom)};
                        }""",
                        timeout=2500,
                    ).json_value()
                    zoom = bounds["zoom"]
                    position = (
                        bounds["x"] + bounds["panX"] + (x + 0.5) * zoom,
                        bounds["y"] + bounds["panY"] + (y + 0.5) * zoom,
                    )
                    hit = page.evaluate(
                        """([x,y]) => {
                            const target = document.elementFromPoint(x,y);
                            return target ? [target.dataset.testid ?? null, target.className] : null;
                        }""", position,
                    )
                    assert hit and hit[0] == "annotation-canvas", (x, y, position, bounds, zoom, hit)
                    return position

                def mutation(suffix: str):
                    return page.expect_response(
                        lambda response: urlsplit(response.url).path.endswith(suffix)
                        and response.request.method == "POST",
                        timeout=8_000,
                    )

                def canvas_pixel(x: int, y: int, *, wait_for_edge: bool = False) -> list[int]:
                    return page.wait_for_function(
                        """([x,y,waitForEdge]) => {
                            const node = document.querySelector('[data-testid=annotation-canvas]');
                            const zoom = Number(node.dataset.zoom);
                            const rect = node.getBoundingClientRect();
                            const px = (Number(node.dataset.panX) + (x + 0.5) * zoom) * node.width / rect.width;
                            const py = (Number(node.dataset.panY) + (y + 0.5) * zoom) * node.height / rect.height;
                            const pixel = [...node.getContext("2d").getImageData(Math.floor(px), Math.floor(py), 1, 1).data];
                            if (waitForEdge && !(pixel[0] > pixel[1] + 60 && pixel[1] > pixel[2] + 20)) {
                                return false;
                            }
                            return pixel;
                        }""",
                        arg=[x, y, wait_for_edge],
                        timeout=2500,
                    ).json_value()

                def load_asset(token: str) -> bytes:
                    return bytes(page.evaluate(
                        """async (token) => {
                            const asset = await window.__SEGVISION_CIM_HOST__.loadAsset(token);
                            try {
                                const response = await fetch(asset.url);
                                return Array.from(new Uint8Array(await response.arrayBuffer()));
                            } finally {
                                if (asset.revoke) URL.revokeObjectURL(asset.url);
                            }
                        }""",
                        token,
                    ))

                def displayed_mask(snapshot: dict) -> bytes:
                    token = snapshot["assets"]["mask"]
                    assert token, (
                        snapshot["selected_candidate_id"],
                        [candidate["candidate_id"] for candidate in snapshot["candidates"]],
                    )
                    return load_asset(token)

                def mask_pixels(snapshot: dict) -> np.ndarray:
                    with Image.open(io.BytesIO(displayed_mask(snapshot))) as mask_image:
                        return np.asarray(mask_image.convert("L"))

                def drag_edit_edge(edge: str, before: dict) -> dict:
                    page.get_by_test_id("extend-edit-edge").click()
                    handle = page.get_by_test_id(f"extend-edit-edge-{edge}")
                    handle.hover()
                    bounds = handle.bounding_box()
                    assert bounds
                    x = bounds["x"] + bounds["width"] / 2
                    y = bounds["y"] + bounds["height"] / 2
                    hit = page.evaluate(
                        """([x,y]) => {
                            const target = document.elementFromPoint(x,y);
                            return target ? [target.dataset.testid ?? null, target.className] : null;
                        }""", [x, y],
                    )
                    assert hit and hit[0] == f"extend-edit-edge-{edge}", (edge, bounds, hit)
                    delta = float(canvas.get_attribute("data-zoom")) * 8
                    offset_x, offset_y = {
                        "left": (-delta, 0),
                        "top": (0, -delta),
                        "right": (delta, 0),
                        "bottom": (0, delta),
                    }[edge]
                    with mutation("/extend-edit-edge") as response:
                        page.mouse.move(x, y)
                        page.mouse.down()
                        page.mouse.move(x + offset_x, y + offset_y, steps=6)
                        page.mouse.up()
                    result = response.value.json()
                    assert response.value.ok, result
                    index = ("left", "top", "right", "bottom").index(edge)
                    payload = response.value.request.post_data_json
                    prior_crop = before["crop_rect_full"]
                    crop = result["crop_rect_full"]
                    assert payload["edge"] == edge
                    assert payload["coordinate"] == crop[index]
                    assert crop[index] == pytest.approx(prior_crop[index] + (-8 if index < 2 else 8), abs=1)
                    assert crop[:index] + crop[index + 1:] == prior_crop[:index] + prior_crop[index + 1:]
                    assert result["revision"] > before["revision"]
                    assert result["user_roi_full"] == before["user_roi_full"]
                    assert result["frozen_regions"] == before["frozen_regions"]
                    assert result["prompt_points"] == before["prompt_points"]
                    assert len(result["candidates"]) == 1
                    assert not result["candidates"][0]["capabilities"]["can_refine"]
                    expected = np.zeros((crop[3] - crop[1], crop[2] - crop[0]), dtype=np.uint8)
                    inset_x = prior_crop[0] - crop[0]
                    inset_y = prior_crop[1] - crop[1]
                    original = mask_pixels(before)
                    height, width = original.shape
                    expected[inset_y:inset_y + height, inset_x:inset_x + width] = original
                    np.testing.assert_array_equal(mask_pixels(result), expected)
                    expect(page.get_by_test_id("tool-brush")).to_have_attribute("aria-pressed", "true")
                    expect(page.get_by_test_id("edit-region-note")).to_be_visible()
                    return result

                def assert_cutout(snapshot: dict, *, focused: bool = False) -> np.ndarray:
                    candidate = mask_pixels(snapshot) == 255
                    height, width = rgb.shape[:2]
                    if candidate.shape == (height, width):
                        expected = candidate.copy()
                    else:
                        x0, y0, x1, y1 = snapshot["crop_rect_full"]
                        expected = np.zeros((height, width), dtype=bool)
                        expected[y0:y1, x0:x1] = candidate
                    for name, value in (("locked_foreground", True), ("locked_background", False)):
                        token = snapshot["assets"].get(name)
                        if token:
                            with Image.open(io.BytesIO(load_asset(token))) as mask_image:
                                region = np.asarray(mask_image.convert("L")) == 255
                            expected[region] = value

                    assert (expected & rgb.any(axis=2)).any() and not expected.all()
                    expect(dialog).to_be_visible()
                    expect(focus_toggle).to_have_attribute("aria-pressed", str(focused).lower())
                    expect(full_view).to_have_attribute("aria-pressed", str(not focused).lower())
                    expect(preview_canvas).to_be_visible()
                    crop = page.wait_for_function(
                        """([width, height, foreground, focused]) => {
                            const canvas = document.querySelector('[data-testid=cutout-preview-canvas]');
                            if (!canvas || canvas.getAttribute('aria-hidden') === 'true') return false;
                            const x = Number(canvas.dataset.offsetX ?? (focused ? NaN : 0));
                            const y = Number(canvas.dataset.offsetY ?? (focused ? NaN : 0));
                            const { width: w, height: h } = canvas;
                            if (!Number.isInteger(x) || !Number.isInteger(y) || x < 0 || y < 0 ||
                                w === 0 || h === 0 || x + w > width || y + h > height ||
                                (focused ? w === width && h === height : w !== width || h !== height)) {
                                return false;
                            }
                            const pixels = canvas.getContext('2d').getImageData(0, 0, w, h).data;
                            for (let row = 0; row < h; row += 1) {
                                for (let col = 0; col < w; col += 1) {
                                    const inside = foreground[(y + row) * width + x + col];
                                    if (pixels[4 * (row * w + col) + 3] !== (inside ? 255 : 0)) return false;
                                }
                            }
                            return { x, y, w, h };
                        }""",
                        arg=[width, height, expected.ravel().tolist(), focused],
                        timeout=5_000,
                    ).json_value()
                    x, y, w, h = (crop[axis] for axis in ("x", "y", "w", "h"))
                    crop_mask = expected[y:y + h, x:x + w]
                    crop_rgb = rgb[y:y + h, x:x + w]
                    if focused:
                        assert np.count_nonzero(crop_mask) == np.count_nonzero(expected)
                        rows, columns = np.nonzero(expected)
                        assert x < columns.min() and y < rows.min()
                        assert x + w > columns.max() + 1 and y + h > rows.max() + 1
                    pixels = preview_canvas.evaluate(
                        """canvas => Array.from(
                            canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height).data,
                        )"""
                    )
                    rgba = np.asarray(pixels, dtype=np.uint8).reshape(h, w, 4)
                    np.testing.assert_array_equal(rgba[:, :, 3], np.where(crop_mask, 255, 0))
                    np.testing.assert_array_equal(rgba[crop_mask, :3], crop_rgb[crop_mask])
                    bounds = preview_canvas.bounding_box()
                    assert bounds
                    assert bounds["height"] == pytest.approx(bounds["width"] * h / w, abs=1)
                    return expected

                open_folders()
                expect(state).to_have_attribute("data-state", "IMAGE_OPEN")
                page.get_by_test_id("tool-roi").click()
                page.mouse.click(*point(45, 36))
                page.mouse.click(*point(107, 86))
                expect(page.get_by_test_id("candidate-3")).to_be_visible()
                with mutation("/select") as first_select:
                    page.get_by_test_id("candidate-1").click()
                assert first_select.value.ok, first_select.value.json()
                initial = first_select.value.json()
                before_comparison = len(api_requests)
                open_preview.click(timeout=5_000)
                initial_dialog = dialog.element_handle()
                assert initial_dialog is not None
                initial_dialog.evaluate(
                    "node => node.addEventListener('close', () => { node.dataset.closedDuringCompare = 'true'; })"
                )
                expect(dialog.get_by_test_id("cutout-candidate-1")).to_have_attribute("aria-pressed", "true")
                first_mask = assert_cutout(initial, focused=True)
                focused_scale = preview_canvas.evaluate("canvas => canvas.getBoundingClientRect().width / canvas.width")
                full_view.click()
                assert_cutout(initial)
                full_scale = preview_canvas.evaluate("canvas => canvas.getBoundingClientRect().width / canvas.width")
                assert focused_scale > full_scale, (full_scale, focused_scale)
                focus_toggle.click()
                assert_cutout(initial, focused=True)

                expected_selections = []
                for number, select in (
                    (2, dialog.get_by_test_id("cutout-candidate-2").click),
                    (3, lambda: page.keyboard.press("3")),
                    (1, dialog.get_by_test_id("cutout-candidate-1").click),
                ):
                    candidate_id = initial["candidates"][number - 1]["candidate_id"]
                    expected_selections.append(candidate_id)
                    with mutation("/select") as switched_response:
                        select()
                    switched = switched_response.value.json()
                    assert switched_response.value.ok, switched
                    assert switched["selected_candidate_id"] == candidate_id
                    assert switched["revision"] == initial["revision"]
                    expect(dialog.get_by_role("heading", name=f"去背預覽 · 選項 {number}")).to_be_visible()
                    expect(dialog.get_by_test_id(f"cutout-candidate-{number}")).to_have_attribute("aria-pressed", "true")
                    switched_mask = assert_cutout(switched, focused=True)
                    assert dialog.evaluate(
                        "(current, original) => current === original && current.open && !current.dataset.closedDuringCompare",
                        initial_dialog,
                    )
                    if number == 2:
                        assert not np.array_equal(first_mask, switched_mask)

                full_view.click()
                assert_cutout(switched)
                page.keyboard.press("Escape")
                expect(dialog).not_to_be_visible()
                open_preview.click()
                assert_cutout(switched, focused=True)
                page.keyboard.press("Escape")
                expect(dialog).not_to_be_visible()
                expect(page.get_by_test_id("candidate-1")).to_have_attribute("aria-pressed", "true")
                selection_posts = [request for request in api_requests[before_comparison:] if request.method == "POST"]
                assert all(urlsplit(request.url).path.endswith("/select") for request in selection_posts)
                assert [request.post_data_json["candidate_id"] for request in selection_posts] == expected_selections
                # A manual view belongs to the operator, even across formal selections
                # and the single-pane fallback. Read the transform from rendered pixels.
                open_preview.click()
                assert_cutout(switched, focused=True)
                source_canvas = dialog.get_by_test_id("cutout-source-canvas")
                cutout_pane = dialog.get_by_test_id("cutout-cutout-pane")

                def rendered_view(node):
                    return node.evaluate("""canvas => {
                        const bounds = canvas.getBoundingClientRect();
                        const pane = canvas.parentElement.getBoundingClientRect();
                        const zoom = bounds.width / canvas.width;
                        return [Number(canvas.dataset.offsetX) + (pane.x + pane.width/2 - bounds.x)/zoom,
                                Number(canvas.dataset.offsetY) + (pane.y + pane.height/2 - bounds.y)/zoom, zoom];
                    }""")

                dialog.get_by_test_id("cutout-zoom-in").click()
                pane = cutout_pane.bounding_box()
                assert pane
                centre_x, centre_y = pane["x"] + pane["width"]/2, pane["y"] + pane["height"]/2
                page.mouse.move(centre_x, centre_y)
                page.mouse.down()
                page.mouse.move(centre_x + 31, centre_y - 24, steps=4)
                page.mouse.up()
                manual = rendered_view(preview_canvas)
                assert manual[2] > focused_scale
                assert rendered_view(source_canvas) == pytest.approx(manual, abs=0.2)
                for number in (2, 3, 1):
                    with mutation("/select") as moved_selection:
                        page.keyboard.press(str(number))
                    assert moved_selection.value.ok
                    switched = moved_selection.value.json()
                    expect(dialog.get_by_test_id(f"cutout-candidate-{number}")).to_have_attribute("aria-pressed", "true")
                    expect(preview_canvas).to_be_visible()
                    assert rendered_view(preview_canvas) == pytest.approx(manual, abs=0.2)
                    assert rendered_view(source_canvas) == pytest.approx(manual, abs=0.2)

                page.set_viewport_size({"width": 760, "height": 720})
                expect(source_canvas).not_to_be_visible()
                dialog.get_by_role("button", name="原圖輪廓", exact=True).click()
                expect(source_canvas).to_be_visible()
                expect(preview_canvas).not_to_be_visible()
                assert rendered_view(source_canvas) == pytest.approx(manual, abs=0.2)
                dialog.get_by_role("button", name="去背結果", exact=True).click()
                assert rendered_view(preview_canvas) == pytest.approx(manual, abs=0.2)
                page.set_viewport_size({"width": 1280, "height": 900})
                expect(source_canvas).to_be_visible()

                # Comparing real masks is read-only, including number keys and Esc.
                before_reference = len(api_requests)
                dialog.get_by_test_id("cutout-compare").click()
                expect(dialog.get_by_test_id("cutout-reference-2")).to_have_attribute("aria-pressed", "true")
                current_pixels = mask_pixels(switched) == 255
                with Image.open(io.BytesIO(load_asset(switched["candidates"][1]["mask_token"]))) as ref_image:
                    reference_pixels = np.asarray(ref_image.convert("L")) == 255
                increase = int((reference_pixels & ~current_pixels).sum())
                decrease = int((current_pixels & ~reference_pixels).sum())
                assert increase + decrease > 0
                expect(dialog.get_by_text(f"綠色 · 參照多出 {increase} px", exact=True)).to_be_visible()
                expect(dialog.get_by_text(f"橙色 · 參照少了 {decrease} px", exact=True)).to_be_visible()
                page.keyboard.press("3")
                dialog.get_by_test_id("cutout-reference-3").click()
                expect(dialog.get_by_test_id("cutout-reference-3")).to_have_attribute("aria-pressed", "true")
                page.keyboard.press("Escape")
                expect(dialog).to_be_visible()
                expect(dialog.get_by_test_id("cutout-candidate-1")).to_have_attribute("aria-pressed", "true")
                page.keyboard.press("Escape")
                expect(dialog).not_to_be_visible()
                assert all(request.method != "POST" or urlsplit(request.url).path.endswith("/qa")
                           for request in api_requests[before_reference:])
                with mutation("/expand-roi") as expand_response:
                    page.get_by_test_id("expand-roi").click()
                expanded = expand_response.value.json()
                assert expand_response.value.ok, expanded
                assert expanded["user_roi_full"][1] < 36
                assert expanded["revision"] > 1
                crop_left, crop_y, crop_right, _ = expanded["crop_rect_full"]
                page.get_by_test_id("viewer-fit").click()
                legend = page.get_by_test_id("overlay-legend")
                expect(legend).to_contain_text("候選不同的像素")
                assert expanded["assets"]["crop_edge_risk_mask"] is None
                difference_point = (crop_left + 2, crop_y + 20)
                tinted = canvas_pixel(*difference_point)
                page.get_by_test_id("toggle-mask").click()
                expect(legend).not_to_contain_text("候選不同的像素")
                source = canvas_pixel(*difference_point)
                assert tinted[0] > source[0] + 50 and tinted[1] > source[1] + 50, (tinted, source)
                page.get_by_test_id("toggle-mask").click()

                foreground = (60, 42)
                background = (crop_right - 2, crop_y + 25)
                brush_point = (crop_right - 1, crop_y + 32)
                for tool, coordinate, label in (
                    ("tool-point", foreground, 1),
                    ("tool-point-remove", background, 0),
                ):
                    with mutation("/refinements") as refine_response:
                        page.get_by_test_id(tool).click()
                        page.mouse.click(*point(*coordinate))
                    outcome = refine_response.value.json()
                    assert refine_response.value.ok, outcome
                    assert outcome["revision"] == expanded["revision"]
                    prompt = outcome["prompt_points"][-1]
                    assert (prompt["x"], prompt["y"], prompt["label"]) == (*coordinate, label)
                    expect(state).to_have_attribute("data-state", "REFINED_READY")

                refined_mask = displayed_mask(outcome)
                with mutation("/edits") as brush_response:
                    page.get_by_test_id("tool-brush").click()
                    page.mouse.click(*point(*brush_point))
                assert brush_response.value.ok, brush_response.value.json()
                assert displayed_mask(brush_response.value.json()) != refined_mask
                expect(state).to_have_attribute("data-state", "LOCAL_EDITING")
                expect(legend).to_contain_text("碰到工作範圍邊界")
                risk = canvas_pixel(*brush_point, wait_for_edge=True)
                assert risk[0] > risk[1] + 60 and risk[1] > risk[2] + 20, risk
                expect(page.get_by_test_id("save-bar-accept")).to_be_disabled()
                before_cancel = len(api_requests)
                page.get_by_test_id("expand-roi").click()
                expansion = page.get_by_role("dialog", name="重新產生遮罩？")
                expect(expansion).to_be_visible()
                page.keyboard.press("Escape")
                expect(expansion).not_to_be_visible()
                expect(state).to_have_attribute("data-state", "LOCAL_EDITING")
                assert not any(urlsplit(request.url).path.endswith("/expand-roi")
                               for request in api_requests[before_cancel:])
                assert canvas_pixel(*brush_point, wait_for_edge=True) == risk
                with mutation("/undo") as undo_response:
                    page.get_by_test_id("undo").click()
                assert undo_response.value.ok, undo_response.value.json()
                restored = undo_response.value.json()
                assert len(restored["candidates"]) <= 3
                assert displayed_mask(restored) == refined_mask
                expect(state).to_have_attribute("data-state", "REFINED_READY")
                expect(legend).not_to_contain_text("碰到工作範圍邊界")
                expect(page.get_by_test_id("tool-point")).to_be_enabled()
                with mutation("/refinements") as repeat_refine:
                    page.get_by_test_id("tool-point").click()
                    page.mouse.click(*point(65, 48))
                resumed = repeat_refine.value.json()
                assert repeat_refine.value.ok, resumed
                assert resumed["revision"] == restored["revision"]
                assert resumed["prompt_points"][:-1] == restored["prompt_points"]
                assert (resumed["prompt_points"][-1]["x"], resumed["prompt_points"][-1]["y"]) == (65, 48)
                # Apply one more stroke so the saved PNG also proves the pixel edit.
                with mutation("/edits") as final_brush:
                    page.get_by_test_id("tool-brush").click()
                    page.mouse.click(*point(*brush_point))
                assert final_brush.value.ok, final_brush.value.json()
                expect(state).to_have_attribute("data-state", "LOCAL_EDITING")

                before_lock = len(api_requests)
                lock_tool = page.get_by_test_id("tool-lock-region")
                lock_tool.click()
                expect(lock_tool).to_have_attribute("aria-pressed", "true")
                page.mouse.click(*point(*background))
                lock_message = page.get_by_test_id("lock-preview")
                expect(lock_message).to_contain_text("請點選遮罩內要保護的區塊")
                expect(page.get_by_test_id("confirm-lock-region")).not_to_be_visible()
                page.mouse.click(*point(*foreground))
                expect(lock_message).to_contain_text("青綠色區塊")
                area_match = re.search(r"共 (\d+) 像素", lock_message.inner_text())
                assert area_match and int(area_match.group(1)) > 1
                page.get_by_test_id("cancel-lock-region").click()
                expect(page.get_by_test_id("confirm-lock-region")).not_to_be_visible()
                page.mouse.click(*point(*foreground))
                confirm_lock = page.get_by_test_id("confirm-lock-region")
                expect(confirm_lock).to_be_visible()
                assert all(request.method != "POST" for request in api_requests[before_lock:])
                with mutation("/regions/lock") as lock_response:
                    confirm_lock.click()
                locked = lock_response.value.json()
                assert lock_response.value.ok, locked
                assert len(locked["frozen_regions"]) == 1
                assert locked["frozen_regions"][0]["area"] == int(area_match.group(1))
                assert locked["assets"]["locked_foreground"]
                expect(page.get_by_test_id("region-work-panel")).to_contain_text("已鎖定 1 個區塊")
                old_pixels = mask_pixels(locked)
                np.testing.assert_array_equal(old_pixels, mask_pixels(final_brush.value.json()))
                old_crop = locked["crop_rect_full"]

                before_extensions = len(api_requests)
                current = locked
                side_targets = (
                    ("left", (old_crop[0] - 3, foreground[1])),
                    ("top", (foreground[0], old_crop[1] - 3)),
                    ("right", (old_crop[2] + 3, foreground[1])),
                )
                for edge, target in side_targets:
                    changed = drag_edit_edge(edge, current)
                    new_left, new_top, new_right, new_bottom = changed["crop_rect_full"]
                    new_width, new_height = new_right - new_left, new_bottom - new_top
                    clip = {
                        "left": [0, 0, old_crop[0] - new_left, new_height],
                        "top": [0, 0, new_width, old_crop[1] - new_top],
                        "right": [old_crop[2] - new_left, 0, new_width, new_height],
                    }[edge]
                    page.get_by_test_id("brush-radius-0").click()
                    with mutation("/edits") as strip_brush:
                        page.mouse.click(*point(*target))
                    painted = strip_brush.value.json()
                    assert strip_brush.value.ok, painted
                    assert strip_brush.value.request.post_data_json["clip_rect"] == clip
                    expected = mask_pixels(changed).copy()
                    expected[target[1] - new_top, target[0] - new_left] = 255
                    np.testing.assert_array_equal(mask_pixels(painted), expected)
                    current = painted

                old_crop = current["crop_rect_full"]
                old_height = old_crop[3] - old_crop[1]
                old_pixels = mask_pixels(current)
                extended = drag_edit_edge("bottom", current)
                new_bottom = extended["crop_rect_full"][3]
                assert new_bottom < rgb.shape[0]
                extended_pixels = mask_pixels(extended)
                extension_posts = [request for request in api_requests[before_extensions:] if request.method == "POST"]
                assert [request.post_data_json["edge"] for request in extension_posts
                        if urlsplit(request.url).path.endswith("/extend-edit-edge")] == ["left", "top", "right", "bottom"]
                assert all(urlsplit(request.url).path.endswith(("/extend-edit-edge", "/edits"))
                           for request in extension_posts)

                with mutation("/undo") as undo_extension:
                    page.get_by_test_id("undo").click()
                undo_result = undo_extension.value.json()
                assert undo_extension.value.ok, undo_result
                assert undo_result["crop_rect_full"] == old_crop
                np.testing.assert_array_equal(mask_pixels(undo_result), old_pixels)

                with mutation("/redo") as redo_extension:
                    page.get_by_test_id("redo").click()
                redo_result = redo_extension.value.json()
                assert redo_extension.value.ok, redo_result
                assert redo_result["crop_rect_full"] == extended["crop_rect_full"]
                np.testing.assert_array_equal(mask_pixels(redo_result), extended_pixels)

                # Painting to the new bottom edge restores the save-bar edge warning.
                page.get_by_test_id("viewer-fit").click()
                lower_point = (foreground[0], new_bottom - 1)
                with mutation("/edits") as lower_brush:
                    page.get_by_test_id("tool-brush").click()
                    page.get_by_test_id("brush-radius-0").click()
                    page.mouse.click(*point(*lower_point))
                final = lower_brush.value.json()
                assert lower_brush.value.ok, final
                assert lower_brush.value.request.post_data_json["clip_rect"] == [
                    0, old_height, extended_pixels.shape[1], extended_pixels.shape[0],
                ]
                final_pixels = mask_pixels(final)
                np.testing.assert_array_equal(final_pixels[:old_height], old_pixels)
                assert final_pixels[lower_point[1] - old_crop[1], lower_point[0] - old_crop[0]] == 255
                assert np.count_nonzero(final_pixels[old_height:]) == 1

                # The preview uses image-space coordinates even after a crop expansion.
                open_preview.click()
                full_view.click()
                assert_cutout(final)
                extra = (lower_point[0] + 1, lower_point[1])
                dialog.get_by_test_id("cutout-brush").click()
                def brush_in_preview():
                    box = preview_canvas.bounding_box()
                    assert box
                    page.mouse.click(box["x"] + (extra[0] + 0.5) * box["width"] / rgb.shape[1],
                                     box["y"] + (extra[1] + 0.5) * box["height"] / rgb.shape[0])

                with mutation("/edits") as stroke:
                    brush_in_preview()
                assert stroke.value.ok, stroke.value.json()
                expected = final_pixels.copy()
                expected[extra[1] - old_crop[1], extra[0] - old_crop[0]] = 255
                np.testing.assert_array_equal(mask_pixels(stroke.value.json()), expected)
                assert_cutout(stroke.value.json())
                with mutation("/undo") as reverted:
                    dialog.get_by_test_id("cutout-undo").click()
                np.testing.assert_array_equal(mask_pixels(reverted.value.json()), final_pixels)
                assert_cutout(reverted.value.json())
                with mutation("/redo") as repainted:
                    dialog.get_by_test_id("cutout-redo").click()
                np.testing.assert_array_equal(mask_pixels(repainted.value.json()), expected)
                assert_cutout(repainted.value.json())
                dialog.get_by_test_id("close-cutout-preview").click()
                expect(dialog).not_to_be_visible()
                with mutation("/drafts/load") as restored_draft:
                    page.get_by_text("target.png", exact=True).click()
                assert restored_draft.value.ok, restored_draft.value.json()
                final = restored_draft.value.json()["snapshot"]
                assert len(final["frozen_regions"]) == 1
                np.testing.assert_array_equal(mask_pixels(final), expected)
                expect(state).to_have_attribute("data-state", "LOCAL_EDITING")

                before_edited_preview = len(api_requests)
                open_preview.click(timeout=5_000)
                expect(focus_toggle).to_have_attribute("aria-pressed", "true")
                full_view.click()
                final_preview = assert_cutout(final)
                dialog.get_by_test_id("close-cutout-preview").click()
                expect(dialog).not_to_be_visible()
                assert all(request.method != "POST" for request in api_requests[before_edited_preview:])

                inspector = page.get_by_test_id("toggle-inspector")
                inspector.click()
                expect(inspector).to_have_attribute("aria-expanded", "false")
                footer = page.get_by_test_id("save-bar")
                confirm = footer.get_by_role("checkbox", name="已檢查邊緣")
                save = footer.get_by_test_id("save-bar-accept")
                save_next = footer.get_by_test_id("save-and-next")
                expect(confirm).not_to_be_checked()
                expect(save).to_be_disabled()
                expect(save_next).to_be_disabled()
                footer_box = footer.bounding_box()
                checkbox_box = confirm.bounding_box()
                save_box = save.bounding_box()
                assert footer_box and checkbox_box and save_box
                assert footer_box["height"] <= 56, footer_box
                checkbox_center_y = checkbox_box["y"] + checkbox_box["height"] / 2
                save_center_y = save_box["y"] + save_box["height"] / 2
                assert abs(checkbox_center_y - save_center_y) <= 8, (checkbox_box, save_box)
                confirm.check()
                expect(save).to_be_enabled()
                expect(save_next).to_be_enabled()
                with mutation("/accept") as accept_response:
                    save.click()
                assert accept_response.value.ok, accept_response.value.json()
                assert accept_response.value.request.post_data_json["output_grant_id"] == "hostgrant_workspace_2"
                assert accept_response.value.request.post_data_json["acknowledge_warnings"] == ["TOUCHES_WORK_CROP_EDGE"]
                expect(state).to_have_attribute("data-state", "ACCEPTED")
                expect(page.get_by_test_id("work-progress")).to_contain_text("已接受 1")
                sidecar, = output_dir.glob("*.json")
                record = json.loads(sidecar.read_bytes())
                assert "TOUCHES_WORK_CROP_EDGE" in record["acknowledgements"]
                mask_path = output_dir / record["mask"]["filename"]
                mask = np.asarray(Image.open(mask_path).convert("L"))
                accepted_files = {file: _source_hash(file) for file in (sidecar, mask_path)}
                assert accepted_files[mask_path] == record["mask"]["sha256"]
                assert mask.shape == rgb.shape[:2]
                np.testing.assert_array_equal(mask == 255, final_preview)
                assert mask[foreground[1], foreground[0]] == 255
                assert mask[background[1], background[0]] == 0
                assert mask[brush_point[1], brush_point[0]] == 255
                for _, (x, y) in side_targets:
                    assert mask[y, x] == 255
                assert mask[lower_point[1], lower_point[0]] == 255

                _stop(host)
                host = start_host()
                await_ready()
                page.reload()
                open_folders()
                expect(page.get_by_test_id("work-progress")).to_contain_text("已接受 1")
                assert accepted_files == {file: _source_hash(file) for file in accepted_files}
                assert original_source_hash == _source_hash(fixture)
                assert not page_errors
                assert api_requests
                for request in api_requests:
                    assert request.url.startswith(app_origin + "/v1/")
                    for path in (input_dir, output_dir):
                        assert str(path) not in (request.post_data or "")
                        assert all(str(path) not in value for value in request.headers.values())
                resolved_grants = [
                    body["grant_id"] for path, body in manager_calls if path == "/host/grants/resolve"
                ]
                assert resolved_grants.count("hostgrant_workspace_1") >= 2
                assert "hostgrant_workspace_2" in resolved_grants
                browser.close()
        finally:
            _stop(host)
