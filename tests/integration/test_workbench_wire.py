from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from segvision.adapters import AcceptedStore, ReviewStore
from segvision.application.errors import ProtocolError
from segvision.application.protocol import SNAPSHOT_MUTATING, operations
from segvision.application.service import DesktopApplication
from segvision.core.geometry import reconstruct_full_mask
from segvision.transport.desktop_api.app import create_app
from tests.e2e.helpers import make_session
from tests.integration.test_desktop_workflow_v11 import SECRET, _headers, _open_and_create, _rid
from tests.unit.test_mask_pairing import make_pair


def _wire(root: Path, reference=True):
    app = create_app(secret=SECRET, actor="scripted_test")
    client = TestClient(app)
    make_pair(root, reference)
    (root / "manifest.json").write_text(json.dumps({"class_id": "Defect", "items": ["a.png"]}))
    dataset, snap = _open_and_create(client, root)
    return app.state.application, client, dataset, snap


def _post(client, snap, verb, headers=None, **kw):
    sid = snap["protocol_session_id"]
    return client.post(
        f"/v1/sessions/{sid}/{verb}",
        headers=_headers(**(headers or {})),
        json={
            "base_revision": snap["revision"],
            "request_id": _rid(),
            "grant_id": "dataset-grant",
            **kw,
        },
    )


