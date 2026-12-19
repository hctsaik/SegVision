"""Chromium E2E against Vite and a real localhost SegVision sidecar."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import numpy as np
import pytest
from nativeapp_grant_fixture import folder_grant_manager
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "apps" / "desktop-ui"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_http(
    url: str, *, headers: dict[str, str] | None = None, timeout: float = 20.0
) -> None:
    import httpx

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            response = httpx.get(url, headers=headers, timeout=1.0)
            if response.is_success:
                return
        except httpx.HTTPError:
            time.sleep(0.2)
            continue
        time.sleep(0.2)
    raise RuntimeError(f"timeout waiting for {url}")


def _stop(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _launch_chromium(playwright):
    """Use Playwright Chromium by default, or a named installed browser when requested."""
    channel = os.environ.get("SEGVISION_CHROMIUM_CHANNEL")
    if channel:
        return playwright.chromium.launch(channel=channel)
    return playwright.chromium.launch()


@pytest.fixture
def dataset(tmp_path: Path) -> tuple[Path, np.ndarray, np.ndarray]:
    rgb = np.zeros((120, 160, 3), dtype=np.uint8)
    rgb[30:90, 45:125] = (80, 0, 0)
    Image.fromarray(rgb).save(tmp_path / "part.png")
    gold = np.zeros((120, 160), dtype=np.uint8)
    gold[30:90, 45:125] = 255
    Image.fromarray(gold, mode="L").save(tmp_path / "part_gold.png")
    (tmp_path / "manifest.json").write_text(
        json.dumps({"class_id": "part", "items": ["part.png"]}), encoding="utf-8"
    )
    return tmp_path, rgb, gold


@pytest.mark.skipif(os.environ.get("SEGVISION_SKIP_PLAYWRIGHT") == "1", reason="playwright disabled")
@pytest.mark.parametrize("outcome", ["accept", "needs_review"])
def test_chromium_open_overlay_roi_and_persisted_outcome(
    dataset: tuple[Path, np.ndarray, np.ndarray], tmp_path: Path, outcome: str
):
    pytest.importorskip("playwright.sync_api")
    dataset_root, expected_rgb, expected_gold = dataset
    if outcome == "needs_review":
        next_rgb = np.zeros_like(expected_rgb)
        next_rgb[20:70, 35:95] = (100, 20, 10)
        Image.fromarray(next_rgb).save(dataset_root / "part_b.png")
        manifest_path = dataset_root / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["items"].append("part_b.png")
        for name in [*(f"sample-{i}.png" for i in range(30)), "ski-3.png"]:
            Image.fromarray(next_rgb).save(dataset_root / name)
            manifest["items"].append(name)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    secret = "e2e-secret"
    ui_port = _free_port()
    env = os.environ.copy()
    env["CUDA_VISIBLE_DEVICES"] = "-1"
    sidecar = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "segvision.transport.desktop_api",
            "--secret",
            secret,
            "--port",
            "0",
            "--actor",
            "scripted_test",
            "--dev-origin",
            f"http://127.0.0.1:{ui_port}",
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert sidecar.stdout is not None
    ready = json.loads(sidecar.stdout.readline())
    sidecar_port = int(ready["port"])
    headers = {
        "X-SegVision-Launch-Secret": secret,
        "X-SegVision-Protocol-Version": "1.1",
        "X-SegVision-Host-Proxy": "1",
        "X-SegVision-Resolved-Path": str(dataset_root),
    }
    _wait_http(f"http://127.0.0.1:{sidecar_port}/v1/health", headers=headers)
    npx = shutil.which("npx.cmd") or shutil.which("npx") or "npx"
    ui = subprocess.Popen(
        [npx, "vite", "--host", "127.0.0.1", "--port", str(ui_port)],
        cwd=str(UI),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_http(f"http://127.0.0.1:{ui_port}/")
        from playwright.sync_api import sync_playwright

        output = tmp_path / "out"
        output.mkdir()
        with sync_playwright() as p:
            browser = _launch_chromium(p)
            page = browser.new_page()
            page_errors: list[str] = []
            console_errors: list[str] = []
            opened_dataset_ids: list[str] = []
            page.on(
                "response",
                lambda response: opened_dataset_ids.append(response.json()["dataset_id"])
                if response.url.endswith("/v1/datasets/open")
                else None,
            )
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on(
                "console",
                lambda message: console_errors.append(message.text)
                if message.type == "error"
                else None,
            )
            from urllib.parse import quote

            url = (
                f"http://127.0.0.1:{ui_port}/?e2e=1"
                f"&sidecar=http://127.0.0.1:{sidecar_port}"
                f"&secret={secret}"
                f"&dataset={quote(str(dataset_root), safe='')}"
                f"&output={quote(str(output))}"
            )
            page.goto(url)
            page.get_by_test_id("open-dataset").click()
            page.get_by_text("part.png").click()
            page.get_by_test_id("choose-output").click()
            assert page.get_by_test_id("output-grant").is_visible()
            page.wait_for_selector('[data-testid="workflow-state"][data-state="IMAGE_OPEN"]')
            canvas = page.get_by_test_id("annotation-canvas")
            page.wait_for_function(
                """() => {
                    const canvas = document.querySelector('[data-testid=annotation-canvas]');
                    return canvas?.getAttribute('data-image-width') === '160'
                        && canvas?.getAttribute('data-image-height') === '120';
                    }"""
            )
            box = canvas.bounding_box()
            assert box

            def image_css(x: int, y: int) -> tuple[float, float]:
                values = canvas.evaluate(
                    """(node) => ({
                        zoom: Number(node.getAttribute('data-zoom')),
                        panX: Number(node.getAttribute('data-pan-x')),
                        panY: Number(node.getAttribute('data-pan-y')),
                    })"""
                )
                return (
                    box["x"] + values["panX"] + (x + 0.5) * values["zoom"],
                    box["y"] + values["panY"] + (y + 0.5) * values["zoom"],
                )

            source_pixel = canvas.evaluate(
                    """(node) => {
                        const zoom = Number(node.getAttribute('data-zoom'));
                        const panX = Number(node.getAttribute('data-pan-x'));
                        const panY = Number(node.getAttribute('data-pan-y'));
                        const sx = node.width / node.clientWidth;
                        const sy = node.height / node.clientHeight;
                        return Array.from(node.getContext('2d').getImageData(
                            Math.round((panX + 1.5 * zoom) * sx),
                            Math.round((panY + 1.5 * zoom) * sy), 1, 1
                        ).data);
                    }"""
            )
            assert source_pixel == [*expected_rgb[1, 1].tolist(), 255]
            overlay_pixel = canvas.evaluate(
                    """(node) => {
                        const zoom = Number(node.getAttribute('data-zoom'));
                        const panX = Number(node.getAttribute('data-pan-x'));
                        const panY = Number(node.getAttribute('data-pan-y'));
                        const sx = node.width / node.clientWidth;
                        const sy = node.height / node.clientHeight;
                        return Array.from(node.getContext('2d').getImageData(
                            Math.round((panX + 60.5 * zoom) * sx),
                            Math.round((panY + 50.5 * zoom) * sy), 1, 1
                        ).data);
                    }"""
            )
            assert expected_gold[50, 60] == 255
            assert overlay_pixel[0] > expected_rgb[50, 60, 0]
            assert overlay_pixel[2] > expected_rgb[50, 60, 2], "viewer gold overlay was not composed"
            page.get_by_test_id("tool-roi").click()
            x0, y0 = image_css(70, 50)
            x1, y1 = image_css(130, 95)
            page.mouse.click(x0, y0)
            page.mouse.click(x1, y1)
            page.wait_for_timeout(1000)
            page.wait_for_function(
                "() => document.querySelector('[data-testid=annotation-canvas]')?.getAttribute('data-user-roi') === '70,50,131,96'"
            )
            assert page.get_by_test_id("candidate-1").is_visible()
            session_id = canvas.get_attribute("data-session-id")
            assert session_id
            import httpx

            snapshot = httpx.get(
                f"http://127.0.0.1:{sidecar_port}/v1/sessions/{session_id}", headers=headers
            ).json()
            assert snapshot["image_id"] == "part"
            assert snapshot["user_roi_full"] == [70, 50, 131, 96]
            crop = snapshot["crop_rect_full"]
            assert crop
            candidate_x, candidate_y = int(crop[2]) - 3, int(crop[1]) + 3
            assert expected_gold[candidate_y, candidate_x] == 0
            page.wait_for_function(
                """([x, y]) => {
                    const canvas = document.querySelector('[data-testid=annotation-canvas]');
                    if (!(canvas instanceof HTMLCanvasElement)) return false;
                    const zoom = Number(canvas.getAttribute('data-zoom'));
                    const panX = Number(canvas.getAttribute('data-pan-x'));
                    const panY = Number(canvas.getAttribute('data-pan-y'));
                    const sx = canvas.width / canvas.clientWidth;
                    const sy = canvas.height / canvas.clientHeight;
                    const pixel = canvas.getContext('2d')?.getImageData(
                        Math.round((panX + (x + 0.5) * zoom) * sx),
                        Math.round((panY + (y + 0.5) * zoom) * sy), 1, 1
                    ).data;
                    return Boolean(pixel && Math.max(pixel[0], pixel[1], pixel[2]) > 0);
                }""",
                arg=[candidate_x, candidate_y],
            )
            mask_token = snapshot["assets"]["mask"]
            assert mask_token
            mask_response = httpx.get(
                f"http://127.0.0.1:{sidecar_port}/v1/assets/{mask_token}", headers=headers
            )
            assert mask_response.headers["content-type"].startswith("image/png")
            actual_mask = np.asarray(Image.open(io.BytesIO(mask_response.content)).convert("L"))
            expected_mask = np.zeros_like(actual_mask)
            expected_mask[
                2 : max(6, actual_mask.shape[0] - 2),
                2 : max(6, actual_mask.shape[1] - 2),
            ] = 255
            assert hashlib.sha256(actual_mask.tobytes()).hexdigest() == hashlib.sha256(
                expected_mask.tobytes()
            ).hexdigest()
            if outcome == "accept":
                page.get_by_test_id("accept").click()
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=workflow-state]')?.getAttribute('data-state') === 'ACCEPTED'"
                )
                assert list(output.glob("*.json"))
                assert list(output.glob("*.png"))
            else:
                page.get_by_test_id("save-bar-review").click()
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=workflow-state]')?.getAttribute('data-state') === 'NEEDS_REVIEW'"
                )
                assert page.get_by_test_id("review-saved-bar").is_visible()
                assert page.get_by_test_id("next-after-review").is_enabled()
                reviewed = httpx.get(
                    f"http://127.0.0.1:{sidecar_port}/v1/sessions/{session_id}", headers=headers
                ).json()
                assert reviewed["workflow_state"] == "NEEDS_REVIEW"
                assert reviewed["persist"] == {
                    "kind": "needs_review",
                    "training_eligible": False,
                    "reason": "needs review",
                }
                review_path = output / "review" / "part.json"
                assert review_path.is_file()
                review_record = json.loads(review_path.read_text(encoding="utf-8"))
                assert review_record["status"] == "needs_review"
                assert review_record["training_eligible"] is False
                assert review_record["reason"] == "needs review"
                assert not list(output.glob("*.json")), "review must not publish an accepted sidecar"
                assert not list(output.glob("*.png")), "review must not publish an accepted mask"
                draft = review_record["draft"]
                assert draft and draft["filename"]
                draft_path = output / "review" / draft["filename"]
                assert draft_path.is_file()
                assert hashlib.sha256(draft_path.read_bytes()).hexdigest() == draft["sha256"]
                work_status = httpx.get(
                    f"http://127.0.0.1:{sidecar_port}/v1/datasets/{opened_dataset_ids[-1]}/work-status",
                    headers={**headers, "X-SegVision-Output-Path": str(output)},
                )
                assert work_status.status_code == 200, work_status.text
                assert work_status.json()["items"][0]["status"] == "needs-review", work_status.json()
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=work-progress]')?.textContent?.includes('待複核 1')"
                )
                page.get_by_test_id("next-after-review").click()
                page.wait_for_function(
                    """(priorSessionId) => {
                        const canvas = document.querySelector('[data-testid=annotation-canvas]');
                        const nextSessionId = canvas?.getAttribute('data-session-id');
                        return Boolean(nextSessionId && nextSessionId !== priorSessionId);
                    }""",
                    arg=session_id,
                )
                next_session_id = page.get_by_test_id("annotation-canvas").get_attribute("data-session-id")
                assert next_session_id and next_session_id != session_id
                next_snapshot = httpx.get(
                    f"http://127.0.0.1:{sidecar_port}/v1/sessions/{next_session_id}", headers=headers
                ).json()
                assert next_snapshot["image_id"] == "part_b"
                assert next_snapshot["workflow_state"] == "IMAGE_OPEN"
                _review_journey(page, dataset_root, output, next_rgb, headers, sidecar_port)
            assert not page_errors
            assert not console_errors
            browser.close()
    finally:
        _stop(sidecar)
        _stop(ui)


@pytest.mark.skipif(
    not os.environ.get("NATIVEAPP_V2_ROOT"),
    reason="set NATIVEAPP_V2_ROOT to run the public NativeApp web-host journey",
)
@pytest.mark.parametrize("simulate_clock_discontinuity", [False, True])
def test_nativeapp_public_same_origin_web_host_reaches_visible_segmentation_flow(
    dataset: tuple[Path, np.ndarray, np.ndarray],
    tmp_path: Path,
    simulate_clock_discontinuity: bool,
    request: pytest.FixtureRequest,
):
    """Exercise the built React UI through NativeApp's public same-origin web host."""
    pytest.importorskip("playwright.sync_api")
    dataset_root, _expected_rgb, _expected_gold = dataset
    source_hashes = {
        path.relative_to(dataset_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in dataset_root.iterdir()
        if path.is_file()
    }
    assert source_hashes, "the fixture must contain source files to protect"
    nativeapp_root = Path(os.environ["NATIVEAPP_V2_ROOT"]).expanduser().resolve()
    wrapper = nativeapp_root / "integrations" / "segvision" / "http_server.py"
    if not wrapper.is_file():
        pytest.fail(f"NativeApp SegVision integration host is missing: {wrapper}")
    ui_dist = UI / "dist"
    if not (ui_dist / "index.html").is_file():
        pytest.fail(f"Build SegVision React before this E2E: {ui_dist}")

    output = tmp_path / "nativeapp-output"
    output.mkdir()
    labelme_output = tmp_path / "labelme-output"
    labelme_output.mkdir()
    fixture_resources = ExitStack()
    request.addfinalizer(fixture_resources.close)
    grant_host, _grant_requests = fixture_resources.enter_context(folder_grant_manager(
        dataset_root, output,
        dataset_root, output, labelme_output,
        dataset_root, output,
    ))
    use_real_model = os.environ.get("SEGVISION_TEST_PREFER_REAL") == "1"
    host_port = _free_port()
    host_url = f"http://127.0.0.1:{host_port}"
    log_path = tmp_path / "nativeapp-segvision-host.log"
    env = os.environ.copy()
    env.update(
        {
            "CUDA_VISIBLE_DEVICES": "-1",
            "SEGVISION_SOURCE": str(ROOT),
            "SEGVISION_UI_DIST": str(ui_dist),
            "SEGVISION_DATASET": str(dataset_root),
            "SEGVISION_OUTPUT": str(output),
            "SEGVISION_PREFER_REAL": "1" if use_real_model else "0",
            "SEGVISION_ACTOR": "scripted_test",
            "NATIVEAPP_API": grant_host,
            "NATIVEAPP_APP_ID": "segvision",
            "NATIVEAPP_INSTANCE_ID": "parity-instance",
            "NATIVEAPP_INSTANCE_TOKEN": "scripted-grant-fixture",
        }
    )
    if use_real_model:
        model_config = os.environ.get("SEGVISION_TEST_MOBILESAM_CONFIG")
        if not model_config:
            pytest.fail("set SEGVISION_TEST_MOBILESAM_CONFIG to the authorized local-evaluation config")
        model_config_path = Path(model_config).expanduser().resolve()
        if not model_config_path.is_file():
            pytest.fail(f"MobileSAM local-evaluation config is missing: {model_config_path}")
        env["SEGVISION_MOBILESAM_CONFIG"] = str(model_config_path)

    def start_host(log_mode: str) -> subprocess.Popen[str]:
        with log_path.open(log_mode, encoding="utf-8") as log_file:
            return subprocess.Popen(
                [
                    sys.executable,
                    str(wrapper),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(host_port),
                    "--root",
                    str(ROOT),
                ],
                cwd=str(nativeapp_root),
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )

    host = start_host("w")
    try:
        try:
            _wait_http(host_url + "/health", timeout=240 if use_real_model else 45)
        except RuntimeError as exc:
            detail = log_path.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(f"NativeApp SegVision web host failed to start:\n{detail}") from exc

        from playwright.sync_api import expect, sync_playwright

        with sync_playwright() as playwright:
            browser = _launch_chromium(playwright)
            page = browser.new_page()
            requests: list[str] = []
            responses: list[tuple[str, int, str]] = []
            page_errors: list[str] = []
            page.on("request", lambda request: requests.append(request.url) if "/v1/" in request.url else None)
            page.on(
                "response",
                lambda response: responses.append((response.url, response.status, response.text()))
                if "/v1/" in response.url
                else None,
            )
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.goto(host_url)
            expect(page.get_by_test_id("open-dataset")).to_be_visible()
            assert page.evaluate("window.NATIVEAPP_LOCAL_API") == ""
            assert page.evaluate("Boolean(window.__SEGVISION_CIM_HOST__)") is True
            if use_real_model:
                health = page.evaluate("async () => await window.__SEGVISION_CIM_HOST__.engineHealth()")
                assert health["backend"]["name"] == "mobilesam", health
                assert health["backend"]["approval_scope"] == "local_evaluation", health
                assert health["backend"]["release_approved"] is False, health

            page.get_by_test_id("open-dataset").click()
            try:
                expect(page.get_by_text("part.png")).to_be_visible(timeout=10_000)
            except AssertionError as exc:
                raise AssertionError(
                    f"Dataset list did not render. UI text: {page.locator('body').inner_text()}; "
                    f"API responses: {responses}"
                ) from exc
            page.get_by_text("part.png").click()
            page.get_by_test_id("choose-output").click()
            expect(page.get_by_test_id("output-grant")).to_be_visible()
            page.wait_for_selector('[data-testid="workflow-state"][data-state="IMAGE_OPEN"]')

            canvas = page.get_by_test_id("annotation-canvas")
            page.wait_for_function(
                """() => {
                    const canvas = document.querySelector('[data-testid=annotation-canvas]');
                    return canvas?.getAttribute('data-image-width') === '160'
                        && canvas?.getAttribute('data-image-height') === '120';
                }"""
            )
            box = canvas.bounding_box()
            assert box
            viewport = canvas.evaluate(
                """(node) => ({
                    zoom: Number(node.getAttribute('data-zoom')),
                    panX: Number(node.getAttribute('data-pan-x')),
                    panY: Number(node.getAttribute('data-pan-y')),
                })"""
            )
            point = lambda x, y: (
                box["x"] + viewport["panX"] + (x + 0.5) * viewport["zoom"],
                box["y"] + viewport["panY"] + (y + 0.5) * viewport["zoom"],
            )
            page.get_by_test_id("tool-roi").click()
            page.mouse.click(*point(70, 50))
            page.mouse.click(*point(130, 95))
            expect(page.get_by_test_id("candidate-1")).to_be_visible(timeout=30_000)
            page.get_by_test_id("candidate-1").click()
            # Make a local correction and verify the persisted draft survives
            # a complete web-host restart before the explicit Accept.
            page.keyboard.press("]")
            expect(page.get_by_test_id("workflow-state")).to_have_attribute(
                "data-state", "LOCAL_EDITING", timeout=30_000
            )
            expect(page.get_by_test_id("draft-status")).to_contain_text("已自動儲存", timeout=30_000)
            draft_sidecars = list((dataset_root / "drafts").rglob("*.json"))
            assert draft_sidecars
            latest_draft = max(draft_sidecars, key=lambda path: path.stat().st_mtime_ns)
            draft_bytes = latest_draft.read_bytes()
            draft_record = json.loads(draft_bytes)
            original_roi_origin = draft_record["checkpoint"]["state"]["items"]["first_roi_locked_at"]
            if simulate_clock_discontinuity:
                # Isolated fixture: simulate a different OS clock epoch without
                # changing the host clock or claiming a physical reboot.
                checkpoint = draft_record["checkpoint"]
                checkpoint["state"]["items"]["clock_origin_id"] = "simulated-other-boot"
                canonical = json.dumps(checkpoint["state"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                checkpoint["sha256"] = hashlib.sha256(canonical).hexdigest()
                draft_bytes = json.dumps(draft_record, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8") + b"\n"
                latest_draft.write_bytes(draft_bytes)
            draft_mask_path = latest_draft.parent / draft_record["mask"]["path"]
            draft_mask_bytes = draft_mask_path.read_bytes()
            assert hashlib.sha256(draft_mask_bytes).hexdigest() == draft_record["mask"]["sha256"]
            original_host_pid = host.pid
            _stop(host)
            host = start_host("a")
            _wait_http(host_url + "/health", timeout=240 if use_real_model else 45)
            assert host.pid != original_host_pid
            page.goto(host_url)
            with page.expect_response(lambda response: "/v1/drafts/load" in response.url) as restore_response:
                page.get_by_test_id("open-dataset").click()
            expect(page.get_by_text("part.png")).to_be_visible(timeout=10_000)
            expect(page.get_by_test_id("workflow-state")).to_have_attribute(
                "data-state", "LOCAL_EDITING", timeout=30_000
            )
            if simulate_clock_discontinuity:
                expect(page.get_by_test_id("roi-timing-unavailable")).to_be_visible()
                assert page.get_by_test_id("roi-timer").count() == 0
            assert latest_draft.read_bytes() == draft_bytes
            assert draft_mask_path.read_bytes() == draft_mask_bytes
            assert restore_response.value.status == 200
            restored_snap = restore_response.value.json()["snapshot"]
            restored_mask_bytes = bytes(page.evaluate(
                """async (token) => {
                    const asset = await window.__SEGVISION_CIM_HOST__.loadAsset(token);
                    const response = await fetch(asset.url);
                    return Array.from(new Uint8Array(await response.arrayBuffer()));
                }""",
                restored_snap["assets"]["mask"],
            ))
            restored_mask = np.asarray(Image.open(io.BytesIO(restored_mask_bytes)).convert("L")) > 127
            draft_mask = np.asarray(Image.open(io.BytesIO(draft_mask_bytes)).convert("L")) > 127
            x0, y0, x1, y1 = restored_snap["crop_rect_full"]
            np.testing.assert_array_equal(restored_mask, draft_mask[y0:y1, x0:x1])
            evidence_dir = output / ".test-evidence"
            evidence_dir.mkdir()
            (evidence_dir / "draft-sidecar.json.bin").write_bytes(draft_bytes)
            (evidence_dir / "draft-mask.png.bin").write_bytes(draft_mask_bytes)
            (evidence_dir / "restored-crop.png.bin").write_bytes(restored_mask_bytes)
            (evidence_dir / "restored-snapshot.json.bin").write_text(json.dumps(restored_snap), encoding="utf-8")
            expect(page.get_by_test_id("undo")).to_be_enabled()
            page.get_by_test_id("undo").click()
            expect(page.get_by_test_id("redo")).to_be_enabled()
            page.get_by_test_id("redo").click()
            expect(page.get_by_test_id("redo")).to_be_disabled()
            expect(page.get_by_test_id("draft-status")).to_contain_text("已自動儲存", timeout=30_000)
            page.get_by_test_id("choose-output").click()
            expect(page.get_by_test_id("output-grant")).to_be_visible()
            # The real CPU model can touch the crop edge on this fixture. Exercise
            # the explicit review gate as scripted_test before testing lock retry.
            if use_real_model and restored_snap["warnings"]:
                assert {w["code"] for w in restored_snap["warnings"]} == {
                    "TOUCHES_WORK_CROP_EDGE"
                }
                expect(page.get_by_test_id("save-bar-accept")).to_be_disabled()
                page.get_by_test_id("confirm-mask-warnings").check()
                expect(page.get_by_test_id("save-bar-accept")).to_be_enabled()
            # Simulate another save holding the output-key lock.  The UI must
            # preserve the candidate and permit the same user action to retry.
            accept_lock = output / ".part.accept.lock"
            accept_lock.write_bytes(b"synthetic in-flight save")
            candidate_before = page.get_by_test_id("candidate-1").count()
            page.get_by_test_id("accept").click()
            expect(page.get_by_test_id("operation-error")).to_contain_text("正在儲存", timeout=30_000)
            assert accept_lock.read_bytes() == b"synthetic in-flight save"
            assert not list(output.glob("*.json"))
            assert page.get_by_test_id("candidate-1").count() == candidate_before
            accept_lock.unlink()
            page.get_by_test_id("accept").click()
            expect(page.get_by_test_id("workflow-state")).to_have_attribute(
                "data-state", "ACCEPTED", timeout=30_000
            )
            expect(page.get_by_test_id("work-progress")).to_contain_text("已接受 1", timeout=30_000)

            sidecars = list(output.glob("*.json"))
            assert len(sidecars) == 1, sidecars
            sidecar_bytes = sidecars[0].read_bytes()
            record = json.loads(sidecar_bytes)
            assert record["status"] == "accepted"
            assert record["acceptance_actor"] == "scripted_test"
            assert record["training_eligible"] is True
            assert record["image"]["image_id"] == "part"
            if simulate_clock_discontinuity:
                assert record["schema_version"] == 3
                assert record["timing"]["measurement_status"] == "not_comparable_clock_discontinuity"
                assert record["timing"]["first_roi_locked_ns"] == int(original_roi_origin * 1_000_000_000)
                assert record["timing"]["annotation_time_ms"] is None
                assert record["timing"]["within_30_accept"] is False
            else:
                assert record["schema_version"] == 2
            assert record["ancestry"][0]["provenance"] == draft_record["ancestry"]
            assert record["operations"] == draft_record["operation_history"]
            assert any(entry["provenance"]["generator_kind"] == "model" for entry in record["ancestry"])
            mask_path = output / record["mask"]["filename"]
            assert mask_path.is_file()
            mask_bytes = mask_path.read_bytes()
            assert hashlib.sha256(mask_bytes).hexdigest() == record["mask"]["sha256"]
            accepted_mask = np.asarray(Image.open(io.BytesIO(mask_bytes)).convert("L"))
            assert accepted_mask.shape == (120, 160)
            assert set(np.unique(accepted_mask).tolist()) <= {0, 255}
            assert np.any(accepted_mask)
            page.get_by_test_id("labelme-preview").click()
            expect(page.get_by_test_id("labelme-preview-result")).to_be_visible(timeout=30_000)
            if page.get_by_test_id("labelme-ack-cleanup").is_visible():
                page.get_by_test_id("labelme-ack-cleanup").click()
            page.get_by_test_id("labelme-export").click()
            expect(page.get_by_test_id("operation-error")).to_contain_text("已有同名", timeout=30_000)
            assert sidecars[0].read_bytes() == sidecar_bytes
            assert mask_path.read_bytes() == mask_bytes
            page.get_by_test_id("choose-output").click()
            expect(page.get_by_test_id("output-grant")).to_contain_text("labelme-output", timeout=30_000)
            page.get_by_test_id("labelme-export").click()
            expect(page.get_by_test_id("save-note")).to_contain_text("LabelMe JSON 已輸出", timeout=30_000)
            assert page.get_by_test_id("operation-error").count() == 0
            assert json.loads((labelme_output / "part.json").read_text(encoding="utf-8"))["imagePath"] == "part.png"
            assert sidecars[0].read_bytes() == sidecar_bytes
            assert mask_path.read_bytes() == mask_bytes
            assert requests
            unexpected = [url for url in requests if not url.startswith(host_url + "/v1/")]
            assert not unexpected, unexpected
            assert not page_errors

            first_host_pid = host.pid
            _stop(host)
            host.wait(timeout=15)
            assert host.poll() is not None
            host = start_host("a")
            try:
                _wait_http(host_url + "/health", timeout=240 if use_real_model else 45)
            except RuntimeError as exc:
                detail = log_path.read_text(encoding="utf-8", errors="replace")
                raise RuntimeError(f"Restarted NativeApp SegVision web host failed to start:\n{detail}") from exc
            assert host.pid != first_host_pid

            page.goto(host_url)
            expect(page.get_by_test_id("open-dataset")).to_be_visible()
            assert page.evaluate("window.NATIVEAPP_LOCAL_API") == ""
            assert page.evaluate("Boolean(window.__SEGVISION_CIM_HOST__)") is True
            page.get_by_test_id("open-dataset").click()
            expect(page.get_by_text("part.png")).to_be_visible(timeout=10_000)
            page.get_by_text("part.png").click()
            page.get_by_test_id("choose-output").click()
            expect(page.get_by_test_id("output-grant")).to_be_visible()
            expect(page.get_by_test_id("work-progress")).to_contain_text("已接受 1", timeout=10_000)

            reopened_sidecars = list(output.glob("*.json"))
            assert len(reopened_sidecars) == 1, reopened_sidecars
            assert reopened_sidecars[0].read_bytes() == sidecar_bytes
            assert mask_path.read_bytes() == mask_bytes
            assert hashlib.sha256(mask_path.read_bytes()).hexdigest() == record["mask"]["sha256"]
            for relative_path, expected_hash in source_hashes.items():
                source_path = dataset_root / relative_path
                assert source_path.is_file()
                assert hashlib.sha256(source_path.read_bytes()).hexdigest() == expected_hash
            unexpected = [url for url in requests if not url.startswith(host_url + "/v1/")]
            assert not unexpected, unexpected
            assert not page_errors
            browser.close()
    finally:
        _stop(host)


@pytest.mark.skipif(os.environ.get("SEGVISION_SKIP_PLAYWRIGHT") == "1", reason="playwright disabled")
def test_nativeapp_engine_restart_clears_transient_health_error(tmp_path: Path):
    """A recovered sidecar clears the stale error in the NativeApp React header."""
    pytest.importorskip("playwright.sync_api")
    nativeapp_root = Path(os.environ["NATIVEAPP_V2_ROOT"]).expanduser().resolve()
    wrapper = nativeapp_root / "integrations" / "segvision" / "http_server.py"
    if not wrapper.is_file():
        pytest.fail(f"NativeApp SegVision integration host is missing: {wrapper}")
    if not (UI / "dist" / "index.html").is_file():
        pytest.fail(f"Build SegVision React before this E2E: {UI / 'dist'}")

    host_port = _free_port()
    host_url = f"http://127.0.0.1:{host_port}"
    output = tmp_path / "output"
    output.mkdir()
    log_path = tmp_path / "engine-restart-host.log"
    env = os.environ.copy()
    env.update(
        {
            "CUDA_VISIBLE_DEVICES": "-1",
            "SEGVISION_SOURCE": str(ROOT),
            "SEGVISION_UI_DIST": str(UI / "dist"),
            "SEGVISION_DATASET": str(ROOT / "testdata" / "desktop-smoke"),
            "SEGVISION_OUTPUT": str(output),
            "SEGVISION_PREFER_REAL": "0",
            "SEGVISION_ACTOR": "scripted_test",
        }
    )
    env.pop("NATIVEAPP_APP_ID", None)

    with log_path.open("w", encoding="utf-8") as log_file:
        host = subprocess.Popen(
            [
                sys.executable,
                str(wrapper),
                "--host",
                "127.0.0.1",
                "--port",
                str(host_port),
                "--root",
                str(ROOT),
            ],
            cwd=str(nativeapp_root),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    try:
        try:
            _wait_http(host_url + "/health", timeout=45)
        except RuntimeError as exc:
            detail = log_path.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(f"NativeApp SegVision web host failed to start:\n{detail}") from exc

        from playwright.sync_api import expect, sync_playwright

        with sync_playwright() as playwright:
            browser = _launch_chromium(playwright)
            page = browser.new_page()
            page_errors: list[str] = []
            health_requests = {"count": 0}
            page.on("pageerror", lambda error: page_errors.append(str(error)))

            def fail_first_browser_health(route):
                request = route.request
                if (
                    request.method == "GET"
                    and request.url.endswith("/v1/health")
                    and health_requests["count"] == 0
                ):
                    health_requests["count"] += 1
                    route.fulfill(
                        status=503,
                        content_type="application/json",
                        body=json.dumps({"detail": "synthetic transient health failure"}),
                    )
                    return
                if request.method == "GET" and request.url.endswith("/v1/health"):
                    health_requests["count"] += 1
                route.continue_()

            page.route("**/v1/health", fail_first_browser_health)
            page.goto(host_url)
            expect(page.get_by_test_id("engine-state")).to_have_attribute(
                "data-state", "engine_unavailable", timeout=15_000
            )
            expect(page.get_by_test_id("operation-error")).to_contain_text(
                "無法連上標註引擎。", timeout=15_000
            )

            page.get_by_test_id("restart-engine").click()
            expect(page.get_by_test_id("engine-state")).to_have_attribute(
                "data-state", "ready", timeout=15_000
            )
            expect(page.get_by_test_id("backend-name")).to_have_attribute("data-backend", "fake")
            expect(page.get_by_test_id("engine-banner")).to_have_count(0)
            expect(page.get_by_test_id("operation-error")).to_have_count(0)
            assert health_requests["count"] == 2, health_requests
            assert not page_errors, page_errors
            browser.close()
    finally:
        _stop(host)


def _review_journey(page, root, output, rgb, headers, port):
    """Use real files, a real session and a synthetic 33rd image for the review queue."""
    import httpx
    from playwright.sync_api import expect

    from segvision.adapters import AcceptedStore, ReviewStore
    from segvision.core.api import SegVisionEngine
    from segvision.providers.fake import FakeBackend, FakeDecode

    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    mask = np.zeros(rgb.shape[:2], dtype=bool)
    mask[32:70, 40:90] = True
    mask[18, 20] = mask[19, 21] = True
    engine = SegVisionEngine(FakeBackend(initial=FakeDecode((mask,))))

    def selected(image_id):
        core = engine.start(rgb, image_id, "part", (0, 0, 160, 120))
        core.select(core.propose().candidates[0].candidate_id)
        return core

    ReviewStore(output).save_review(selected("ski-3").needs_review("邊界不清", include_draft=True))
    AcceptedStore(output).save(selected("sample-0").accept(acceptance_actor="scripted_test"))
    before = {p: sha(p) for p in [*output.rglob("*"), *root.glob("*.png")] if p.is_file()}

    def pair_file(name, start):
        pixels = np.zeros_like(mask, dtype=np.uint8)
        pixels[10, start:start+3] = 255
        path = root / name
        Image.fromarray(pixels).save(path)
        return {"file": name, "sha256": sha(path), "version": name}

    pair = {"image_id": "ski-3", "class_id": "part", "width": 160, "height": 120,
            "source_sha256": hashlib.sha256(rgb.tobytes()).hexdigest(),
            "prediction": pair_file("pred.png", 40), "reference": pair_file("ref.png", 41)}
    (root / "mask-pairs.json").write_text(json.dumps({"schema_version": 1, "items": [pair]}))
    page.get_by_test_id("choose-output").click()
    expect(page.get_by_test_id("work-progress")).to_contain_text("待複核 2")
    page.get_by_test_id("item-search").fill("ski")
    page.get_by_test_id("status-filter").select_option("needs-review")
    with page.expect_response(lambda r: r.url.endswith("/v1/sessions")) as opened:
        page.get_by_test_id("next-review").click()
    saved = opened.value.json()
    assert saved["image_id"] == "ski-3" and saved["workflow_state"] == "IMAGE_OPEN"
    assert saved["review_reason"] == "邊界不清"
    assert not saved["selected_candidate_id"]
    page.get_by_test_id("panel-check").click()
    issues = page.get_by_test_id("qa-issues")
    fragments = issues.get_by_role("button").filter(has_text="孤立")
    expect(fragments).to_have_count(2)
    fragments.first.click()
    page.get_by_role("button", name="保留原樣", exact=True).click()
    expect(fragments.first).to_contain_text("已保留")
    expect(fragments.last).to_have_attribute("aria-pressed", "true")
    # Simulate a transient unavailable host without changing the valid pair.
    def unavailable(route):
        route.fulfill(status=200, content_type="application/json", body='{"image_id":"wrong-source"}')

    page.route("**/compare-masks", unavailable, times=1)
    page.get_by_test_id("compare-masks").click()
    expect(page.get_by_text("配對影像或類別不一致。")).to_be_visible()
    expect(page.get_by_test_id("comparison-result")).to_have_count(0)
    page.get_by_test_id("compare-masks").click()
    metrics = page.get_by_test_id("comparison-result")
    expect(metrics).to_contain_text("IoU 0.5000")
    expect(metrics).to_contain_text("Dice 0.6667")
    expect(metrics).to_contain_text("多選 FP 1")
    expect(metrics).to_contain_text("漏選 FN 1")
    metrics.get_by_text("多選 FP 1").click()
    dialog = page.get_by_test_id("cutout-preview-dialog")
    expect(dialog.get_by_test_id("cutout-preview-canvas")).to_be_visible()
    expect(dialog.get_by_test_id("cutout-brush")).to_have_count(0)
    dialog.get_by_test_id("close-cutout-preview").click()
    page.get_by_test_id("revision-draft").click()
    page.get_by_role("button", name="取消", exact=True).click()
    page.get_by_test_id("revision-draft").click()
    with page.expect_response(lambda r: r.url.endswith("/revision-draft")) as created:
        page.get_by_role("button", name="確認建立", exact=True).click()
    assert created.value.ok, created.value.json()
    draft = created.value.json()
    assert draft["controls"]["local_edit"] and not draft["controls"]["refine"]

    def pixels(token):
        response = httpx.get(f"http://127.0.0.1:{port}/v1/assets/{token}", headers=headers)
        response.raise_for_status()
        return np.asarray(Image.open(io.BytesIO(response.content))) > 0

    np.testing.assert_array_equal(pixels(draft["assets"]["mask"]), mask)
    page.get_by_test_id("labelme-preview").click()
    expect(page.get_by_test_id("cleanup-images").locator("img")).to_have_count(3)
    expect(fragments).to_have_count(2)
    fragments.last.click()
    page.get_by_test_id("open-actions").click()
    actions = page.get_by_test_id("actions-dialog")
    actions.get_by_role("textbox").fill("碎片")
    actions.get_by_text("預覽移除碎片", exact=True).click()
    with page.expect_response(lambda r: r.url.endswith("/repair-preview")) as pending:
        actions.get_by_text("確認預覽移除碎片", exact=True).click()
    assert pending.value.ok, pending.value.json()
    diff = pixels(pending.value.json()["difference_preview"])
    assert int(diff.sum()) == 1 and diff[19, 21]
    page.get_by_text("取消修補", exact=True).click()
    expect(page.get_by_test_id("repair-result")).to_have_count(0)
    with page.expect_response(lambda r: r.url.endswith("/repair-preview")) as repeated:
        page.get_by_test_id("preview-repair").click()
    np.testing.assert_array_equal(pixels(repeated.value.json()["difference_preview"]), diff)
    with page.expect_response(lambda r: r.url.endswith("/repair-apply")) as applied:
        page.get_by_test_id("apply-repair").click()
    assert applied.value.ok, applied.value.json()
    np.testing.assert_array_equal(pixels(applied.value.json()["assets"]["mask"]), mask ^ diff)
    expect(fragments).to_have_count(1)
    for width, height in ((1280, 720), (1920, 1080)):
        page.set_viewport_size({"width": width, "height": height})
        for section in ("edit", "candidates", "check"):
            page.get_by_test_id("panel-" + section).click()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(page.get_by_test_id("save-bar-accept")).to_be_in_viewport()
    assert before == {p: sha(p) for p in before}
