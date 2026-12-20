from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from segvision.transport.desktop_api.app import create_app, decode_host_path

SECRET = "test-secret-not-for-production"
HEADERS = {
    "X-SegVision-Launch-Secret": SECRET,
    "X-SegVision-Protocol-Version": "1.1",
    "X-SegVision-Host-Proxy": "1",
}


@pytest.fixture
def dataset(tmp_path: Path) -> Path:
    rgb = np.zeros((40, 50, 3), dtype=np.uint8)
    rgb[14:28, 18:32] = 200
    Image.fromarray(rgb).save(tmp_path / "part.png")
    gold = np.zeros((40, 50), dtype=np.uint8)
    gold[14:28, 18:32] = 255
    Image.fromarray(gold, mode="L").save(tmp_path / "part_gold.png")
    (tmp_path / "manifest.json").write_text(
        json.dumps({"class_id": "part", "items": ["part.png"]}), encoding="utf-8"
    )
    return tmp_path


@pytest.fixture
def client(dataset: Path) -> TestClient:
    app = create_app(secret=SECRET, actor="scripted_test")
    return TestClient(app)


def _rid() -> str:
    return uuid.uuid4().hex


def _open(client: TestClient, dataset: Path) -> dict:
    headers = {**HEADERS, "X-SegVision-Resolved-Path": str(dataset)}
    r = client.post(
        "/v1/datasets/open",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "grant_id": "g-dataset",
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_health_exact_version(client: TestClient):
    r = client.get("/v1/health", headers=HEADERS)
    assert r.status_code == 200
    body = r.json()
    assert body["protocol_version"] == "1.1"
    assert body["cpu_only"] is True
    assert body["ready"] is True


@pytest.mark.parametrize("version", ["1", "1.0.0", "1.0", "v1.0", "", None])
def test_health_rejects_incompatible_version(client: TestClient, version):
    headers = {**HEADERS}
    if version is None:
        headers.pop("X-SegVision-Protocol-Version")
    else:
        headers["X-SegVision-Protocol-Version"] = version
    r = client.get("/v1/health", headers=headers)
    assert r.status_code == 400
    assert r.json()["code"] == "protocol_version_mismatch"


def test_missing_secret_unauthorized(client: TestClient):
    r = client.get("/v1/health", headers={"X-SegVision-Protocol-Version": "1.0"})
    assert r.status_code == 401
    assert r.json()["code"] == "unauthorized"


def test_unknown_operation(client: TestClient):
    r = client.post("/v1/explode", headers=HEADERS, json={"protocol_version": "1.1"})
    assert r.json()["code"] == "unsupported_operation"


def test_annotation_handoff_edits_and_returns_only_the_bound_image(client: TestClient, dataset: Path):
    task = _rid()
    image = (dataset / "part.png").read_bytes()
    annotation = {
        "imagePath": "檢查.png", "imageWidth": 50, "imageHeight": 40, "shapes": [
            {"label": "scratch", "shape_type": "rectangle", "points": [[18, 14], [32, 28]]},
        ],
    }
    metadata = json.dumps({"task_id": task, "name": "檢查.png", "annotation": annotation}).encode()
    upload = len(metadata).to_bytes(4, "big") + metadata + image
    upload_headers = {**HEADERS, "content-type": "application/octet-stream"}
    endpoint = "/v1/assets/annotation-handoff"
    assert client.post(endpoint, content=upload).status_code == 401
    opened = client.post(endpoint, headers=upload_headers, content=upload)
    assert opened.is_success, opened.text
    snapshot = opened.json()["snapshot"]
    assert opened.json()["item"]["display_name"] == "檢查.png"
    assert snapshot["workflow_state"] == "LOCAL_EDITING"
    assert snapshot["class_id"] == "scratch"
    assert client.post(endpoint, headers=upload_headers, content=upload).status_code == 400

    def result(current: dict, task_id: str = task):
        return client.post(
            f"/v1/annotation-handoffs/{task_id}/result", headers=HEADERS,
            json={"request_id": _rid(), "session_id": snapshot["protocol_session_id"],
                  "base_revision": current["revision"], "candidate_id": current["selected_candidate_id"]},
        )

    first = result(snapshot)
    assert first.is_success, first.text
    session_path = f"/v1/sessions/{snapshot['protocol_session_id']}"
    edit = client.post(f"{session_path}/edits", headers=HEADERS, json={
        "request_id": _rid(), "base_revision": snapshot["revision"], "operation": "brush",
        "points": [[30, 20], [36, 20]], "radius": 1,
    })
    assert edit.is_success, edit.text
    updated = edit.json()
    assert updated["selected_candidate_id"] != snapshot["selected_candidate_id"]
    assert result(snapshot).status_code == 409
    assert result(updated, _rid()).status_code == 404
    returned = result(updated)
    assert returned.is_success, returned.text
    labelme = returned.json()["annotation"]
    assert returned.json()["label"] == "scratch"
    assert labelme["imagePath"] == "檢查.png"
    assert labelme["imageWidth"] == 50
    assert labelme["imageHeight"] == 40
    assert labelme["shapes"] != first.json()["annotation"]["shapes"]
    assert all(shape["shape_type"] == "polygon" for shape in labelme["shapes"])
    closed = client.post(f"{session_path}/close", headers=HEADERS,
                         json={"request_id": _rid(), "base_revision": updated["revision"]})
    assert closed.is_success, closed.text
    assert result(updated).status_code == 404
    assert client.post(endpoint, headers=upload_headers, content=upload).is_success
    assert not (dataset / "part.json").exists()


def test_cancel_running_or_old_job_never_marks_current_work_cancelled(client: TestClient):
    from threading import Event
    from types import SimpleNamespace

    from segvision.runtime.jobs import Job

    application = client.app.state.application
    started, release = Event(), Event()
    running = Job('synthetic-session', 0, 'proposal')
    previous = Job('synthetic-session', 0, 'proposal')
    session = SimpleNamespace(job_id='current-job', job_status='running')
    application._sessions['synthetic-session'] = session
    application._tokens.update({'current-job': running, 'old-job': previous})
    def work(_token):
        started.set()
        assert release.wait(5)
        return 'done'
    future = application.jobs.submit(running, work)
    try:
        assert started.wait(5)
        for job_id in ('old-job', 'current-job'):
            response = client.post(f'/v1/jobs/{job_id}/cancel', headers=HEADERS,
                json={'protocol_version': '1.1', 'request_id': _rid(),
                      'session_id': 'synthetic-session', 'job_id': job_id})
            assert response.status_code != 200
            assert response.json()['code'] == 'validation_failed'
            assert session.job_status == 'running'
            assert not running.token.cancelled
        release.set()
        assert future.result(timeout=5).value == 'done'
    finally:
        release.set()
        application.jobs.shutdown()
        application._sessions.pop('synthetic-session', None)


def test_cancel_queued_job_reports_cancelled_without_running_it(client: TestClient):
    from threading import Event
    from types import SimpleNamespace

    from segvision.runtime.jobs import Job

    application = client.app.state.application
    started, release = Event(), Event()
    blocker = Job('other-session', 0, 'proposal')
    queued = Job('synthetic-session', 0, 'proposal')
    session = SimpleNamespace(job_id='queued-job', job_status='running')
    application._sessions['synthetic-session'] = session
    application._tokens['queued-job'] = queued
    def work(_token):
        started.set()
        assert release.wait(5)
    active = application.jobs.submit(blocker, work)
    invoked = []
    try:
        assert started.wait(5)
        waiting = application.jobs.submit(queued, lambda _: invoked.append(True))
        response = client.post('/v1/jobs/queued-job/cancel', headers=HEADERS,
            json={'protocol_version': '1.1', 'request_id': _rid(),
                  'session_id': 'synthetic-session', 'job_id': 'queued-job'})
        assert response.status_code == 200
        assert response.json()['status'] == 'cancelled' and session.job_status == 'cancelled'
        release.set()
        active.result(timeout=5)
        assert waiting.result(timeout=5).error is not None
        assert not invoked
    finally:
        release.set()
        application.jobs.shutdown()
        application._sessions.pop('synthetic-session', None)


def test_close_during_running_proposal_keeps_session_and_result(client: TestClient, dataset: Path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from segvision.gui.controller import AnnotationController

    opened = _open(client, dataset)
    item = client.get(f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS).json()['items'][0]
    created = client.post('/v1/sessions', headers=HEADERS, json={
        'protocol_version': '1.1', 'request_id': _rid(), 'base_revision': 0,
        'dataset_id': opened['dataset_id'], 'item_id': item['item_id'],
    }).json()
    sid = created['protocol_session_id']
    started, release = Event(), Event()
    original = AnnotationController.lock_roi
    def delayed(controller):
        started.set()
        assert release.wait(10)
        return original(controller)
    monkeypatch.setattr(AnnotationController, 'lock_roi', delayed)
    headers = {**HEADERS, 'X-SegVision-Resolved-Path': str(dataset)}
    request = {'protocol_version': '1.1', 'request_id': _rid(), 'session_id': sid,
               'base_revision': 0, 'class_id': 'part', 'roi_xyxy': [10, 8, 38, 36]}
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(client.post, f'/v1/sessions/{sid}/lock-roi', headers=headers, json=request)
        try:
            assert started.wait(10)
            current_revision = client.app.state.application._sessions[sid].core.revision
            close = client.post(f'/v1/sessions/{sid}/close', headers=HEADERS,
                json={'protocol_version': '1.1', 'request_id': _rid(), 'session_id': sid, 'base_revision': current_revision})
            assert close.status_code != 200
            assert close.json()['code'] == 'validation_failed'
            assert sid in client.app.state.application._sessions
            undo = client.post(f'/v1/sessions/{sid}/undo', headers=HEADERS,
                json={'protocol_version': '1.1', 'request_id': _rid(), 'session_id': sid, 'base_revision': current_revision})
            assert undo.status_code != 200
            assert undo.json()['code'] == 'validation_failed'
        finally:
            release.set()
        result = future.result(timeout=10)
        assert result.status_code == 200, result.text
        assert result.json()['job']['status'] == 'completed'
        assert result.json()['candidates']


def test_close_cannot_enter_between_revision_check_and_job_start(client: TestClient, dataset: Path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    opened = _open(client, dataset)
    item = client.get(f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS).json()['items'][0]
    created = client.post('/v1/sessions', headers=HEADERS, json={
        'protocol_version': '1.1', 'request_id': _rid(), 'base_revision': 0,
        'dataset_id': opened['dataset_id'], 'item_id': item['item_id'],
    }).json()
    sid = created['protocol_session_id']
    second = client.post('/v1/sessions', headers=HEADERS, json={
        'protocol_version': '1.1', 'request_id': _rid(), 'base_revision': 0,
        'dataset_id': opened['dataset_id'], 'item_id': item['item_id'],
    }).json()['protocol_session_id']
    application = client.app.state.application
    started, release = Event(), Event()
    original = application._require_revision
    def delayed(*args, **kwargs):
        original(*args, **kwargs)
        if not started.is_set():
            started.set()
            assert release.wait(10)
    monkeypatch.setattr(application, '_require_revision', delayed)
    headers = {**HEADERS, 'X-SegVision-Resolved-Path': str(dataset)}
    request = {'protocol_version': '1.1', 'request_id': _rid(), 'session_id': sid,
               'base_revision': 0, 'class_id': 'part', 'roi_xyxy': [10, 8, 38, 36]}
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(client.post, f'/v1/sessions/{sid}/lock-roi', headers=headers, json=request)
        try:
            assert started.wait(10)
            close = client.post(f'/v1/sessions/{sid}/close', headers=HEADERS,
                json={'protocol_version': '1.1', 'request_id': _rid(), 'session_id': sid, 'base_revision': 0})
            assert close.status_code != 200
            assert close.json()['code'] == 'validation_failed'
            assert sid in application._sessions
            restore = client.post('/v1/drafts/load', headers=HEADERS, json={
                'protocol_version': '1.1', 'request_id': _rid(), 'base_revision': 0,
                'dataset_id': opened['dataset_id'], 'item_id': item['item_id'], 'session_id': sid,
            })
            assert restore.status_code != 200 and restore.json()['code'] == 'validation_failed'
            unrelated = client.post(f'/v1/sessions/{second}/close', headers=HEADERS,
                json={'protocol_version': '1.1', 'request_id': _rid(), 'session_id': second, 'base_revision': 0})
            assert unrelated.status_code == 200, unrelated.text
        finally:
            release.set()
        result = future.result(timeout=10)
        assert result.status_code == 200, result.text
        assert result.json()['candidates']


def test_control_plane_rejects_base64_image(client: TestClient):
    r = client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={"protocol_version": "1.1", "request_id": _rid(), "image": "aaaa"},
    )
    assert r.json()["code"] == "validation_failed"


def test_open_list_and_binary_assets(client: TestClient, dataset: Path):
    opened = _open(client, dataset)
    items = client.get(
        f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS
    ).json()
    assert len(items["items"]) == 1
    token = items["items"][0]["thumbnail_token"]
    gold = items["items"][0]["gold_mask_token"]
    img = client.get(f"/v1/assets/{token}", headers=HEADERS)
    assert img.status_code == 200
    assert img.headers["content-type"] == "image/png"
    assert img.content[:8] == b"\x89PNG\r\n\x1a\n"
    mask = client.get(f"/v1/assets/{gold}", headers=HEADERS)
    pixels = np.array(Image.open(io.BytesIO(mask.content)))
    assert set(np.unique(pixels).tolist()) <= {0, 255}


def test_snapshot_publishes_work_crop_uncertainty_and_restores_layers_on_undo(
    client: TestClient, dataset: Path,
):
    dataset_id = _open(client, dataset)["dataset_id"]
    item_id = client.get(f"/v1/datasets/{dataset_id}/items", headers=HEADERS).json()["items"][0]["item_id"]
    created = client.post(
        "/v1/sessions", headers=HEADERS,
        json={
            "protocol_version": "1.1", "request_id": _rid(), "base_revision": 0,
            "dataset_id": dataset_id, "item_id": item_id,
        },
    )
    assert created.status_code == 200, created.text
    initial = created.json()
    assert initial["assets"]["disagreement_mask"] is None
    assert initial["assets"]["crop_edge_risk_mask"] is None
    session_id = initial["protocol_session_id"]

    def mutate(route: str, revision: int, **params):
        response = client.post(
            f"/v1/sessions/{session_id}/{route}", headers=HEADERS,
            json={
                "protocol_version": "1.1", "request_id": _rid(),
                "base_revision": revision, **params,
            },
        )
        assert response.status_code == 200, response.text
        return response.json()

    def pixels(token: str) -> np.ndarray:
        response = client.get(f"/v1/assets/{token}", headers=HEADERS)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "image/png"
        return np.asarray(Image.open(io.BytesIO(response.content)))

    proposed = mutate("lock-roi", 0, class_id="part", roi_xyxy=[10, 8, 38, 36])
    assert proposed["crop_rect_full"] == [7, 5, 41, 39]
    assert len(proposed["candidates"]) == 3
    revision = proposed["revision"]
    widest = pixels(proposed["assets"]["mask"])
    assert widest[3, 3] == 255  # The user ROI starts at (3, 3) within the padded crop.
    assert proposed["assets"]["crop_edge_risk_mask"] is None
    assert "TOUCHES_WORK_CROP_EDGE" not in {w["code"] for w in proposed["warnings"]}
    disagreement = np.zeros((34, 34), dtype=np.uint8)
    disagreement[2:-2, 2:-2] = 255
    disagreement[4:-4, 4:-4] = 0
    np.testing.assert_array_equal(pixels(proposed["assets"]["disagreement_mask"]), disagreement)

    edited = mutate("edits", revision, operation="brush", points=[[0, 11]], radius=0)
    assert len(edited["candidates"]) == 1
    assert edited["assets"]["disagreement_mask"] is None
    assert "TOUCHES_WORK_CROP_EDGE" in {w["code"] for w in edited["warnings"]}
    crop_edge = np.zeros_like(disagreement)
    crop_edge[11, 0] = 255
    np.testing.assert_array_equal(pixels(edited["assets"]["crop_edge_risk_mask"]), crop_edge)

    restored = mutate("undo", revision)
    assert restored["assets"]["crop_edge_risk_mask"] is None
    np.testing.assert_array_equal(pixels(restored["assets"]["disagreement_mask"]), disagreement)
    redone = mutate("redo", revision)
    assert redone["assets"]["disagreement_mask"] is None
    np.testing.assert_array_equal(pixels(redone["assets"]["crop_edge_risk_mask"]), crop_edge)

    expanded = mutate("expand-roi", revision)
    assert expanded["revision"] == revision + 1
    assert expanded["assets"]["crop_edge_risk_mask"] is None
    x0, y0, x1, y1 = expanded["crop_rect_full"]
    assert pixels(expanded["assets"]["disagreement_mask"]).shape == (y1 - y0, x1 - x0)


def test_extend_edit_bottom_persists_geometry_and_undo_without_inference(client: TestClient, dataset: Path):
    def open_image():
        dataset_id = _open(client, dataset)["dataset_id"]
        item_id = client.get(f"/v1/datasets/{dataset_id}/items", headers=HEADERS).json()["items"][0]["item_id"]
        response = client.post("/v1/sessions", headers=HEADERS, json={
            "request_id": _rid(), "base_revision": 0, "dataset_id": dataset_id, "item_id": item_id,
        })
        assert response.status_code == 200, response.text
        return dataset_id, item_id, response.json()

    def mutate(route: str, revision: int, **params):
        response = client.post(f"/v1/sessions/{session_id}/{route}", headers=HEADERS, json={
            "request_id": _rid(), "base_revision": revision, **params,
        })
        assert response.status_code == 200, response.text
        return response.json()

    def mask(snapshot: dict) -> np.ndarray:
        response = client.get(f"/v1/assets/{snapshot['assets']['mask']}", headers=HEADERS)
        assert response.status_code == 200, response.text
        return np.asarray(Image.open(io.BytesIO(response.content)))

    output = dataset / "annotations"
    output.mkdir()
    _, _, created = open_image()
    session_id = created["protocol_session_id"]
    proposed = mutate("lock-roi", 0, class_id="part", roi_xyxy=[10, 8, 38, 29])
    prior = mutate("edits", proposed["revision"], operation="brush", points=[[0, 8]], radius=0)
    old_crop = prior["crop_rect_full"]
    old_mask = mask(prior)
    old_revision = prior["revision"]
    backend = client.app.state.application.backend
    ledger = list(backend.ledger)
    assert prior["controls"]["extend_edit_bottom"]

    forged = client.post(f"/v1/sessions/{session_id}/extend-edit-bottom", headers=HEADERS, json={
        "request_id": _rid(), "base_revision": old_revision, "bottom_y_exclusive": old_crop[3] + 0.5,
    })
    assert forged.status_code == 400 and forged.json()["code"] == "validation_failed"
    extended = mutate("extend-edit-bottom", old_revision, bottom_y_exclusive=old_crop[3] + 4)
    assert extended["revision"] == old_revision + 1
    assert extended["crop_rect_full"] == [*old_crop[:3], old_crop[3] + 4]
    assert extended["user_roi_full"] == prior["user_roi_full"]
    assert extended["workflow_state"] == "LOCAL_EDITING" and not extended["controls"]["refine"]
    assert len(extended["candidates"]) == 1
    assert extended["draft"]["state"] == "saved"
    expected = np.pad(old_mask, ((0, 4), (0, 0)))
    np.testing.assert_array_equal(mask(extended), expected)
    assert backend.ledger == ledger

    # A new service must display the same pixels and restore both historical
    # crop sizes when Undo/Redo is used after the worker has restarted.
    client = TestClient(create_app(secret=SECRET, actor="scripted_test"))
    dataset_id, item_id, reopened = open_image()
    session_id = reopened["protocol_session_id"]
    resumed = client.post("/v1/drafts/load", headers=HEADERS, json={
        "request_id": _rid(), "base_revision": 0, "dataset_id": dataset_id,
        "item_id": item_id, "session_id": session_id,
    })
    assert resumed.status_code == 200, resumed.text
    np.testing.assert_array_equal(mask(resumed.json()["snapshot"]), expected)
    backend = client.app.state.application.backend
    ledger = list(backend.ledger)
    undone = mutate("undo", extended["revision"])
    assert undone["crop_rect_full"] == old_crop and undone["revision"] == old_revision
    np.testing.assert_array_equal(mask(undone), old_mask)
    redone = mutate("redo", old_revision)
    assert redone["crop_rect_full"] == extended["crop_rect_full"]
    np.testing.assert_array_equal(mask(redone), expected)
    brushed = mutate("edits", redone["revision"], operation="brush", points=[[6, old_mask.shape[0]]], radius=0)
    expected[old_mask.shape[0], 6] = 255
    np.testing.assert_array_equal(mask(brushed), expected)
    assert backend.ledger == ledger

    result = mutate("accept", brushed["revision"], output_root=str(output),
                    acknowledge_warnings=[warning["code"] for warning in brushed["warnings"]])
    assert result["workflow_state"] == "ACCEPTED"
    saved = json.loads(next(output.glob("*.json")).read_text())
    assert any(operation["kind"] == "extend_edit_bottom" for operation in saved["operations"])
    x0, y0, x1, y1 = brushed["crop_rect_full"]
    full = np.zeros((40, 50), dtype=np.uint8)
    full[y0:y1, x0:x1] = expected
    np.testing.assert_array_equal(np.asarray(Image.open(output / saved["mask"]["filename"])), full)


def test_extend_edit_edges_preserves_full_image_pixels_and_restores_history(client: TestClient, dataset: Path):
    def open_image(transport: TestClient) -> tuple[str, str, str]:
        dataset_id = _open(transport, dataset)["dataset_id"]
        item_id = transport.get(f"/v1/datasets/{dataset_id}/items", headers=HEADERS).json()["items"][0]["item_id"]
        response = transport.post("/v1/sessions", headers=HEADERS, json={
            "request_id": _rid(), "base_revision": 0, "dataset_id": dataset_id, "item_id": item_id,
        })
        assert response.status_code == 200, response.text
        return dataset_id, item_id, response.json()["protocol_session_id"]

    def mutate(route: str, revision: int, **params) -> dict:
        response = client.post(f"/v1/sessions/{session_id}/{route}", headers=HEADERS, json={
            "request_id": _rid(), "base_revision": revision, **params,
        })
        assert response.status_code == 200, response.text
        return response.json()

    def pixels(token: str) -> np.ndarray:
        response = client.get(f"/v1/assets/{token}", headers=HEADERS)
        assert response.status_code == 200, response.text
        return np.asarray(Image.open(io.BytesIO(response.content)))

    def full_mask(snapshot: dict) -> np.ndarray:
        x0, y0, x1, y1 = snapshot["crop_rect_full"]
        value = np.zeros((40, 50), dtype=np.uint8)
        value[y0:y1, x0:x1] = pixels(snapshot["assets"]["mask"])
        return value

    output = dataset / "annotations"
    output.mkdir()
    _, _, session_id = open_image(client)
    roi = [14, 11, 34, 29]
    proposed = mutate("lock-roi", 0, class_id="part", roi_xyxy=roi)
    y, x = np.argwhere(full_mask(proposed))[0]
    original = mutate("regions/lock", proposed["revision"], x=int(x), y=int(y), label=1)
    assert original["controls"]["extend_edit_edge"]
    expected = full_mask(original)
    locked = pixels(original["assets"]["locked_foreground"])
    backend = client.app.state.application.backend
    ledger = list(backend.ledger)

    # Neither malformed requests nor an attempted inward crop changes the draft.
    for params in ({"edge": "diagonal", "coordinate": 2}, {"edge": "left", "coordinate": True},
                   {"edge": "left", "coordinate": original["crop_rect_full"][0] + 1}):
        response = client.post(f"/v1/sessions/{session_id}/extend-edit-edge", headers=HEADERS, json={
            "request_id": _rid(), "base_revision": original["revision"], **params,
        })
        assert response.status_code == 400 and response.json()["code"] == "validation_failed"

    # Left and top shift the crop origin, so preserving only undisturbed rows
    # in the crop buffer would misalign the original pixels in the source image.
    current = original
    crops = [original["crop_rect_full"]]
    for index, edge, coordinate in ((0, "left", -9), (1, "top", -5), (2, "right", 69), (3, "bottom", 48)):
        new_crop = current["crop_rect_full"].copy()
        new_crop[index] = (0, 0, 50, 40)[index]
        current = mutate("extend-edit-edge", current["revision"], edge=edge, coordinate=coordinate)
        assert current["crop_rect_full"] == new_crop
        assert current["user_roi_full"] == roi
        assert current["workflow_state"] == "LOCAL_EDITING" and not current["controls"]["refine"]
        assert len(current["candidates"]) == 1
        np.testing.assert_array_equal(full_mask(current), expected)
        np.testing.assert_array_equal(pixels(current["assets"]["locked_foreground"]), locked)
        crops.append(new_crop)
    assert not current["controls"]["extend_edit_edge"] and not current["controls"]["extend_edit_bottom"]
    assert current["draft"]["state"] == "saved" and backend.ledger == ledger

    # Reloading reconstructs the original model crop and every manual geometry.
    client = TestClient(create_app(secret=SECRET, actor="scripted_test"))
    dataset_id, item_id, session_id = open_image(client)
    resumed = client.post("/v1/drafts/load", headers=HEADERS, json={
        "request_id": _rid(), "base_revision": 0, "dataset_id": dataset_id,
        "item_id": item_id, "session_id": session_id,
    })
    assert resumed.status_code == 200, resumed.text
    current = resumed.json()["snapshot"]
    np.testing.assert_array_equal(full_mask(current), expected)
    backend = client.app.state.application.backend
    ledger = list(backend.ledger)
    for expected_crop in reversed(crops[:-1]):
        current = mutate("undo", current["revision"])
        assert current["crop_rect_full"] == expected_crop
        np.testing.assert_array_equal(full_mask(current), expected)
    for expected_crop in crops[1:]:
        current = mutate("redo", current["revision"])
        assert current["crop_rect_full"] == expected_crop
        np.testing.assert_array_equal(full_mask(current), expected)

    brushed = mutate("edits", current["revision"], operation="brush", points=[[2, 3]], radius=0)
    expected[3, 2] = 255
    np.testing.assert_array_equal(full_mask(brushed), expected)
    assert backend.ledger == ledger
    saved = mutate("accept", brushed["revision"], output_root=str(output),
                   acknowledge_warnings=[warning["code"] for warning in brushed["warnings"]])
    assert saved["workflow_state"] == "ACCEPTED"
    sidecar = json.loads(next(output.glob("*.json")).read_text())
    assert [op["parameters"]["edge"] for op in sidecar["operations"] if op["kind"] == "extend_edit_edge"] == [
        "left", "top", "right", "bottom",
    ]
    np.testing.assert_array_equal(np.asarray(Image.open(output / sidecar["mask"]["filename"])), expected)


def test_work_status_reloads_accepted_output_root_after_service_restart(
    client: TestClient, dataset: Path, tmp_path: Path
):
    output = tmp_path / "accepted-output"
    output.mkdir()
    opened = _open(client, dataset)
    item_id = client.get(
        f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS
    ).json()["items"][0]["item_id"]
    created = client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "dataset_id": opened["dataset_id"],
            "item_id": item_id,
        },
    ).json()
    sid = created["protocol_session_id"]
    manual = client.post(
        f"/v1/sessions/{sid}/manual-empty",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "roi_xyxy": [10, 10, 30, 30],
        },
    ).json()
    edited = client.post(
        f"/v1/sessions/{sid}/edits",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": manual["revision"],
            "operation": "brush",
            "points": [[1, 1]],
            "radius": 1,
            "clip_rect": [1, 1, 2, 2],
        },
    )
    assert edited.status_code == 200, edited.text
    accepted = client.post(
        f"/v1/sessions/{sid}/accept",
        headers={**HEADERS, "X-SegVision-Output-Path": str(output)},
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": edited.json()["revision"],
            "acknowledge_warnings": [w["code"] for w in edited.json()["warnings"]],
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["workflow_state"] == "ACCEPTED"

    with TestClient(create_app(secret=SECRET, actor="scripted_test")) as restarted:
        reopened = _open(restarted, dataset)
        before = restarted.get(
            f"/v1/datasets/{reopened['dataset_id']}/items", headers=HEADERS
        ).json()
        assert before["items"][0]["status"] == "unstarted"

        status = restarted.get(
            f"/v1/datasets/{reopened['dataset_id']}/work-status",
            headers={**HEADERS, "X-SegVision-Output-Path": str(output)},
        )
        assert status.status_code == 200, status.text
        assert status.json()["items"][0]["status"] == "accepted"
        after = restarted.get(
            f"/v1/datasets/{reopened['dataset_id']}/items", headers=HEADERS
        ).json()
        assert after["items"][0]["status"] == "accepted"


@pytest.mark.parametrize("location", ["accepted", "review"])
@pytest.mark.parametrize("content", [b"null", b"[]", b"{}", b"{broken", b'{"status":"accepted","training_eligible":true,"mask":null}'])
def test_corrupt_accepted_sidecar_is_reported_and_cannot_be_opened(
    client: TestClient, dataset: Path, tmp_path: Path, content: bytes, location: str
):
    Image.fromarray(np.zeros((40, 50, 3), dtype=np.uint8)).save(dataset / "other.png")
    (dataset / "manifest.json").write_text(
        json.dumps({"class_id": "part", "items": ["part.png", "other.png"]}), encoding="utf-8"
    )
    output = tmp_path / "separate-output"
    output.mkdir()
    corrupt = output / ("review/part.json" if location == "review" else "part.json")
    corrupt.parent.mkdir(parents=True, exist_ok=True)
    corrupt.write_bytes(content)
    opened = _open(client, dataset)
    dataset_id = opened["dataset_id"]
    status = client.get(
        f"/v1/datasets/{dataset_id}/work-status",
        headers={**HEADERS, "X-SegVision-Output-Path": str(output)},
    )
    assert status.status_code == 200, status.text
    items = {item["image_id"]: item for item in status.json()["items"]}
    assert items["part"]["status"] == "conflict-or-corrupt"
    assert items["other"]["status"] == "unstarted"
    result = client.post(
        "/v1/sessions", headers=HEADERS,
        json={"protocol_version": "1.1", "request_id": _rid(), "base_revision": 0,
              "dataset_id": dataset_id, "item_id": items["part"]["item_id"]},
    )
    assert result.status_code == 400
    assert result.json()["code"] == "validation_failed"
    assert "修復" in result.json()["message"]
    assert corrupt.read_bytes() == content


def test_valid_review_sidecar_is_visible_after_restart(dataset: Path, tmp_path: Path):
    from segvision.adapters.png_sidecar import ReviewStore
    from segvision.core.types import ReviewResult

    output = tmp_path / "separate-output"
    store = ReviewStore(output)
    store.save_review(ReviewResult(session_id="test", revision=1, image_id="part", class_id="part", policy_id="policy", reason="review"), actor="scripted_test")
    with TestClient(create_app(secret=SECRET, actor="scripted_test")) as restarted:
        opened = _open(restarted, dataset)
        status = restarted.get(f"/v1/datasets/{opened['dataset_id']}/work-status", headers={**HEADERS, "X-SegVision-Output-Path": str(output)})
        assert status.status_code == 200, status.text
        assert status.json()["items"][0]["status"] == "needs-review"


def test_corrupt_review_draft_is_reported_without_modifying_sidecar(dataset: Path, tmp_path: Path):
    from segvision.adapters.png_sidecar import ReviewStore
    from segvision.core.types import ReviewResult

    output = tmp_path / "separate-output"
    store = ReviewStore(output)
    path = store.save_review(ReviewResult(session_id="test", revision=1, image_id="part", class_id="part", policy_id="policy", reason="review", draft_mask=np.ones((1, 1), dtype=bool)), actor="scripted_test")
    original = path.read_bytes()
    draft_name = json.loads(original)["draft"]["filename"]
    (path.parent / draft_name).write_bytes(b"corrupt draft")
    with TestClient(create_app(secret=SECRET, actor="scripted_test")) as restarted:
        opened = _open(restarted, dataset)
        status = restarted.get(f"/v1/datasets/{opened['dataset_id']}/work-status", headers={**HEADERS, "X-SegVision-Output-Path": str(output)})
        assert status.status_code == 200, status.text
        assert status.json()["items"][0]["status"] == "conflict-or-corrupt"
    assert path.read_bytes() == original


def test_missing_accepted_schema_reports_repair_without_changing_data(client: TestClient, dataset: Path, tmp_path: Path, monkeypatch):
    from dataclasses import replace

    import segvision.adapters.png_sidecar as persistence
    from tests.e2e.test_persistence_faults import committed

    output = tmp_path / "separate-output"
    pair = persistence.AcceptedStore(output).save(replace(committed(), image_id="part"))
    before = pair.sidecar_path.read_bytes()
    original_schema_path = persistence._schema_path
    monkeypatch.setattr(persistence, "_schema_path", lambda name: tmp_path / "missing-schema" if name == "accepted-sidecar.schema.json" else original_schema_path(name))
    opened = _open(client, dataset)
    status = client.get(f"/v1/datasets/{opened['dataset_id']}/work-status", headers={**HEADERS, "X-SegVision-Output-Path": str(output)})
    assert status.status_code == 400
    assert status.json()["code"] == "validation_failed"
    assert "修復應用程式" in status.json()["message"]
    assert pair.sidecar_path.read_bytes() == before


def test_asset_token_rejects_path_traversal(client: TestClient):
    r = client.get("/v1/assets/..%2Fetc%2Fpasswd", headers=HEADERS)
    assert r.json()["code"] in {"unauthorized", "not_found"}


def test_create_is_image_open_revision_zero(client: TestClient, dataset: Path):
    opened = _open(client, dataset)
    item_id = client.get(
        f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS
    ).json()["items"][0]["item_id"]
    snap = client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "dataset_id": opened["dataset_id"],
            "item_id": item_id,
        },
    ).json()
    assert snap["workflow_state"] == "IMAGE_OPEN"
    assert snap["revision"] == 0
    assert snap["user_roi_full"] is None
    assert snap["class_id"] is None