def _digests(root):
    return {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*") if p.is_file()}


def _mask(app, token):
    with Image.open(io.BytesIO(app.assets.get(token).body)) as image:
        return np.asarray(image) == 255


def test_workbench_operations_and_host_bindings():
    rust = Path("apps/desktop-host/src-tauri/src/lib.rs").read_text()
    for key in ["repair_preview", "repair_apply", "compare_masks", "revision_draft"]:
        op = f"sessions.{key}"
        assert op in operations()
        assert (op in SNAPSHOT_MUTATING) is (key in {"repair_apply", "revision_draft"})
        assert f'"sessions_{key}"' in rust and f"fn sessions_{key}(" in rust
        assert f"sessions_{key}," in rust


@pytest.mark.parametrize("reference", [True, False])
def test_compare_read_only_draft_revalidates_roles_and_ownership(tmp_path, reference):
    app, client, ds, snap = _wire(tmp_path, reference)
    assert snap["controls"]["mask_comparison"]
    before = _digests(tmp_path)
    response = _post(client, snap, "compare-masks")
    assert response.status_code == 200, response.text
    pair = response.json()
    assert str(tmp_path) not in response.text and "prediction.png" not in response.text
    assert (pair["reference"] is not None) == reference
    if reference:
        m = pair["metrics"]
        assert m["fp"] == m["fn"] == 1 and m["iou"] == 0.5 and m["dice"] == 2 / 3
        assert _mask(app, m["fp_token"])[3, 3] and _mask(app, m["fn_token"])[3, 6]
    else:
        assert pair["metrics"] is None
    assert _digests(tmp_path) == before
    other = app.create_session(
        dataset_id=ds["dataset_id"], item_id=snap["item_id"], request_id=_rid()
    )
    args = {"comparison_id": pair["comparison_id"], "request_id": _rid()}
    assert _post(client, other, "revision-draft", **args).status_code == 409
    assert _post(client, snap, "revision-draft", base_revision=5, **args).status_code == 409
    response = _post(client, snap, "revision-draft", **args)
    assert response.status_code == 200, response.text
    draft = response.json()
    assert draft == _post(client, snap, "revision-draft", **args).json()
    assert draft["draft"]["source"]["kind"] == "prediction"
    assert draft["draft"]["state"] == "saved"
    assert not draft["candidates"][0]["capabilities"]["can_refine"]
    assert np.array_equal(
        _mask(app, draft["assets"]["mask"]), _mask(app, pair["prediction"]["mask_token"])
    )
    assert len(list((tmp_path / "drafts").rglob("*.json"))) == 1
    assert all(_digests(tmp_path)[path] == digest for path, digest in before.items())


@pytest.mark.parametrize("failure", ["changed", "revoked", "changed_source", "invalid_grant"])
def test_broken_pair_recovery_never_creates_a_draft(tmp_path, failure):
    app, client, ds, snap = _wire(tmp_path)
    pair = _post(client, snap, "compare-masks").json()
    params = {}
    if failure == "changed":
        (tmp_path / "prediction.png").write_bytes(b"invalid")
    elif failure == "revoked":
        app._datasets.pop(ds["dataset_id"])
    elif failure == "invalid_grant":
        params["grant_id"] = "bad"
    else:
        Image.new("RGB", (12, 10), "red").save(tmp_path / "a.png")
    before = _digests(tmp_path)
    response = _post(client, snap, "revision-draft", comparison_id=pair["comparison_id"], **params)
    assert response.status_code in (400, 401, 409), response.text
    assert _digests(tmp_path) == before
    assert app.get_session(snap["protocol_session_id"]).core is None


def test_credential_cancellation_and_grant_revoked_mid_read(tmp_path, monkeypatch):
    app, client, ds, snap = _wire(tmp_path)
    sid = snap["protocol_session_id"]
    assert (
        _post(
            client, snap, "compare-masks", headers={"X-SegVision-Launch-Secret": "wrong"}
        ).status_code
        == 401
    )
    assert _post(client, snap, "compare-masks", output_root=str(tmp_path)).status_code == 400
    assert _post(client, snap, "compare-masks", grant_id="wrong").status_code == 401
    with pytest.raises(ProtocolError, match="取消"):
        app.compare_masks(sid, base_revision=0, cancelled=lambda: True)
    from segvision.adapters import mask_comparison

    original = mask_comparison._mask

    def revoke(*args):
        result = original(*args)
        app._datasets.pop(ds["dataset_id"], None)
        return result

    monkeypatch.setattr(mask_comparison, "_mask", revoke)
    assert _post(client, snap, "compare-masks").status_code == 401


def test_cancel_during_comparison_render_releases_partial_tokens(tmp_path, monkeypatch):
    app, _, _, snap = _wire(tmp_path)
    before = set(app.assets._items)
    render = app.assets.put_mask
    cancelled = False

    def cancel_after_render(*args, **kwargs):
        nonlocal cancelled
        token = render(*args, **kwargs)
        cancelled = True
        return token

    monkeypatch.setattr(app.assets, "put_mask", cancel_after_render)
    sid = snap["protocol_session_id"]
    with pytest.raises(ProtocolError, match="取消"):
        app.compare_masks(sid, base_revision=0, cancelled=lambda: cancelled)
    assert set(app.assets._items) == before
    assert app.get_session(sid).comparison is None


def test_repeated_comparisons_only_keep_the_current_result_until_close(tmp_path):
    app, _, _, snap = _wire(tmp_path)
    sid = snap["protocol_session_id"]
    before = set(app.assets._items)
    for _ in range(3):
        pair = app.compare_masks(sid, base_revision=0)
        assert set(app.assets._items) - before == {
            pair["metrics"]["fp_token"],
            pair["metrics"]["fn_token"],
            pair["prediction"]["mask_token"],
            pair["reference"]["mask_token"],
        }
    app.close(sid, request_id=_rid(), base_revision=0)
    assert not (set(app.assets._items) - before)


@pytest.mark.parametrize("outcome", ["accepted", "needs_review", "no_mask"])
def test_verified_saved_revision_roundtrip_and_immutable_parent(tmp_path, outcome):
    core, _ = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    root = tmp_path / "images"
    root.mkdir()
    Image.fromarray(core._image).save(root / "e2e-image.png")
    output = tmp_path / "published"
    if outcome == "accepted":
        committed = core.accept()
        AcceptedStore(output).save(committed, actor="scripted_test")
        expected = committed.full_image_mask
    else:
        review = core.needs_review("邊界不清", include_draft=outcome != "no_mask")
        ReviewStore(output).save_review(review, actor="scripted_test")
        expected = (
            reconstruct_full_mask(review.draft_mask, core.context)
            if review.draft_mask is not None
            else None
        )
    app = DesktopApplication(actor="scripted_test")
    ds = app.open_dataset(grant_id="grant", resolved_path=str(root))["dataset_id"]
    item = app.list_items(ds)["items"][0]["item_id"]

    def reopen():
        return app.create_session(
            dataset_id=ds, item_id=item, request_id=_rid(), output_root=str(output)
        )

    opened = reopen()
    saved = _digests(output)
    sid = opened["protocol_session_id"]
    if outcome != "accepted":
        assert opened["review_reason"] == "邊界不清"

    def fork(now, out=output):
        return app.revision_draft(now, request_id=_rid(), base_revision=0, output_root=str(out))

    with pytest.raises(ProtocolError):
        fork(sid, tmp_path / "other")
    if expected is None:
        assert not opened["controls"]["revision_draft"]
        with pytest.raises(ProtocolError):
            fork(sid)
        return
    assert opened["controls"]["revision_draft"]
    draft = fork(sid)
    assert np.array_equal(_mask(app, draft["assets"]["mask"]), expected)
    assert draft["draft"]["source"]["kind"] == outcome
    assert not draft["persist"].get("training_eligible")
    assert draft["workflow_state"] == "LOCAL_EDITING"
    with pytest.raises(ProtocolError):
        fork(sid)
    newer = reopen()
    assert newer["draft"]["state"] == "available"
    restored = app.draft_load(dataset_id=ds, item_id=item, session_id=newer["protocol_session_id"])[
        "snapshot"
    ]
    assert restored["draft"]["source"] == draft["draft"]["source"]
    assert np.array_equal(_mask(app, restored["assets"]["mask"]), expected)
    with pytest.raises(ProtocolError):
        app.accept(
            sid,
            request_id=_rid(),
            base_revision=draft["revision"],
            acknowledge_warnings=[],
            output_root=str(output),
        )
    assert _digests(output) == saved
    new_output = tmp_path / "new"
    result = app.accept(
        sid,
        request_id=_rid(),
        base_revision=draft["revision"],
        acknowledge_warnings=[w["code"] for w in draft["warnings"]],
        output_root=str(new_output),
    )
    assert result["persist"]["kind"] == "accepted"
    assert _digests(output) == saved


def test_repair_routes_strict_envelope_and_real_round_trip(tmp_path):
    app, client, _, snap = _wire(tmp_path)
    sid = snap["protocol_session_id"]
    sess = app.get_session(sid)
    from segvision.core.recipe import CVRecipe
    from segvision.gui.controller import AnnotationController, WorkflowState

    sess.core = app.engine.start(
        sess.image, "a", "Defect", [0, 0, 12, 10], CVRecipe.disabled("Defect")
    )
    pixels = np.zeros((10, 12), bool)
    pixels[1, 1] = pixels[2, 2] = True
    pixels[4:6, 6:8] = True
    sess.core.import_mask(pixels)
    sess.controller = AnnotationController(sess.core, actor="scripted_test")
    sess.controller.state = sess.workflow_state = WorkflowState.LOCAL_EDITING
    snap = app.snapshot(sid)
    assert snap["controls"]["local_repair"]
    issue = next(i for i in app.qa(sid)["issues"] if i["bbox"] == [1, 1, 2, 2])
    args = {
        "issue_id": issue["issue_id"],
        "candidate_id": snap["selected_candidate_id"],
        "action": issue["action"],
    }

    def post(verb, **kw):
        return client.post(
            f"/v1/sessions/{sid}/{verb}",
            headers=_headers(),
            json=dict({"request_id": _rid(), "base_revision": snap["revision"]}, **kw),
        )

    for bad in [
        {"path": "a.png"},
        {"clip_rect": [0, True, 3, 4]},
        {"base_revision": False},
        {"candidate_id": {}},
    ]:
        assert post("repair-preview", **{**args, **bad}).status_code == 400
    response = post("repair-preview", **args)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["pixels"] == 1 and _mask(app, preview["difference_preview"])[1, 1]
    body = {"preview_id": preview["preview_id"], "request_id": _rid()}
    applied = post("repair-apply", **body)
    assert applied.status_code == 200, applied.text
    assert post("repair-apply", **body).json() == applied.json()
    expected = pixels.copy()
    expected[1, 1] = False
    assert np.array_equal(_mask(app, applied.json()["assets"]["mask"]), expected)


def test_revision_stage_failure_does_not_mutate_open_session(tmp_path, monkeypatch):
    app, client, _, snap = _wire(tmp_path)
    sid = snap["protocol_session_id"]
    pair = _post(client, snap, "compare-masks").json()
    before = _digests(tmp_path)
    with monkeypatch.context() as m:

        def fail(*args, **kwargs):
            raise OSError("test")

        m.setattr(app._draft_store(app.get_session(sid)), "save", fail)
        result = _post(client, snap, "revision-draft", comparison_id=pair["comparison_id"])
        assert result.status_code == 400 and result.json()["code"] == "validation_failed"
    assert app.get_session(sid).core is None
    assert before == _digests(tmp_path)
    assert (
        _post(client, snap, "revision-draft", comparison_id=pair["comparison_id"]).status_code
        == 200
    )


def test_changed_revision_source_is_rejected_by_checkpoint(tmp_path):
    app, client, ds, snap = _wire(tmp_path)
    pair = _post(client, snap, "compare-masks").json()
    draft = _post(client, snap, "revision-draft", comparison_id=pair["comparison_id"])
    assert draft.status_code == 200
    sidecar = next((tmp_path / "drafts").rglob("*.json"))
    record = json.loads(sidecar.read_text())
    record["revision_source"]["version"] = "unrelated"
    sidecar.write_text(json.dumps(record))
    kwargs = {"dataset_id": ds["dataset_id"], "item_id": snap["item_id"]}
    other = app.create_session(request_id=_rid(), **kwargs)
    with pytest.raises(ProtocolError, match="來源"):
        app.draft_load(**kwargs, session_id=other["protocol_session_id"])
    assert app.get_session(other["protocol_session_id"]).core is None


def test_dirty_unrelated_session_blocks_second_fork(tmp_path):
    app, client, ds, snap = _wire(tmp_path)
    other = app.create_session(
        dataset_id=ds["dataset_id"], item_id=snap["item_id"], request_id=_rid()
    )
    app.get_session(other["protocol_session_id"]).persist["draft"] = {
        "state": "failed",
        "dirty": True,
    }
    pair = _post(client, snap, "compare-masks").json()
    before = _digests(tmp_path)
    response = _post(client, snap, "revision-draft", comparison_id=pair["comparison_id"])
    assert response.status_code == 409
    assert _digests(tmp_path) == before


def test_higher_sequence_invalidates_old_comparison_even_on_failure(tmp_path):
    _, client, _, snap = _wire(tmp_path)
    pair = _post(client, snap, "compare-masks").json()
    manifest = tmp_path / "mask-pairs.json"
    original = manifest.read_bytes()
    manifest.write_bytes(b"invalid")
    assert _post(client, snap, "compare-masks").status_code == 400
    manifest.write_bytes(original)
    old = _post(client, snap, "revision-draft", comparison_id=pair["comparison_id"])
    assert old.status_code == 409
