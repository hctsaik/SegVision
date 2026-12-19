"""Direct local preview/apply lifecycle, grant and attribution checks."""

from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from segvision.application.errors import ProtocolError
from segvision.application.local_edits import dispatch
from segvision.gui.controller import WorkflowState
from tests.unit.test_workbench_repair import _app, _fragments, _pixels, _roundtrip


def preview(sess, **params):
    return {
        "op": "preview",
        "candidate_id": sess.core.selected_candidate.candidate_id,
        "base_revision": sess.core.revision,
    } | params


def apply_plan(plan, request_id="apply"):
    return {
        "op": "apply",
        "request_id": request_id,
        "preview_id": plan["preview_id"],
        "base_revision": plan["base_revision"],
    }


def test_preview_commit_one_step_and_durable_signed_pixels(tmp_path):
    app, sid, sess = _app(tmp_path, _fragments())
    old = sess.core
    before = old.full_image_mask()
    body = preview(sess, action="remove_fragment", amount=2)
    pre = dispatch(app, sid, body)
    assert pre["added"] == 0 and pre["removed"] == 2 and len(pre["changes"]) == 2
    assert not _pixels(app, pre["add_token"]).any()
    expected = before.copy()
    expected[1, 1] = expected[2, 2] = False
    np.testing.assert_array_equal(_pixels(app, pre["remove_token"]), expected ^ before)
    assert not list(Path(tmp_path).glob("**/*.json"))
    assert sess.core is old
    ledger = list(app.backend.ledger)
    result = dispatch(app, sid, apply_plan(pre))
    assert result["draft"]["state"] == "saved"
    assert sess.workflow_state == WorkflowState.LOCAL_EDITING
    assert dispatch(app, sid, apply_plan(pre)) == result
    assert app.backend.ledger == ledger
    np.testing.assert_array_equal(sess.core.full_image_mask(), expected)
    np.testing.assert_array_equal(_roundtrip(sess.core).full_image_mask(), expected)
    for token in ("add_token", "remove_token"):
        with pytest.raises(ProtocolError):
            app.assets.get(pre[token])
    with pytest.raises(ProtocolError):
        dispatch(app, sid, {**apply_plan(pre), "preview_id": "another"})
    assert sess.core.undo()
    np.testing.assert_array_equal(sess.core.full_image_mask(), before)


@pytest.mark.parametrize(
    "case", ["cancel", "stale", "grant", "source", "expired", "save", "wrong_session", "new"]
)
def test_invalidations_and_rejected_save_preserve_old_result(case, tmp_path, monkeypatch):
    app, sid, sess = _app(tmp_path, _fragments())
    old = sess.core
    pre = dispatch(
        app,
        sid,
        preview(sess, action="add", scope="lasso", points=[[3, 3], [5, 3], [5, 6], [3, 6]]),
    )
    body = apply_plan(pre)
    if case == "cancel":
        dispatch(
            app,
            sid,
            {"op": "cancel", "base_revision": old.revision, "preview_id": pre["preview_id"]},
        )
    elif case == "stale":
        old.edit("brush", points=[(9, 7)])
    elif case == "grant":
        app._dataset_grants.clear()
    elif case == "source":
        Image.new("RGB", (12, 10), "yellow").save(tmp_path / "sample.png")
    elif case == "expired":
        monkeypatch.setattr("segvision.application.local_edits.time.monotonic", lambda: 1e50)
    elif case == "save":

        def fail(**kwargs):
            raise OSError("simulated save failure")

        monkeypatch.setattr(app._draft_store(sess), "save", fail)
    elif case == "wrong_session":
        sid = "other"
    elif case == "new":
        dispatch(app, sid, preview(sess, action="remove_fragment", amount=2))
    before = old.full_image_mask()
    with pytest.raises(ProtocolError):
        dispatch(app, sid, body)
    assert sess.core is old and not list(tmp_path.glob("**/*.json"))
    np.testing.assert_array_equal(before, old.full_image_mask())