def test_two_point_work_area_can_start_manual_brush_before_sam(client: TestClient, dataset: Path):
    opened = _open(client, dataset)
    item_id = client.get(
        f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS
    ).json()["items"][0]["item_id"]
    created = client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "dataset_id": opened["dataset_id"],
            "item_id": item_id,
        },
    ).json()
    sid = created["protocol_session_id"]
    manual = client.post(
        f"/v1/sessions/{sid}/manual-empty",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "roi_xyxy": [10, 10, 30, 30],
        },
    )
    assert manual.status_code == 200, manual.text
    manual_snap = manual.json()
    assert manual_snap["workflow_state"] == "MANUAL_EMPTY"
    assert manual_snap["controls"]["local_edit"] is True
    edited = client.post(
        f"/v1/sessions/{sid}/edits",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": manual_snap["revision"],
            "operation": "brush",
            "points": [[1, 1]],
            "radius": 3,
            "clip_rect": [1, 1, 2, 2],
        },
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["workflow_state"] == "LOCAL_EDITING"


def test_accept_can_retry_after_output_lock_is_released(client: TestClient, dataset: Path, tmp_path: Path):
    from segvision.adapters.png_sidecar import _storage_key
    opened = _open(client, dataset)
    item = client.get(f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS).json()['items'][0]
    created = client.post('/v1/sessions', headers=HEADERS, json={
        'protocol_version': '1.1', 'request_id': _rid(), 'base_revision': 0,
        'dataset_id': opened['dataset_id'], 'item_id': item['item_id'],
    }).json()
    sid = created['protocol_session_id']
    out = tmp_path / 'retry-output'
    out.mkdir()
    headers = {**HEADERS, 'X-SegVision-Resolved-Path': str(dataset), 'X-SegVision-Output-Path': str(out)}
    locked = client.post(f'/v1/sessions/{sid}/lock-roi', headers=headers, json={
        'protocol_version': '1.1', 'request_id': _rid(), 'base_revision': 0,
        'class_id': 'part', 'roi_xyxy': [10, 8, 38, 36],
    })
    assert locked.status_code == 200, locked.text
    snap = locked.json()
    original_candidate = snap['selected_candidate_id']
    lock = out / f".{_storage_key(item['image_id'])}.accept.lock"
    lock.write_bytes(b'held by another save')
    def attempt():
        return client.post(f'/v1/sessions/{sid}/accept', headers=headers, json={
            'protocol_version': '1.1', 'request_id': _rid(), 'base_revision': snap['revision'],
            'acknowledge_warnings': [w['code'] for w in snap['warnings']],
        })
    failure = attempt()
    assert failure.status_code != 200
    assert lock.read_bytes() == b'held by another save'
    lock.unlink()  # This test owns the synthetic lock; the other save has finished.
    retry = attempt()
    assert retry.status_code == 200, retry.text
    assert retry.json()['workflow_state'] == 'ACCEPTED'
    assert retry.json()['selected_candidate_id'] == original_candidate
    assert len(list(out.glob('*.json'))) == 1


