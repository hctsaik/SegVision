"""Exercise the production client, grant resolver and local workbook routes together."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from nativeapp_grant_fixture import folder_grant_manager
from PIL import Image
from test_desktop_annotation_loop import ROOT, UI, _free_port, _launch_chromium, _stop, _wait_http

from segvision.adapters import ReviewStore
from tests.e2e.helpers import make_session


@pytest.mark.skipif(
    not os.environ.get("NATIVEAPP_V2_ROOT"), reason="requires a managed NativeApp host"
)
def test_managed_pair_comparison_and_review_draft_recheck_grants(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    native = Path(os.environ["NATIVEAPP_V2_ROOT"]).resolve()
    wrapper = native / "integrations" / "segvision" / "http_server.py"
    root, output = tmp_path / "影像", tmp_path / "已標註"
    root.mkdir()
    core, _ = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    review = core.needs_review("邊界不清", include_draft=True)
    ReviewStore(output).save_review(review, actor="scripted_test")
    before = {p: p.read_bytes() for p in output.rglob("*") if p.is_file()}
    Image.fromarray(core._image).save(root / "e2e-image.png")
    (root / "manifest.json").write_text(
        json.dumps({"class_id": "part", "items": ["e2e-image.png"]})
    )
    Image.new("L", (50, 40), 255).save(root / "pred.png")
    pair = {
        "image_id": "e2e-image",
        "class_id": "part",
        "width": 50,
        "height": 40,
        "source_sha256": hashlib.sha256(core._image.tobytes()).hexdigest(),
        "prediction": {
            "file": "pred.png",
            "version": "v1",
            "sha256": hashlib.sha256((root / "pred.png").read_bytes()).hexdigest(),
        },
    }
    (root / "mask-pairs.json").write_text(json.dumps({"schema_version": 1, "items": [pair]}))
    port = _free_port()
    origin = f"http://127.0.0.1:{port}"
    with folder_grant_manager(root, output) as (manager, calls):
        env = {
            **os.environ,
            "NATIVEAPP_API": manager,
            "NATIVEAPP_APP_ID": "segvision",
            "NATIVEAPP_INSTANCE_ID": "parity-instance",
            "NATIVEAPP_INSTANCE_TOKEN": "fixture",
            "SEGVISION_SOURCE": str(ROOT),
            "SEGVISION_UI_DIST": str(UI / "dist"),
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
                page = browser.new_page()
                page.goto(origin)
                result = page.evaluate("""async () => {
                    const host = window.__SEGVISION_CIM_HOST__;
                    const folder = await host.pickerOpenFolder("dataset");
                    const ds = await host.datasetsOpen(folder.grant_id);
                    await host.pickerOpenFolder("output");
                    const items = await host.datasetsListItems(ds.dataset_id);
                    const saved = await host.sessionsCreate(ds.dataset_id, items.items[0].item_id);
                    const id = saved.protocol_session_id;
                    const comparison = await host.sessionsCompareMasks(id, saved.revision);
                    const draft = await host.sessionsRevisionDraft(id, saved.revision);
                    return {saved, comparison, draft};
                }""")
                browser.close()
            assert result["saved"]["review_reason"] == "邊界不清"
            assert result["comparison"]["metrics"] is None
            assert result["draft"]["draft"]["source"]["kind"] == "needs_review"
            assert result["draft"]["controls"]["local_repair"]
            assert str(root) not in json.dumps(result, ensure_ascii=False)
            assert str(output) not in json.dumps(result, ensure_ascii=False)
            resolved = [data["grant_id"] for url, data in calls if url == "/host/grants/resolve"]
            assert resolved.count("hostgrant_workspace_1") >= 3
            assert resolved.count("hostgrant_workspace_2") >= 2
            assert before == {p: p.read_bytes() for p in output.rglob("*") if p.is_file()}
        finally:
            _stop(host)
