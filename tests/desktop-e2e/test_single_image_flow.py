"""Exercise main-canvas modes, non-destructive edge drag, QA and explicit save."""

import os
from contextlib import contextmanager
from pathlib import Path

import numpy as np
from playwright.sync_api import expect
from test_phase12_journeys import _mask, _point, _post, _workspace


def _capture(page, name):
    if where := os.environ.get("SEGVISION_P12_SCREENSHOTS"):
        page.screenshot(path=Path(where) / f"local-{name}.png", scale="css")


def test_inspect_drag_review_and_advance(tmp_path):
    with contextmanager(_workspace)(tmp_path, extra=1) as (page, outputs, selected, rgb):
        tool = page.get_by_test_id
        canvas = tool("annotation-canvas")
        mask = _mask(page, selected)
        session = canvas.get_attribute("data-session-id")
        page.set_viewport_size({"width": 1280, "height": 720})
        tool("viewer-fit").click()
        expect(tool("extend-edit-edge-bottom")).to_be_visible()
        assert page.locator(".viewer-actions").bounding_box()["height"] <= 38
        _capture(page, "flow-edit")
        tool("view-cutout").click()
        expect(page.locator(".viewer-overlay")).to_be_hidden()

        # Sample each image pixel at its centre, independent of zoom and device scale.
        def pixels():
            result = canvas.evaluate("""c => {
              const d=c.dataset, scale=c.width / +d.viewWidth;
              const a=c.getContext('2d').getImageData(0,0,c.width,c.height).data;
              const rgba=[];
              for (let y=0;y<120;y++) for (let x=0;x<160;x++) {
                const u=Math.floor((+d.panX+(x+.5)*+d.zoom)*scale);
                const v=Math.floor((+d.panY+(y+.5)*+d.zoom)*scale);
                const i=(v*c.width+u)*4;
                rgba.push(...a.slice(i,i+4));
              }
              return rgba;
            }""")
            return np.asarray(result, dtype=np.uint8).reshape(120, 160, 4)

        shown = pixels()
        np.testing.assert_array_equal(shown[:, :, 3], mask * 255)
        np.testing.assert_array_equal(shown[mask, :3], rgb[mask])
        _capture(page, "flow-cutout")
        for option in ("2", "3", "1"):
            choice = _post(page, "/select", lambda option=option: page.keyboard.press(option))
            expect(tool("view-cutout")).to_have_attribute("aria-pressed", "true")
            expect(tool("view-cutout")).to_be_enabled()
            expect(canvas).to_have_attribute("data-image-width", "160")
            expected = _mask(page, choice)
            page.wait_for_function("""() => !document.querySelector('.compute-banner')""")
            np.testing.assert_array_equal(pixels()[:, :, 3], expected * 255)
        tool("view-compare").click()
        slider = page.get_by_role("slider", name="原圖與去背分界")
        expect(slider).to_be_visible()
        compared = pixels()
        np.testing.assert_array_equal(compared[:, :78, :3], rgb[:, :78])
        np.testing.assert_array_equal(compared[:, 82:], shown[:, 82:])
        _capture(page, "flow-compare")
        slider.press("Home")
        np.testing.assert_array_equal(pixels(), shown)
        tool("view-original").click()
        np.testing.assert_array_equal(pixels()[:, :, :3], rgb)
        page.keyboard.press("Escape")
        expect(tool("toggle-mask")).to_have_attribute("aria-pressed", "true")
        for edge in ("left", "top", "right", "bottom"):
            expect(tool("extend-edit-edge-" + edge)).to_be_visible()
        handle = tool("extend-edit-edge-bottom")
        handle.focus()
        handle.press("ArrowDown")
        handle.press("Escape")
        expect(page.locator(".edit-crop-preview")).to_have_count(0)
        rect = handle.bounding_box()
        x, y = rect["x"] + rect["width"] / 2, rect["y"] + rect["height"] / 2
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x, y + 4 * float(canvas.get_attribute("data-zoom")), steps=4)
        expect(page.locator(".edit-crop-preview")).to_be_visible()
        after = _post(page, "/extend-edit-edge", page.mouse.up)
        assert after["crop_rect_full"][-1] == selected["crop_rect_full"][-1] + 4
        np.testing.assert_array_equal(_mask(page, after), mask)
        expect(tool("tool-brush")).to_have_attribute("aria-pressed", "true")
        tool("brush-radius-0").click()
        left, _, _, bottom = after["crop_rect_full"]
        # Deliberately put two isolated pixels in the new strip.
        for offset in (8, 20):
            expect(canvas).to_have_attribute("data-image-width", "160")
            point = _point(page, left + offset, bottom - 2)
            hit = page.evaluate("p => document.elementFromPoint(...p)?.outerHTML.slice(0,120)", point)
            assert "annotation-canvas" in hit, (hit, point)
            _post(page, "/edits", lambda point=point: page.mouse.click(*point))
        expect(tool("issue-count")).to_be_visible()
        tool("panel-check").click()
        expect(tool("issue-marker")).to_be_visible()
        page.get_by_role("button", name="下一處", exact=True).click()
        page.get_by_role("button", name="上一處", exact=True).click()
        _capture(page, "flow-review")
        assert not list(outputs.glob("*.json"))
        if tool("confirm-mask-warnings").is_visible():
            tool("confirm-mask-warnings").check()
        expect(tool("save-and-next")).to_have_attribute("title", "儲存後開啟 z000.png（Enter）")
        _post(page, "/accept", tool("save-and-next").click)
        expect(tool("workflow-state")).to_have_attribute("data-state", "IMAGE_OPEN")
        expect(canvas).not_to_have_attribute("data-session-id", session)
        expect(tool("issue-marker")).to_have_count(0)
        assert len(list(outputs.glob("*.json"))) == 1