def test_annotation_loop_select_refine_edit_accept(client: TestClient, dataset: Path, tmp_path: Path):
    opened = _open(client, dataset)
    item_id = client.get(
        f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS
    ).json()["items"][0]["item_id"]
    created = client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "dataset_id": opened["dataset_id"],
            "item_id": item_id,
        },
    ).json()
    sid = created["protocol_session_id"]
    out = tmp_path / "out"
    out.mkdir()
    headers = {**HEADERS, "X-SegVision-Resolved-Path": str(dataset), "X-SegVision-Output-Path": str(out)}
    locked = client.post(
        f"/v1/sessions/{sid}/lock-roi",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "session_id": sid,
            "base_revision": 0,
            "class_id": "part",
            "roi_xyxy": [10, 8, 38, 36],
        },
    )
    assert locked.status_code == 200, locked.text
    snap = locked.json()
    assert snap["revision"] == 1
    assert 1 <= len(snap["candidates"]) <= 3
    warning_codes = [warning["code"] for warning in snap["warnings"]]
    assert len(warning_codes) == len(set(warning_codes))
    cid = snap["candidates"][0]["candidate_id"]
    selected = client.post(
        f"/v1/sessions/{sid}/select",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "candidate_id": cid,
        },
    ).json()
    assert selected["selected_candidate_id"] == cid
    cancelled = client.post(
        f"/v1/sessions/{sid}/select",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "candidate_id": None,
        },
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["selected_candidate_id"] is None
    assert cancelled.json()["controls"]["accept"] is False
    assert len(cancelled.json()["candidates"]) == len(snap["candidates"])
    selected = client.post(
        f"/v1/sessions/{sid}/select",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "candidate_id": cid,
        },
    ).json()
    assert selected["selected_candidate_id"] == cid
    refined = client.post(
        f"/v1/sessions/{sid}/refinements",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "x": 20,
            "y": 20,
            "label": 1,
        },
    )
    assert refined.status_code == 200, refined.text
    refined_snap = refined.json()
    refined_candidate = next(
        candidate
        for candidate in refined_snap["candidates"]
        if candidate["candidate_id"] == refined_snap["selected_candidate_id"]
    )
    assert refined_candidate["prompt_points"] == [{"x": 20, "y": 20, "label": 1}]
    edited = client.post(
        f"/v1/sessions/{sid}/edits",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "operation": "erase",
            "points": [[0, 0]],
            "radius": 3,
            "clip_rect": [0, 0, 1, 1],
        },
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["workflow_state"] == "LOCAL_EDITING"
    stale = client.post(
        f"/v1/sessions/{sid}/edits",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "operation": "grow",
        },
    )
    assert stale.json()["code"] == "revision_conflict"
    acks = [w["code"] for w in edited.json()["warnings"]]
    accepted = client.post(
        f"/v1/sessions/{sid}/accept",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "acknowledge_warnings": acks,
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["workflow_state"] == "ACCEPTED"
    assert accepted.json()["persist"]["training_eligible"] is True
    assert str(out) not in json.dumps(accepted.json())


def test_prompt_delete_and_frozen_region_roundtrip(
    client: TestClient, dataset: Path, tmp_path: Path
):
    opened = _open(client, dataset)
    item_id = client.get(
        f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS
    ).json()["items"][0]["item_id"]
    created = client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "dataset_id": opened["dataset_id"],
            "item_id": item_id,
        },
    ).json()
    sid = created["protocol_session_id"]
    output = tmp_path / "frozen-output"
    output.mkdir()
    headers = {**HEADERS, "X-SegVision-Output-Path": str(output)}
    locked = client.post(
        f"/v1/sessions/{sid}/lock-roi",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "class_id": "part",
            "roi_xyxy": [10, 8, 38, 36],
        },
    )
    assert locked.status_code == 200, locked.text

    refined = client.post(
        f"/v1/sessions/{sid}/refinements",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "x": 20,
            "y": 20,
            "label": 1,
        },
    )
    assert refined.status_code == 200, refined.text
    prompt = refined.json()["prompt_points"][0]
    assert prompt["point_id"]

    deleted = client.post(
        f"/v1/sessions/{sid}/prompts/delete",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "prompt_id": prompt["point_id"],
        },
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["prompt_points"] == []
    assert deleted.json()["revision"] == 1

    frozen = client.post(
        f"/v1/sessions/{sid}/regions/lock",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "x": 20,
            "y": 20,
            "guard": True,
        },
    )
    assert frozen.status_code == 200, frozen.text
    snap = frozen.json()
    assert len(snap["frozen_regions"]) == 1
    assert snap["assets"]["locked_foreground"]
    region_id = snap["frozen_regions"][0]["region_id"]

    unfrozen = client.post(
        f"/v1/sessions/{sid}/regions/unlock",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "region_id": region_id,
        },
    )
    assert unfrozen.status_code == 200, unfrozen.text
    assert unfrozen.json()["frozen_regions"] == []

    frozen = client.post(
        f"/v1/sessions/{sid}/regions/lock",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "x": 20,
            "y": 20,
        },
    )
    assert frozen.status_code == 200, frozen.text
    next_region = client.post(
        f"/v1/sessions/{sid}/regions/next",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
        },
    )
    assert next_region.status_code == 200, next_region.text
    snap = next_region.json()
    assert snap["pass_index"] == 2
    assert snap["revision"] == 2
    assert snap["candidates"] == []
    assert len(snap["frozen_regions"]) == 1
    assert snap["controls"]["roi"] is True

    # A new pass starts empty; locking a fresh ROI re-enables MobileSAM.
    relocked = client.post(
        f"/v1/sessions/{sid}/lock-roi",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 2,
            "class_id": "part",
            "roi_xyxy": [11, 8, 39, 36],
        },
    )
    assert relocked.status_code == 200, relocked.text
    snap = relocked.json()
    assert snap["revision"] == 3
    assert snap["controls"]["refine"] is True

    accepted = client.post(
        f"/v1/sessions/{sid}/accept",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 3,
            "acknowledge_warnings": [warning["code"] for warning in snap["warnings"]],
        },
    )
    assert accepted.status_code == 200, accepted.text
    sidecar = json.loads(next(output.glob("*.json")).read_text(encoding="utf-8"))
    assert sidecar["schema_version"] == 2
    assert sidecar["region_workflow"]["pass_index"] == 2
    assert len(sidecar["region_workflow"]["frozen_regions"]) == 1


