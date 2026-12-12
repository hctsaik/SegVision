from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from segvision.transport.desktop_api.app import create_app

SECRET = "workflow-v11-secret"


def _headers(**extra: str) -> dict[str, str]:
    value = {
        "X-SegVision-Launch-Secret": SECRET,
        "X-SegVision-Protocol-Version": "1.1",
        "X-SegVision-Host-Proxy": "1",
    }
    value.update(extra)
    return value


def _rid() -> str:
    import uuid

    return uuid.uuid4().hex


def _dataset(root: Path) -> None:
    image = np.zeros((24, 32, 3), dtype=np.uint8)
    image[7:16, 9:23] = (180, 80, 40)
    Image.fromarray(image).save(root / "014.png")
    (root / "manifest.json").write_text(
        json.dumps({"class_id": "Defect", "items": ["014.png"]}), encoding="utf-8"
    )


def _open_and_create(client: TestClient, root: Path) -> tuple[dict, dict]:
    opened = client.post(
        "/v1/datasets/open",
        headers=_headers(**{"X-SegVision-Resolved-Path": str(root)}),
        json={"request_id": _rid(), "grant_id": "dataset-grant", "base_revision": 0},
    )
    assert opened.status_code == 200, opened.text
    dataset = opened.json()
    item_id = client.get(
        f"/v1/datasets/{dataset['dataset_id']}/items", headers=_headers()
    ).json()["items"][0]["item_id"]
    session = client.post(
        "/v1/sessions",
        headers=_headers(),
        json={
            "request_id": _rid(),
            "base_revision": 0,
            "dataset_id": dataset["dataset_id"],
            "item_id": item_id,
        },
    )
    assert session.status_code == 200, session.text
    return dataset, {**session.json(), "item_id": item_id}


@pytest.mark.parametrize('existing', ['file', 'broken_symlink'])
def test_labelme_export_does_not_replace_existing_annotation(tmp_path: Path, existing: str):
    _dataset(tmp_path)
    original = tmp_path / '014.json'
    if existing == 'file':
        original.write_bytes(b'{"user": "original annotation"}\n')
    else:
        try:
            original.symlink_to(tmp_path / 'missing-user-annotation.json')
        except OSError:
            pytest.skip('host does not permit symlink creation')
    app = create_app(secret=SECRET, actor='scripted_test')
    client = TestClient(app)
    _, created = _open_and_create(client, tmp_path)
    sid = created['protocol_session_id']
    document = {'version': '5.0.0', 'imagePath': '014.png', 'imageHeight': 24, 'imageWidth': 32,
                'shapes': [{'label': 'Defect', 'shape_type': 'polygon', 'points': [[9, 7], [22, 7], [22, 15], [9, 15]]}]}
    imported = client.post('/v1/labelme/import', headers=_headers(), json={
        'request_id': _rid(), 'base_revision': 0, 'session_id': sid, 'document': document})
    assert imported.status_code == 200, imported.text
    snapshot = imported.json()['snapshot']
    response = client.post('/v1/labelme/export', headers=_headers(**{'X-SegVision-Output-Path': str(tmp_path)}),
        json={'request_id': _rid(), 'base_revision': snapshot['revision'], 'session_id': sid})
    assert response.status_code != 200
    assert response.json()['code'] == 'validation_failed'
    if existing == 'file':
        assert original.read_bytes() == b'{"user": "original annotation"}\n'
    else:
        assert original.is_symlink() and not original.exists()
    assert not list(tmp_path.glob('.014.json.*.tmp'))