@pytest.mark.parametrize(
    "params",
    [
        {"action": "grow", "amount": True},
        {"action": "grow", "amount": 1, "text": "free"},
        {"action": "grow", "amount": 2, "scope": "all"},
        {"action": "add", "scope": "full"},
        {"action": "grow", "amount": 3, "clip_rect": [False, 0, 2, 2]},
        {"action": "grow", "amount": 2, "base_revision": True},
        {"action": "save"},
        {"action": ["add"]},
        {"action": "keep_largest", "scope": "full", "keep_index": 0.0},
    ],
)
def test_reject_unknown_or_malformed_values(tmp_path, params):
    app, sid, sess = _app(tmp_path, _fragments())
    with pytest.raises(ProtocolError):
        dispatch(app, sid, preview(sess, **params))
    assert not sess.core.operation_history


def test_v1_export_projects_both_polarities_without_splitting_edit_history():
    from segvision.adapters.png_sidecar import _accepted_operations

    smooth = {"action": "smooth", "added": 3, "removed": 1, "selection_sha256": "a" * 64}
    qa = {"action": "remove_fragment", "target": False, "pixels": 11}
    ops = [
        {"sequence": 1, "kind": "local_repair", "parameters": smooth},
        {"sequence": 2, "kind": "local_repair", "parameters": qa},
        {"sequence": 3, "kind": "grow", "parameters": {}},
    ]
    writes = _accepted_operations(ops)
    assert [op["sequence"] for op in writes] == [1, 2, 3, 4]
    assert [op["kind"] for op in writes] == ["brush", "erase", "erase", "grow"]
    assert [op["parameters"]["pixels"] for op in writes[:3]] == [3, 1, 11]
    assert [op["parameters"]["source_sequence"] for op in writes[:3]] == [1, 1, 2]
    assert all(op["parameters"]["selection_sha256"] == "a" * 64 for op in writes[:2])
    assert len(ops) == 3 and "source_sequence" not in smooth and ops[-1]["sequence"] == 3


def test_failure_publishing_draft_preserves_previous_pair_and_allows_retry(tmp_path, monkeypatch):
    import os

    app, sid, sess = _app(tmp_path, _fragments())
    app._autosave(sess, {})
    store = app._draft_store(sess)
    identity = {"dataset_id": sess.dataset_id, "item_id": sess.item.item_id}
    original = store.load(**identity)
    original_files = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    pre = dispatch(app, sid, preview(sess, action="remove_fragment", amount=2))
    before = sess.core.full_image_mask()
    replace = os.replace

    def fail_json(src, dest):
        if Path(dest).suffix == ".json":
            raise OSError("simulated commit marker failure")
        return replace(src, dest)

    with monkeypatch.context() as patch:
        patch.setattr("segvision.adapters.drafts.os.replace", fail_json)
        with pytest.raises(ProtocolError, match="草稿未能寫入"):
            dispatch(app, sid, apply_plan(pre))
    assert store.load(**identity) == original
    assert sess.persist["draft"]["state"] == "failed" and sess.persist["draft"]["dirty"]
    assert not sess.core.operation_history
    np.testing.assert_array_equal(sess.core.full_image_mask(), before)
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == original_files
    retried = dispatch(app, sid, apply_plan(pre))
    assert retried["draft"]["state"] == "saved"
    assert len(sess.core.operation_history) == 1
    assert store.load(**identity)["draft_id"] != original["draft_id"]
    assert sess.workflow_state == WorkflowState.LOCAL_EDITING


def test_revocation_invalidates_difference_tokens_before_another_mutation(tmp_path):
    app, sid, sess = _app(tmp_path, _fragments())
    pre = dispatch(app, sid, preview(sess, action="remove_fragment", amount=2))
    app._dataset_grants.clear()
    for field in ["add_token", "remove_token"]:
        with pytest.raises(ProtocolError):
            app.assets.get(pre[field])