def test_merge_edit_flattens_foreground_region_and_undoes(
    client: TestClient, dataset: Path
):
    """The existing edits endpoint exposes the explicit foreground merge."""
    opened = _open(client, dataset)
    item_id = client.get(
        f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS
    ).json()["items"][0]["item_id"]
    created = client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "dataset_id": opened["dataset_id"],
            "item_id": item_id,
        },
    ).json()
    sid = created["protocol_session_id"]
    locked = client.post(
        f"/v1/sessions/{sid}/lock-roi",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "class_id": "part",
            "roi_xyxy": [10, 8, 38, 36],
        },
    )
    assert locked.status_code == 200, locked.text
    region = client.post(
        f"/v1/sessions/{sid}/regions/lock",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "x": 20,
            "y": 20,
            "guard": True,
        },
    )
    assert region.status_code == 200, region.text
    assert len(region.json()["frozen_regions"]) == 1

    merged = client.post(
        f"/v1/sessions/{sid}/edits",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "operation": "merge",
            "points": [],
            "radius": 0,
        },
    )
    assert merged.status_code == 200, merged.text
    assert merged.json()["workflow_state"] == "LOCAL_EDITING"
    assert merged.json()["frozen_regions"] == []
    assert merged.json()["controls"]["merge_regions"] is False

    undone = client.post(
        f"/v1/sessions/{sid}/undo",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
        },
    )
    assert undone.status_code == 200, undone.text
    assert undone.json()["workflow_state"] == "PROPOSAL_READY"
    assert len(undone.json()["frozen_regions"]) == 1