def test_concurrent_labelme_exports_publish_only_one_complete_file(tmp_path: Path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    import os
    _dataset(tmp_path)
    client = TestClient(create_app(secret=SECRET, actor='scripted_test'))
    dataset, first = _open_and_create(client, tmp_path)
    second = client.post('/v1/sessions', headers=_headers(), json={
        'request_id': _rid(), 'base_revision': 0, 'dataset_id': dataset['dataset_id'], 'item_id': first['item_id'],
    }).json()
    document = {'version': '5.0.0', 'imagePath': '014.png', 'imageHeight': 24, 'imageWidth': 32,
                'shapes': [{'label': 'Defect', 'shape_type': 'polygon', 'points': [[9, 7], [22, 7], [22, 15], [9, 15]]}]}
    sessions = [first['protocol_session_id'], second['protocol_session_id']]
    for sid in sessions:
        imported = client.post('/v1/labelme/import', headers=_headers(), json={
            'request_id': _rid(), 'base_revision': 0, 'session_id': sid, 'document': document})
        assert imported.status_code == 200, imported.text
    output = tmp_path / 'parallel-exports'
    output.mkdir()
    barrier = Barrier(2)
    original_link = os.link
    def delayed_link(source, destination, *args, **kwargs):
        if Path(destination) == output / '014.json':
            barrier.wait(timeout=10)
        return original_link(source, destination, *args, **kwargs)
    monkeypatch.setattr(os, 'link', delayed_link)
    def export(sid):
        return client.post('/v1/labelme/export', headers=_headers(**{'X-SegVision-Output-Path': str(output)}),
            json={'request_id': _rid(), 'base_revision': 0, 'session_id': sid})
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(export, sessions))
    assert sorted(response.status_code for response in responses) == [200, 400]
    assert json.loads((output / '014.json').read_text(encoding='utf-8'))['imagePath'] == '014.png'
    assert not list(output.glob('.014.json.*.tmp'))


