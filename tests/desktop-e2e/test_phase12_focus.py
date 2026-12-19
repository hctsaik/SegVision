"""Production UI path: bookmarks, transient viewing, candidate pixels, and snapped brush."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from nativeapp_grant_fixture import folder_grant_manager
from PIL import Image
from test_desktop_annotation_loop import ROOT, UI, _free_port, _launch_chromium, _stop, _wait_http


@pytest.mark.skipif(
    not os.environ.get("NATIVEAPP_V2_ROOT"), reason="requires managed NativeApp adapter"
)
def test_focus_shortcuts_and_snapped_brush(tmp_path: Path):
    from playwright.sync_api import expect, sync_playwright

    native = Path(os.environ["NATIVEAPP_V2_ROOT"]).resolve()
    wrapper = native / "integrations" / "segvision" / "http_server.py"
    dataset, output = tmp_path / "images", tmp_path / "output"
    dataset.mkdir()
    output.mkdir()
    rgb = np.zeros((120, 160, 3), dtype=np.uint8)
    rgb[30:90, 50:110] = (30, 180, 55)
    Image.fromarray(rgb).save(dataset / "edge.png")
    port = _free_port()
    origin = f"http://127.0.0.1:{port}"
    with folder_grant_manager(dataset, output) as (manager, _):
        env = {
            **os.environ,
            "NATIVEAPP_API": manager,
            "NATIVEAPP_APP_ID": "segvision",
            "NATIVEAPP_INSTANCE_ID": "parity-instance",
            "NATIVEAPP_INSTANCE_TOKEN": "fixture",
            "SEGVISION_SOURCE": str(ROOT),
            "SEGVISION_UI_DIST": os.environ.get("SEGVISION_FOCUS_DIST", str(UI / "dist")),
            "SEGVISION_OUTPUT": str(output),
            "SEGVISION_ACTOR": "scripted_test",
            "SEGVISION_PREFER_REAL": "0",
        }
        host = subprocess.Popen(
            [sys.executable, str(wrapper), "--port", str(port), "--root", str(ROOT)],
            cwd=native,
            env=env,
        )
        try:
            _wait_http(origin + "/health")
            with sync_playwright() as playwright:
                browser = _launch_chromium(playwright)
                page = browser.new_page(
                    viewport={"width": 1440, "height": 900}, device_scale_factor=2
                )
                page.set_default_timeout(6000)
                errors = []
                changes = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on("request", lambda r: changes.append(r.url) if r.method == "POST" else None)
                page.goto(origin)
                control = page.get_by_test_id
                canvas = control("annotation-canvas")

                def geometry():
                    return page.wait_for_function(
                        """() => {
                        const c = document.querySelector('[data-testid=annotation-canvas]');
                        if (!c?.dataset.imageWidth) return false;
                        const r = c.getBoundingClientRect(), d = c.dataset;
                        if (Math.round(r.width)!==+d.viewWidth || Math.round(r.height)!==+d.viewHeight) return false;
                        return [r.left,r.top,+d.panX,+d.panY,+d.zoom,r.width,r.height];
                        }"""
                    ).json_value()

                def point(x, y):
                    left, top, dx, dy, z, _, _ = geometry()
                    return (left + dx + (x + 0.5) * z, top + dy + (y + 0.5) * z)

                control("open-dataset").click()
                # Opening a folder automatically opens its first image.
                expect(page.get_by_text("edge.png", exact=True)).to_be_visible()
                expect(canvas).to_have_attribute("data-image-width", "160")
                control("viewer-fit").click()
                page.mouse.move(*point(40, 25))
                page.mouse.down()
                page.mouse.move(*point(120, 95), steps=5)
                page.mouse.up()
                expect(control("candidate-3")).to_be_visible()
                page.wait_for_function(
                    """() => {
                      const thumbs = [...document.querySelectorAll('canvas.candidate-thumb')];
                      const pixels = thumbs.flatMap(c => {
                        const data = c.getContext('2d').getImageData(0,0,c.width,c.height).data;
                        return [data.some((v,i)=>i%4===1 && v===180),
                                data.some((v,i)=>i%4===3 && v===255 && data[i-2]===0),
                                data.some((v,i)=>i%4===3 && v===0)];
                      });
                      return thumbs.length === 3 && pixels.every(Boolean);
                    }"""
                )
                control("toggle-rail").click()
                control("viewer-zoom-in").click()
                initial = geometry()
                count = len(changes)
                control("thumbnail-binary").click()
                expect(page.locator("img.candidate-thumb")).to_have_count(3)
                control("thumbnail-binary").click()
                canvas.focus()
                page.keyboard.press("Shift+z")
                expect(page.locator(".inspector")).to_be_hidden()
                assert geometry()[5] > initial[5]
                page.keyboard.press("Shift+9")
                expect(control("focus-object")).to_have_attribute("aria-pressed", "true")
                page.keyboard.press("Escape")
                expect(control("focus-object")).to_have_attribute("aria-pressed", "false")
                expect(page.locator(".inspector")).to_be_hidden()
                page.keyboard.press("Escape")
                expect(control("toggle-inspector")).to_have_attribute("aria-expanded", "true")
                expect(control("toggle-rail")).to_have_attribute("aria-expanded", "false")
                restored = geometry()
                assert restored[4] == initial[4]
                for a, b in [(2, 5), (3, 6)]:
                    assert (
                        abs((initial[b] - restored[b]) / 2 - initial[a] + restored[a]) <= initial[4]
                    )
                page.keyboard.down("v")
                expect(page.locator(".viewer-overlay")).to_be_hidden()
                page.evaluate("window.dispatchEvent(new Event('blur'))")
                expect(page.locator(".viewer-overlay")).to_be_visible()
                page.keyboard.up("v")
                control("legend-toggle").click()
                expect(control("legend-toggle")).to_have_attribute("aria-expanded", "false")
                control("tool-drag").press("ArrowRight")
                for width, height in [(1920, 1080), (1280, 720), (1440, 900)]:
                    page.set_viewport_size({"width": width, "height": height})
                    geometry()
                    expect(control("tool-collapse")).to_be_in_viewport()
                    expect(control("concentrate")).to_be_in_viewport()
                    if os.environ.get("SEGVISION_FOCUS_SCREENSHOTS"):
                        page.screenshot(
                            path=str(
                                Path(os.environ["SEGVISION_FOCUS_SCREENSHOTS"])
                                / f"focus-{width}.png"
                            )
                        )
                control("tool-drag").press("Home")
                control("tool-collapse").click()
                expect(control("tool-brush")).to_be_hidden()
                control("tool-collapse").click()
                control("tool-brush").click()
                handle = control("tool-drag")
                grip = handle.bounding_box()
                page.mouse.move(grip["x"] + 6, grip["y"] + 8)
                page.mouse.down()
                page.mouse.move(grip["x"] + 136, grip["y"] + 68, steps=6)
                page.mouse.up()
                assert handle.bounding_box()["x"] - grip["x"] > 100
                expect(handle).to_have_attribute("aria-expanded", "false")
                handle.press("Home")
                control("main-loupe").click()
                control("main-snap").click()
                page.mouse.move(*point(46, 60))
                expect(control("brush-cursor")).to_have_attribute("data-x", "49")
                expect(control("brush-loupe")).to_contain_text("49, 60")
                control("panel-candidates").click()
                control("open-cutout-preview").click()
                preview = control("cutout-preview-dialog")
                control("cutout-brush").click()
                expect(control("cutout-snap")).to_have_attribute("aria-pressed", "true")
                raster = control("cutout-preview-canvas")
                x, y = raster.evaluate(
                    """c => {
                        const r=c.getBoundingClientRect(), d=c.dataset;
                        return [r.left+(46.5-d.offsetX)*d.zoom, r.top+(60.5-d.offsetY)*d.zoom];
                    }"""
                )
                page.mouse.move(x, y)
                expect(preview.get_by_test_id("brush-loupe")).to_contain_text("49, 60")
                page.keyboard.press("Escape")
                expect(preview).to_be_hidden()
                page.mouse.move(*point(46, 60))
                expect(control("brush-cursor")).to_have_attribute("data-x", "49")
                assert len(changes) == count
                with page.expect_response(lambda r: r.url.endswith("/edits")) as edit:
                    page.mouse.click(*point(46, 60))
                assert edit.value.ok
                data = edit.value.json()
                x0, y0, _, _ = data["crop_rect_full"]
                assert edit.value.request.post_data_json["points"] == [[49 - x0, 60 - y0]]
                expect(control("tool-point")).to_be_enabled()
                control("main-snap").click()
                control("viewer-fit").click()
                page.mouse.move(*point(46, 60))
                expect(control("brush-cursor")).to_have_attribute("data-x", "46")
                with page.expect_response(lambda r: r.url.endswith("/edits")) as edge:
                    page.mouse.click(*point(x0, 60))
                assert edge.value.ok
                assert edge.value.request.post_data_json["points"] == [[0, 60 - y0]]
                warning = control("confirm-mask-warnings")
                expect(warning).to_be_visible()
                page.set_viewport_size({"width": 1280, "height": 720})
                control("concentrate").click()
                expect(warning).to_be_in_viewport()
                expect(control("save-bar-accept")).to_be_disabled()
                expect(control("save-bar-review")).to_be_in_viewport()
                if os.environ.get("SEGVISION_FOCUS_SCREENSHOTS"):
                    page.screenshot(
                        path=str(
                            Path(os.environ["SEGVISION_FOCUS_SCREENSHOTS"]) / "focus-warning.png"
                        )
                    )
                assert not errors
                browser.close()
        finally:
            _stop(host)