def test_decode_host_path_accepts_raw_and_percent_encoded_unicode():
    raw = r"C:\Users\資料\masks"
    assert decode_host_path(raw) == raw
    assert decode_host_path(quote(raw, safe="")) == raw
    assert decode_host_path("") is None
    assert decode_host_path(None) is None


def test_accept_reads_percent_encoded_unicode_output_header(tmp_path: Path, dataset: Path):
    client = TestClient(create_app(secret=SECRET, actor="scripted_test"))
    opened = _open(client, dataset)
    items = client.get(f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS).json()
    created = client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "dataset_id": opened["dataset_id"],
            "item_id": items["items"][0]["item_id"],
        },
    ).json()
    out = tmp_path / "輸出"
    out.mkdir()
    headers = {
        **HEADERS,
        "X-SegVision-Resolved-Path": str(dataset),
        "X-SegVision-Output-Path": quote(str(out), safe=""),
    }
    sid = created["protocol_session_id"]
    locked = client.post(
        f"/v1/sessions/{sid}/lock-roi",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "session_id": sid,
            "base_revision": 0,
            "class_id": "part",
            "roi_xyxy": [10, 8, 38, 36],
        },
    )
    assert locked.status_code == 200, locked.text
    snap = locked.json()
    accepted = client.post(
        f"/v1/sessions/{sid}/accept",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "session_id": sid,
            "base_revision": snap["revision"],
            "acknowledge_warnings": [warning["code"] for warning in snap["warnings"]],
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["workflow_state"] == "ACCEPTED"
    assert list(out.glob("*.json"))


def test_nested_dataset_accept_publishes_a_flat_output_pair(tmp_path: Path):
    dataset = tmp_path / "dataset"
    nested = dataset / "batch-a"
    nested.mkdir(parents=True)
    rgb = np.zeros((40, 50, 3), dtype=np.uint8)
    rgb[14:28, 18:32] = 200
    Image.fromarray(rgb).save(nested / "part.png")
    client = TestClient(create_app(secret=SECRET, actor="scripted_test"))

    opened = _open(client, dataset)
    items = client.get(f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS).json()
    assert items["items"][0]["image_id"] == "batch-a/part"
    created = client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "dataset_id": opened["dataset_id"],
            "item_id": items["items"][0]["item_id"],
        },
    ).json()
    output = tmp_path / "out"
    output.mkdir()
    headers = {
        **HEADERS,
        "X-SegVision-Resolved-Path": str(dataset),
        "X-SegVision-Output-Path": str(output),
    }
    sid = created["protocol_session_id"]
    locked = client.post(
        f"/v1/sessions/{sid}/lock-roi",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "session_id": sid,
            "base_revision": 0,
            "class_id": "Defect",
            "roi_xyxy": [10, 8, 38, 36],
        },
    )
    assert locked.status_code == 200, locked.text
    snap = locked.json()
    accepted = client.post(
        f"/v1/sessions/{sid}/accept",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "session_id": sid,
            "base_revision": snap["revision"],
            "acknowledge_warnings": [warning["code"] for warning in snap["warnings"]],
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["workflow_state"] == "ACCEPTED"
    assert list(output.glob("*.json"))
    assert not (output / "batch-a").exists()


def test_needs_review_not_training_eligible(client: TestClient, dataset: Path, tmp_path: Path):
    opened = _open(client, dataset)
    item_id = client.get(
        f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS
    ).json()["items"][0]["item_id"]
    created = client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "dataset_id": opened["dataset_id"],
            "item_id": item_id,
        },
    ).json()
    sid = created["protocol_session_id"]
    out = tmp_path / "review"
    out.mkdir()
    headers = {**HEADERS, "X-SegVision-Resolved-Path": str(dataset), "X-SegVision-Output-Path": str(out)}
    locked = client.post(
        f"/v1/sessions/{sid}/lock-roi",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 0,
            "class_id": "part",
            "roi_xyxy": [10, 8, 38, 36],
        },
    )
    assert locked.status_code == 200, locked.text
    reviewed = client.post(
        f"/v1/sessions/{sid}/needs-review",
        headers=headers,
        json={
            "protocol_version": "1.1",
            "request_id": _rid(),
            "base_revision": 1,
            "reason": "uncertain edge",
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["workflow_state"] == "NEEDS_REVIEW"
    assert reviewed.json()["persist"]["training_eligible"] is False
    review_sidecar = out / "review" / "part.json"
    assert review_sidecar.is_file()
    review_record = json.loads(review_sidecar.read_text(encoding="utf-8"))
    assert review_record["status"] == "needs_review"
    assert review_record["training_eligible"] is False
    assert review_record["reason"] == "uncertain edge"
    assert review_record["draft"] is not None
    assert (out / "review" / review_record["draft"]["filename"]).is_file()
    assert not list(out.glob("*.json")), "Needs Review must not publish an accepted sidecar"
    assert not list(out.glob("*.png")), "Needs Review must not publish an accepted mask"


def test_idempotent_request_id(client: TestClient, dataset: Path):
    opened = _open(client, dataset)
    item_id = client.get(
        f"/v1/datasets/{opened['dataset_id']}/items", headers=HEADERS
    ).json()["items"][0]["item_id"]
    rid = _rid()
    body = {
        "protocol_version": "1.1",
        "request_id": rid,
        "base_revision": 0,
        "dataset_id": opened["dataset_id"],
        "item_id": item_id,
    }
    a = client.post("/v1/sessions", headers=HEADERS, json=body).json()
    b = client.post("/v1/sessions", headers=HEADERS, json=body).json()
    assert a["protocol_session_id"] == b["protocol_session_id"]


def test_real_localhost_process_health(dataset: Path):
    env = os.environ.copy()
    env["CUDA_VISIBLE_DEVICES"] = "-1"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "segvision.transport.desktop_api",
            "--secret",
            SECRET,
            "--port",
            "0",
            "--actor",
            "scripted_test",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=str(Path(__file__).resolve().parents[2]),
    )
    try:
        line = proc.stdout.readline() if proc.stdout else ""
        info = json.loads(line)
        port = int(info["port"])
        deadline = time.time() + 10
        last = None
        while time.time() < deadline:
            try:
                last = httpx.get(
                    f"http://127.0.0.1:{port}/v1/health",
                    headers=HEADERS,
                    timeout=1.0,
                )
                if last.status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        assert last is not None and last.status_code == 200
        denied = httpx.get(
            f"http://127.0.0.1:{port}/v1/health",
            headers={"X-SegVision-Protocol-Version": "1.0"},
            timeout=1.0,
        )
        assert denied.json()["code"] == "unauthorized"
        mismatch = httpx.get(
            f"http://127.0.0.1:{port}/v1/health",
            headers={**HEADERS, "X-SegVision-Protocol-Version": "1.0"},
            timeout=1.0,
        )
        assert mismatch.json()["code"] == "protocol_version_mismatch"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_import_segvision_does_not_bind_port():
    import importlib

    import segvision

    importlib.reload(segvision)
    assert hasattr(segvision, "SegVisionEngine")

@pytest.mark.parametrize("shapes,selected_label", [
    ([], None),
    ([{"label": "scratch", "shape_type": "rectangle", "points": [[18, 14], [32, 28]]}], None),
    ([{"label": "scratch", "shape_type": "polygon", "points": [[18, 14], [32, 14], [30, 28], [18, 28]]}], None),
    ([{"label": "scratch", "shape_type": "rectangle", "points": [[18, 14], [32, 28]]},
      {"label": "dent", "shape_type": "rectangle", "points": [[3, 3], [8, 8]]}], "scratch"),
])
def test_annotation_handoff_can_start_sam_and_return(client: TestClient, dataset: Path, shapes, selected_label):
    task = _rid()
    annotation = {"imagePath": "part.png", "imageWidth": 50, "imageHeight": 40, "shapes": shapes}
    metadata = json.dumps({"task_id": task, "name": "part.png", "annotation": annotation}).encode()
    upload = len(metadata).to_bytes(4, "big") + metadata + (dataset / "part.png").read_bytes()
    response = client.post("/v1/assets/annotation-handoff", headers={**HEADERS, "content-type": "application/octet-stream"}, content=upload)
    assert response.is_success, response.text
    opened = response.json()
    snap = opened["snapshot"]
    sid = snap["protocol_session_id"]
    if selected_label:
        assert set(opened["choose_label"]) == {"scratch", "dent"}
        imported = client.post("/v1/labelme/import", headers=HEADERS, json={
            "request_id": _rid(), "session_id": sid, "base_revision": snap["revision"],
            "use_sidecar": True, "preserve_label": True, "selected_label": selected_label,
        })
        assert imported.is_success, imported.text
        snap = imported.json()["snapshot"]
    source_id = snap["selected_candidate_id"]
    roi = client.post(f"/v1/sessions/{sid}/lock-roi", headers=HEADERS, json={
        "request_id": _rid(), "base_revision": snap["revision"], "class_id": snap["class_id"] or opened["item"]["class_id"],
        "roi_xyxy": [10, 8, 38, 36],
    })
    assert roi.is_success, roi.text
    sam = roi.json()
    assert sam["revision"] > snap["revision"]
    assert sam["controls"]["refine"]
    assert sam["selected_candidate_id"] != source_id
    refined = client.post(f"/v1/sessions/{sid}/refinements", headers=HEADERS, json={
        "request_id": _rid(), "base_revision": sam["revision"], "x": 20, "y": 20, "label": 1,
    })
    assert refined.is_success, refined.text
    snap = refined.json()
    returned = client.post(f"/v1/annotation-handoffs/{task}/result", headers=HEADERS, json={
        "request_id": _rid(), "session_id": sid, "base_revision": snap["revision"],
        "candidate_id": snap["selected_candidate_id"],
    })
    assert returned.is_success, returned.text
    assert returned.json()["annotation"]["shapes"]
    assert returned.json()["label"] == snap["class_id"]

@pytest.mark.parametrize("failure", ["manual-edit", "model-error"])
def test_annotation_handoff_never_loses_import_on_sam_failure(client: TestClient, dataset: Path, monkeypatch, failure):
    task = _rid()
    shapes = [{"label": "scratch", "shape_type": "rectangle", "points": [[18, 14], [32, 28]]}]
    annotation = {"imagePath": "part.png", "imageWidth": 50, "imageHeight": 40, "shapes": shapes}
    metadata = json.dumps({"task_id": task, "name": "part.png", "annotation": annotation}).encode()
    upload = len(metadata).to_bytes(4, "big") + metadata + (dataset / "part.png").read_bytes()
    opened = client.post("/v1/assets/annotation-handoff", headers={**HEADERS, "content-type": "application/octet-stream"}, content=upload).json()
    snap = opened["snapshot"]
    sid = snap["protocol_session_id"]
    path = f"/v1/sessions/{sid}"
    if failure == "manual-edit":
        edited = client.post(f"{path}/edits", headers=HEADERS, json={
            "request_id": _rid(), "base_revision": snap["revision"], "operation": "brush",
            "points": [[30, 20], [36, 20]], "radius": 1,
        })
        assert edited.is_success, edited.text
        snap = edited.json()
    else:
        def fail(*args, **kwargs):
            raise RuntimeError("SAM unavailable")
        monkeypatch.setattr(client.app.state.application.backend, "encode", fail)
    attempted = client.post(f"{path}/lock-roi", headers=HEADERS, json={
        "request_id": _rid(), "base_revision": snap["revision"], "class_id": "scratch", "roi_xyxy": [10, 8, 38, 36],
    })
    assert not attempted.is_success
    current = client.app.state.application.snapshot(sid)
    assert current["selected_candidate_id"] == snap["selected_candidate_id"]
    assert current["assets"]["mask"]


def test_annotation_handoff_requires_label_before_sam_when_multiple_labels(client: TestClient, dataset: Path):
    task = _rid()
    annotation = {"imagePath": "part.png", "imageWidth": 50, "imageHeight": 40, "shapes": [
        {"label": "刮傷", "shape_type": "rectangle", "points": [[18, 14], [32, 28]]},
        {"label": "dent", "shape_type": "rectangle", "points": [[3, 3], [8, 8]]},
    ]}
    metadata = json.dumps({"task_id": task, "name": "part.png", "annotation": annotation}).encode()
    upload = len(metadata).to_bytes(4, "big") + metadata + (dataset / "part.png").read_bytes()
    opened = client.post("/v1/assets/annotation-handoff", headers={**HEADERS, "content-type": "application/octet-stream"}, content=upload)
    assert opened.is_success, opened.text
    data = opened.json()
    assert set(data["choose_label"]) == {"刮傷", "dent"}
    snap = data["snapshot"]
    sid = snap["protocol_session_id"]
    response = client.post(f"/v1/sessions/{sid}/lock-roi", headers=HEADERS, json={
        "request_id": _rid(), "base_revision": snap["revision"], "class_id": data["item"]["class_id"],
        "roi_xyxy": [10, 8, 38, 36],
    })
    assert response.status_code == 400, response.text
    assert "先選擇" in response.json()["message"]
    manual = client.post(f"/v1/sessions/{sid}/manual-empty", headers=HEADERS, json={
        "request_id": _rid(), "base_revision": snap["revision"], "roi_xyxy": [10, 8, 38, 36],
    })
    assert manual.status_code == 400, manual.text
    assert "先選擇" in manual.json()["message"]
    imported = client.post("/v1/labelme/import", headers=HEADERS, json={
        "request_id": _rid(), "session_id": sid, "base_revision": snap["revision"],
        "use_sidecar": True, "preserve_label": True, "selected_label": "刮傷",
    })
    assert imported.is_success, imported.text
    snap = imported.json()["snapshot"]
    response = client.post(f"/v1/sessions/{sid}/lock-roi", headers=HEADERS, json={
        "request_id": _rid(), "base_revision": snap["revision"], "class_id": "刮傷",
        "roi_xyxy": [10, 8, 38, 36],
    })
    assert response.is_success, response.text
    assert response.json()["controls"]["refine"]


def test_viewer_workbench_lasso_is_bound_to_one_uploaded_image(client: TestClient, dataset: Path):
    task = _rid()
    doc = {"imageWidth": 50, "imageHeight": 40, "shapes": [
        {"label": "bear", "shape_type": "rectangle", "points": [[18, 14], [32, 28]]},
    ]}
    metadata = json.dumps({"task_id": task, "name": "viewer.png", "annotation": doc}).encode()
    source = (dataset / "part.png").read_bytes()
    opened = client.post("/v1/assets/annotation-handoff", headers={**HEADERS, "content-type": "application/octet-stream"},
                         content=len(metadata).to_bytes(4, "big") + metadata + source)
    assert opened.is_success, opened.text
    snapshot = opened.json()["snapshot"]
    sid = snapshot["protocol_session_id"]
    url = f"/v1/sessions/{sid}"
    request = {"request_id": _rid(), "grant_id": task, "base_revision": snapshot["revision"]}
    preview = dict(request, op="preview", action="remove", scope="lasso",
                   candidate_id=snapshot["selected_candidate_id"], points=[[18, 14], [25, 14], [18, 23]])
    denied = client.post(url + "/local-edits", headers=HEADERS, json=dict(preview, grant_id=_rid()))
    assert denied.status_code == 401, denied.text
    plan = client.post(url + "/local-edits", headers=HEADERS, json=preview)
    assert plan.is_success and plan.json()["removed"] > 0, plan.text
    edit = client.post(url + "/local-edits", headers=HEADERS,
                       json=dict(request, op="apply", preview_id=plan.json()["preview_id"], request_id=_rid()))
    assert edit.is_success, edit.text
    updated = edit.json()
    assert updated["selected_candidate_id"] != snapshot["selected_candidate_id"]
    result = client.post(f"/v1/annotation-handoffs/{task}/result", headers=HEADERS,
                         json={"session_id": sid, "request_id": _rid(), "base_revision": updated["revision"],
                               "candidate_id": updated["selected_candidate_id"], "acknowledge_cleanup": True})
    assert result.is_success, result.text
    output = result.json()["annotation"]
    assert output["imagePath"] == "viewer.png" and output["shapes"][0]["label"] == "bear"
    assert output["shapes"][0]["shape_type"] == "polygon"
    closed = client.post(url + "/close", headers=HEADERS,
                         json={"request_id": _rid(), "base_revision": updated["revision"]})
    assert closed.is_success and (dataset / "part.png").read_bytes() == source