def test_v11_labelme_draft_qa_and_resume(tmp_path: Path):
    _dataset(tmp_path)
    app = create_app(secret=SECRET, actor="scripted_test")
    client = TestClient(app)
    dataset, created = _open_and_create(client, tmp_path)
    sid = created["protocol_session_id"]
    item_id = created["item_id"]
    document = {
        "version": "5.0.0",
        "imagePath": "014.png",
        "imageHeight": 24,
        "imageWidth": 32,
        "shapes": [
            {
                "label": "Defect",
                "shape_type": "polygon",
                "points": [[9, 7], [22, 7], [22, 15], [9, 15]],
            }
        ],
    }
    imported = client.post(
        "/v1/labelme/import",
        headers=_headers(),
        json={"request_id": _rid(), "base_revision": 0, "session_id": sid, "document": document},
    )
    assert imported.status_code == 200, imported.text
    imported_body = imported.json()
    assert imported_body["draft"]["source_json_sha256"]
    snapshot = imported_body["snapshot"]
    assert snapshot["workflow_state"] == "LOCAL_EDITING"
    assert snapshot["draft"]["state"] == "saved"

    qa = client.post(
        f"/v1/sessions/{sid}/qa",
        headers=_headers(),
        json={"session_id": sid},
    )
    assert qa.status_code == 200, qa.text
    assert qa.json()["schema_version"] == 1

    preview = client.post(
        "/v1/labelme/preview",
        headers=_headers(),
        json={"session_id": sid},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["label"] == "Defect"
    preview_body = preview.json()
    assert preview_body["assets"]["polygon_preview"]
    assert preview_body["assets"]["difference_preview"]
    assert client.get(
        f"/v1/assets/{preview_body['assets']['polygon_preview']}", headers=_headers()
    ).status_code == 200
    output = tmp_path / "exports"
    exported = client.post(
        "/v1/labelme/export",
        headers=_headers(**{"X-SegVision-Output-Path": str(output)}),
        json={"request_id": _rid(), "base_revision": snapshot["revision"], "session_id": sid},
    )
    assert exported.status_code == 200, exported.text
    assert (output / "014.json").is_file()

    status = client.get(f"/v1/datasets/{dataset['dataset_id']}/work-status", headers=_headers())
    assert status.status_code == 200, status.text
    assert status.json()["items"][0]["status"] == "draft"

    labels = client.get("/v1/labels", headers=_headers())
    assert labels.status_code == 200
    assert labels.json()["labels"][0]["id"] == "Defect"

    draft_bytes_before = {path: path.read_bytes() for path in (tmp_path / "drafts").rglob("*") if path.is_file()}
    second = client.post(
        "/v1/sessions",
        headers=_headers(),
        json={
            "request_id": _rid(),
            "base_revision": 0,
            "dataset_id": dataset["dataset_id"],
            "item_id": item_id,
            "prototype_match": True,
        },
    ).json()
    assert second["draft"] == {"state": "available", "dirty": False, "resumable": True}
    assert second["workflow_state"] == "IMAGE_OPEN"
    assert {path: path.read_bytes() for path in (tmp_path / "drafts").rglob("*") if path.is_file()} == draft_bytes_before
    resumed = client.post(
        "/v1/drafts/load",
        headers=_headers(),
        json={
            "request_id": _rid(),
            "base_revision": 0,
            "dataset_id": dataset["dataset_id"],
            "item_id": item_id,
            "session_id": second["protocol_session_id"],
        },
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["snapshot"]["workflow_state"] == "LOCAL_EDITING"


def test_draft_resume_rejects_changed_source_without_overwriting_draft(tmp_path: Path):
    _dataset(tmp_path)
    client = TestClient(create_app(secret=SECRET, actor="scripted_test"))
    dataset, created = _open_and_create(client, tmp_path)
    sid, item_id = created["protocol_session_id"], created["item_id"]
    document = {
        "version": "5.0.0", "imagePath": "014.png", "imageHeight": 24, "imageWidth": 32,
        "shapes": [{"label": "Defect", "shape_type": "polygon", "points": [[9, 7], [22, 7], [22, 15], [9, 15]]}],
    }
    result = client.post("/v1/labelme/import", headers=_headers(), json={
        "request_id": _rid(), "base_revision": 0, "session_id": sid, "document": document,
    })
    assert result.status_code == 200, result.text
    before = {path: path.read_bytes() for path in (tmp_path / "drafts").rglob("*") if path.is_file()}
    assert before
    Image.fromarray(np.full((24, 32, 3), 17, dtype=np.uint8)).save(tmp_path / "014.png")
    reopened = client.post("/v1/sessions", headers=_headers(), json={
        "request_id": _rid(), "base_revision": 0, "dataset_id": dataset["dataset_id"],
        "item_id": item_id, "prototype_match": True,
    })
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["draft"]["state"] == "available"
    restore = client.post("/v1/drafts/load", headers=_headers(), json={
        "request_id": _rid(), "base_revision": 0, "dataset_id": dataset["dataset_id"],
        "item_id": item_id, "session_id": reopened.json()["protocol_session_id"],
    })
    assert restore.status_code == 400
    assert restore.json()["code"] == "validation_failed"
    assert {path: path.read_bytes() for path in (tmp_path / "drafts").rglob("*") if path.is_file()} == before


def test_labelme_import_identity_mapping_and_dirty_guard(tmp_path: Path):
    _dataset(tmp_path)
    app = create_app(secret=SECRET, actor="scripted_test")
    client = TestClient(app)
    _dataset_info, created = _open_and_create(client, tmp_path)
    sid = created["protocol_session_id"]
    base_document = {
        "version": "5.0.0",
        "imagePath": "014.png",
        "imageHeight": 24,
        "imageWidth": 32,
        "shapes": [
            {
                "label": "Scratch",
                "shape_type": "polygon",
                "points": [[9, 7], [22, 7], [22, 15], [9, 15]],
            }
        ],
    }
    mismatched = {**base_document, "imagePath": "other.png"}
    rejected = client.post(
        "/v1/labelme/import",
        headers=_headers(),
        json={"request_id": _rid(), "base_revision": 0, "session_id": sid, "document": mismatched},
    )
    assert rejected.status_code == 400
    assert rejected.json()["code"] == "validation_failed"
    assert client.get(f"/v1/sessions/{sid}", headers=_headers()).json()["revision"] == 0

    imported = client.post(
        "/v1/labelme/import",
        headers=_headers(),
        json={
            "request_id": _rid(),
            "base_revision": 0,
            "session_id": sid,
            "document": base_document,
            "label_mapping": {"Scratch": "Defect"},
        },
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["draft"]["label_mapping"] == {"Scratch": "Defect"}
    dirty_revision = imported.json()["snapshot"]["revision"]
    app.state.application._sessions[sid].persist["draft"]["dirty"] = True
    dirty = client.post(
        "/v1/labelme/import",
        headers=_headers(),
        json={
            "request_id": _rid(),
            "base_revision": dirty_revision,
            "session_id": sid,
            "document": {**base_document, "shapes": [{**base_document["shapes"][0], "label": "Defect"}]},
        },
    )
    assert dirty.status_code == 400
    assert "未儲存草稿" in dirty.json()["message"]


def test_incomplete_legacy_draft_blocks_resume_and_mutations_without_data_loss(tmp_path: Path):
    import hashlib
    from segvision.adapters.drafts import DraftStore

    _dataset(tmp_path)
    client = TestClient(create_app(secret=SECRET, actor="scripted_test"))
    dataset, created = _open_and_create(client, tmp_path)
    dataset_id, item_id = dataset["dataset_id"], created["item_id"]
    image = np.asarray(Image.open(tmp_path / "014.png").convert("RGB"))
    source_hash = hashlib.sha256(image.tobytes()).hexdigest()
    mask = np.zeros((24, 32), dtype=bool); mask[8:16, 10:20] = True
    DraftStore(tmp_path).save(dataset_id=dataset_id, item_id=item_id, source_sha256=source_hash,
                              payload={"class_id": "Defect", "roi_xyxy": [0, 0, 32, 24]}, mask=mask)
    files = {p: p.read_bytes() for p in (tmp_path / "drafts").rglob("*") if p.is_file()}
    opened = client.post("/v1/sessions", headers=_headers(), json={
        "request_id": _rid(), "base_revision": 0, "dataset_id": dataset_id,
        "item_id": item_id, "prototype_match": True,
    })
    assert opened.status_code == 200
    snap = opened.json(); sid = snap["protocol_session_id"]
    assert snap["draft"]["state"] == "available" and snap["workflow_state"] == "IMAGE_OPEN"
    requests = [
        ("/v1/drafts/load", {"dataset_id": dataset_id, "item_id": item_id, "session_id": sid}),
        (f"/v1/sessions/{sid}/lock-roi", {"class_id": "Defect", "roi_xyxy": [0, 0, 32, 24]}),
        (f"/v1/sessions/{sid}/accept", {"acknowledge_warnings": []}),
        ("/v1/drafts/flush", {"session_id": sid}),
    ]
    for path, payload in requests:
        response = client.post(path, headers=_headers(), json={"request_id": _rid(), "base_revision": 0, **payload})
        assert response.status_code == 400, (path, response.text)
        assert response.json()["code"] == "validation_failed"
        assert {p: p.read_bytes() for p in (tmp_path / "drafts").rglob("*") if p.is_file()} == files
    closed = client.post(f"/v1/sessions/{sid}/close", headers=_headers(), json={"request_id": _rid(), "base_revision": 0})
    assert closed.status_code == 200
    assert {p: p.read_bytes() for p in (tmp_path / "drafts").rglob("*") if p.is_file()} == files


def test_accept_cleans_only_verified_same_lineage_and_preserves_other_drafts(tmp_path: Path):
    import hashlib
    from segvision.adapters.drafts import DraftStore
    from segvision.application.backend import CropAwareFakeBackend
    from segvision.core.api import SegVisionEngine
    from segvision.core.draft_checkpoint import dump_checkpoint
    from segvision.core.geometry import reconstruct_full_mask

    dataset_root = tmp_path / "dataset"; dataset_root.mkdir(); _dataset(dataset_root)
    output = tmp_path / "output"; output.mkdir()
    client = TestClient(create_app(secret=SECRET, actor="scripted_test"))
    dataset, created = _open_and_create(client, dataset_root)
    sid, item_id, dataset_id = created["protocol_session_id"], created["item_id"], dataset["dataset_id"]
    document = {"version": "5.0.0", "imagePath": "014.png", "imageHeight": 24, "imageWidth": 32,
                "shapes": [{"label": "Defect", "shape_type": "polygon", "points": [[9, 7], [22, 7], [22, 15], [9, 15]]}]}
    result = client.post("/v1/labelme/import", headers=_headers(), json={
        "request_id": _rid(), "base_revision": 0, "session_id": sid, "document": document,
    })
    assert result.status_code == 200, result.text
    snap = result.json()["snapshot"]
    own_id = snap["draft"]["draft_id"]
    image = np.asarray(Image.open(dataset_root / "014.png").convert("RGB"))
    sha = hashlib.sha256(image.tobytes()).hexdigest()
    store = DraftStore(dataset_root); directory = store._item_dir(dataset_id, item_id)
    manual_mask = np.zeros((24, 32), dtype=bool); manual_mask[8:15, 10:20] = True
    legacy = store.save(dataset_id=dataset_id, item_id=item_id, source_sha256=sha,
                        payload={"class_id": "Defect"}, mask=manual_mask)
    other_core = SegVisionEngine(CropAwareFakeBackend()).start(image, "014", "Defect", [0, 0, 32, 24])
    other_core.begin_manual_empty(); other_core.edit("brush", points=[(10, 10)], radius=2)
    other_mask = reconstruct_full_mask(other_core.composited_mask, other_core.context)
    other = store.save(dataset_id=dataset_id, item_id=item_id, source_sha256=sha,
                       payload={"class_id": "Defect", "image_id": "014", "protocol_version": "1.1",
                                "checkpoint": dump_checkpoint(other_core, workflow="LOCAL_EDITING", acknowledged=[], brush_mode=False)},
                       mask=other_mask)
    protected = {p: p.read_bytes() for record in (legacy, other)
                 for p in (directory / f"{record['draft_id']}.json", directory / record["mask"]["path"])}
    assert (directory / f"{own_id}.json").is_file()
    response = client.post(f"/v1/sessions/{sid}/accept", headers=_headers(**{"X-SegVision-Output-Path": str(output)}),
                           json={"request_id": _rid(), "base_revision": snap["revision"],
                                 "acknowledge_warnings": [w["code"] for w in snap["warnings"]]})
    assert response.status_code == 200, response.text
    assert (output / "014.json").is_file()
    assert not (directory / f"{own_id}.json").exists()
    assert {path: path.read_bytes() for path in protected} == protected


def test_checkpoint_protocol_mismatch_rejects_without_touching_draft(tmp_path: Path):
    _dataset(tmp_path)
    client = TestClient(create_app(secret=SECRET, actor="scripted_test"))
    dataset, created = _open_and_create(client, tmp_path)
    sid, item_id, dataset_id = created["protocol_session_id"], created["item_id"], dataset["dataset_id"]
    document = {"version": "5.0.0", "imagePath": "014.png", "imageHeight": 24, "imageWidth": 32,
                "shapes": [{"label": "Defect", "shape_type": "polygon", "points": [[9, 7], [22, 7], [22, 15], [9, 15]]}]}
    saved = client.post("/v1/labelme/import", headers=_headers(), json={
        "request_id": _rid(), "base_revision": 0, "session_id": sid, "document": document,
    })
    assert saved.status_code == 200
    sidecar = next((tmp_path / "drafts").rglob("*.json"))
    data = json.loads(sidecar.read_text()); data["protocol_version"] = "1.0"
    sidecar.write_text(json.dumps(data))
    files = {p: p.read_bytes() for p in (tmp_path / "drafts").rglob("*") if p.is_file()}
    opened = client.post("/v1/sessions", headers=_headers(), json={"request_id": _rid(), "base_revision": 0,
                         "dataset_id": dataset_id, "item_id": item_id})
    response = client.post("/v1/drafts/load", headers=_headers(), json={
        "request_id": _rid(), "base_revision": 0, "dataset_id": dataset_id, "item_id": item_id,
        "session_id": opened.json()["protocol_session_id"],
    })
    assert response.status_code == 400 and response.json()["code"] == "validation_failed"
    assert {p: p.read_bytes() for p in files} == files


def test_import_sidecar_selects_one_class_and_exports_a_separate_review_dataset(tmp_path: Path):
    _dataset(tmp_path)
    image = tmp_path / "014.png"
    original = image.read_bytes()
    sidecar = image.with_suffix(".json")
    sidecar.write_text(json.dumps({
        "imagePath": image.name, "imageHeight": 24, "imageWidth": 32,
        "shapes": [
            {"label": "scratch", "shape_type": "rectangle", "points": [[27, 20], [8, 7]]},
            {"label": "dent", "shape_type": "polygon", "points": [[1, 1], [3, 1], [2, 4]]},
        ],
    }))
    before = sidecar.read_bytes()
    client = TestClient(create_app(secret=SECRET, actor="scripted_test"))
    _, first = _open_and_create(client, tmp_path)
    session = {"session_id": first["protocol_session_id"], "base_revision": 0}

    def post(endpoint, body, headers=None):
        response = client.post("/v1/labelme/" + endpoint, headers=headers or _headers(),
                               json={**session, **body, "request_id": _rid()})
        assert response.status_code == 200, response.text
        return response.json()

    source = {"use_sidecar": True, "preserve_label": True}
    assert post("import", source)["choose_label"] == ["scratch", "dent"]
    imported = post("import", {**source, "selected_label": "scratch"})
    assert imported["snapshot"]["class_id"] == "scratch"
    assert imported["snapshot"]["workflow_state"] == "LOCAL_EDITING"
    result = post("export", {"review_package": True}, _headers(**{"X-SegVision-Output-Path": str(tmp_path)}))
    target = tmp_path / result["package"]
    assert (target / image.name).read_bytes() == original
    assert (target / "classes.txt").read_text().splitlines() == ["scratch"]
    assert len((target / "labels/014.txt").read_text().split()) == 5
    assert json.loads((target / "014.json").read_text())["shapes"][0]["label"] == "scratch"
    assert sidecar.read_bytes() == before
