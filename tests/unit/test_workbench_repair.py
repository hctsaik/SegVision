"""Pixel-level regression checks for the protected edit and repair workflows."""

from io import BytesIO

import numpy as np
import pytest
from PIL import Image

from segvision.adapters import AcceptedStore, ReviewStore
from segvision.application.errors import ProtocolError
from segvision.application.qa import analyze_mask
from segvision.application.service import DesktopApplication
from segvision.core.api import SegVisionEngine
from segvision.core.draft_checkpoint import dump_checkpoint, restore_checkpoint
from segvision.core.geometry import reconstruct_full_mask
from segvision.core.mask_ops import connected_component
from segvision.gui.controller import AnnotationController, WorkflowState
from segvision.providers.fake import FakeBackend, FakeDecode
from tests.e2e.helpers import make_session


def _roundtrip(core):
    data = dump_checkpoint(core, workflow="LOCAL_EDITING", acknowledged=[], brush_mode=False)
    return restore_checkpoint(
        core.engine, core._image, core.image_id, core.class_id, data, core.full_image_mask()
    )[0]


def test_alternating_prompts_preserve_unchanged_touch_and_erasure_after_undo_redo_and_reload():
    core, backend = make_session(count=1)
    original = core.select(core.propose().candidates[0].candidate_id)
    initial = backend.encode_calls, backend.decode_calls
    core.edit("brush", points=[(17, 17), (7, 7)])
    core.edit("erase", points=[(6, 6), (19, 19)])
    model = original.mask.copy()
    model[7, 7] = False
    model[19, 19] = True
    model[15, 15] = True
    backend.refine_result = FakeDecode((model,))
    x, y, *_ = core.context.crop_rect_full
    expected = model.copy()
    expected[7, 7] = expected[17, 17] = True
    expected[6, 6] = expected[19, 19] = False
    refined = core.refine(core.selected_candidate.candidate_id, (x + 15, y + 15), 1)
    np.testing.assert_array_equal(refined.mask, expected)
    model[16, 16] = expected[16, 16] = True
    refined = core.refine(refined.candidate_id, (x + 18, y + 18), 0)
    np.testing.assert_array_equal(refined.mask, expected)
    assert (backend.encode_calls, backend.decode_calls) == (initial[0], initial[1] + 2)
    assert not core.undo().mask[16, 16]
    np.testing.assert_array_equal(core.redo().mask, expected)
    restored = _roundtrip(core)
    np.testing.assert_array_equal(restored.composited_mask, expected)
    np.testing.assert_array_equal(restored._manual_override_mask, core._manual_override_mask)
    np.testing.assert_array_equal(restored._manual_override_values, core._manual_override_values)


@pytest.mark.parametrize("edge,boundary", [("top", 0), ("left", 0), ("right", 50), ("bottom", 40)])
def test_extend_rebases_both_override_layers_without_model_calls(edge, boundary):
    core, backend = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    core.edit("brush", points=[(17, 17)])
    core.edit("erase", points=[(6, 6)])
    core.lock_component((core.context.crop_rect_full[0] + 17, core.context.crop_rect_full[1] + 17))
    before = core.context
    layers = [
        reconstruct_full_mask(arr, before)
        for arr in (core._manual_override_mask, core._manual_override_values, core.composited_mask)
    ]
    ledger = list(backend.ledger)
    candidate = core.extend_edit_edge(edge, boundary)
    assert core.context.user_roi_full == before.user_roi_full
    assert not candidate.can_refine and core._encoded is None
    assert core.locked_foreground_full.sum() == 1
    for arr, expected in zip(
        (core._manual_override_mask, core._manual_override_values, core.composited_mask),
        layers,
        strict=True,
    ):
        np.testing.assert_array_equal(reconstruct_full_mask(arr, core.context), expected)
    assert core.undo().can_refine and core.context == before
    assert not core.redo().can_refine
    assert ledger == backend.ledger
    restored = _roundtrip(core)
    assert restored.context == core.context and restored._encoded is None
    np.testing.assert_array_equal(restored._manual_override_mask, core._manual_override_mask)


def _fragments():
    mask = np.zeros((10, 12), bool)
    mask[1, 1] = mask[2, 2] = True
    mask[4:6, 6:8] = True
    return mask


def _holes():
    mask = np.zeros((10, 12), bool)
    mask[1:9, 1:11] = True
    mask[3, 3] = mask[4, 7] = False
    mask[1:4, 5] = False
    return mask


def _app(tmp_path, mask=None, reference=None):
    tmp_path.mkdir(exist_ok=True)
    source = tmp_path / "sample.png"
    Image.new("RGB", (12, 10), "red").save(source)
    app = DesktopApplication(actor="scripted_test")
    did = app.open_dataset(grant_id="source", resolved_path=str(tmp_path))["dataset_id"]
    iid = app.list_items(did)["items"][0]["item_id"]
    sid = app.create_session(dataset_id=did, item_id=iid, request_id="create")[
        "protocol_session_id"
    ]
    sess = app.get_session(sid)
    if mask is not None:
        masks = (mask,) if reference is None else (mask, reference)
        app.backend = FakeBackend(initial=FakeDecode(masks))
        app.engine = SegVisionEngine(app.backend)
        core = app.engine.start(sess.image, sess.item.image_id, sess.class_id, (0, 0, 12, 10))
        core.select(core.propose().candidates[0].candidate_id)
        sess.core = core
        sess.controller = AnnotationController(core, actor=app.actor)
        sess.workflow_state = sess.controller.state = WorkflowState.PROPOSAL_READY
    return app, sid, sess


def _issue(app, sid, code, bbox):
    return next(
        item for item in app.qa(sid)["issues"] if item["code"] == code and item["bbox"] == bbox
    )


def _preview(app, sid, issue, **kwargs):
    core = app.get_session(sid).core
    return app.repair_preview(
        sid,
        base_revision=core.revision,
        candidate_id=core.selected_candidate.candidate_id,
        issue_id=issue["issue_id"],
        action=issue["action"],
        reference_id=issue.get("reference_id"),
        **kwargs,
    )


def _apply(app, sid, preview, request="apply"):
    return app.repair_apply(
        sid,
        base_revision=preview["base_revision"],
        preview_id=preview["preview_id"],
        request_id=request,
    )


def _pixels(app, token):
    with Image.open(BytesIO(app.assets.get(token).body)) as image:
        return np.asarray(image) > 0


def test_sidecar_presence_is_optional_and_cannot_follow_symlink(tmp_path):
    app, sid, sess = _app(tmp_path / "dataset")
    path = sess.item.path.with_suffix(".json")
    elsewhere = tmp_path / "sample.json"
    elsewhere.write_text("{}")
    assert "has_labelme_sidecar" not in app.snapshot(sid)["persist"]
    path.symlink_to(elsewhere)
    assert "has_labelme_sidecar" not in app.snapshot(sid)["persist"]
    path.unlink()
    path.write_text("{}")
    assert app.snapshot(sid)["persist"]["has_labelme_sidecar"] is True


@pytest.mark.parametrize("kind", ["accepted", "needs_review", "no_draft"])
def test_saved_mask_qa_is_read_only_and_grant_scoped(tmp_path, kind):
    app, _, sess = _app(tmp_path / "dataset", _fragments())
    output = tmp_path / "output"
    if kind == "accepted":
        AcceptedStore(output).save(sess.core.accept(acceptance_actor=app.actor))
    else:
        ReviewStore(output).save_review(
            sess.core.needs_review("test", include_draft=kind != "no_draft")
        )

    def open_saved(root):
        return app.create_session(
            dataset_id=sess.dataset_id,
            item_id=sess.item.item_id,
            request_id=str(root),
            output_root=root,
        )["protocol_session_id"]

    saved = open_saved(str(output))
    before = {p: p.read_bytes() for p in output.rglob("*") if p.is_file()}
    ledger = list(app.backend.ledger)
    report = app.qa(saved)
    assert report["has_mask"] == (kind != "no_draft")
    assert report["issues"] == ([] if kind == "no_draft" else analyze_mask(_fragments())["issues"])
    assert not app.qa(open_saved(None))["has_mask"]
    assert not app.get_session(saved).persist
    assert before == {p: p.read_bytes() for p in output.rglob("*") if p.is_file()}
    assert ledger == app.backend.ledger


def test_no_mask_is_distinct_from_empty_mask(tmp_path):
    app, sid, _ = _app(tmp_path)
    result = app.qa(sid)
    assert not result["has_mask"] and result["issues"] == []
    app.begin_manual_empty(sid, request_id="manual", base_revision=0, roi_xyxy=[0, 0, 12, 10])
    result = app.qa(sid)
    assert result["has_mask"] and result["issues"][0]["code"] == "EMPTY_MASK"


def test_qa_and_accept_share_cross_crop_locks():
    core, _ = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    core.lock_component((13, 11))
    core.next_region()
    core.update_roi((33, 21, 46, 32))
    core.begin_manual_empty()
    core.edit("brush", points=[(4, 4)])
    full = core.full_image_mask()
    assert full.sum() == 50 and full[11, 13]
    np.testing.assert_array_equal(
        full, core.accept(acceptance_actor="scripted_test").full_image_mask
    )


def test_fragment_preview_is_read_only_and_apply_is_one_step_replayable(tmp_path):
    mask = _fragments()
    app, sid, sess = _app(tmp_path, mask)
    ledger = list(app.backend.ledger)
    issues = [i for i in app.qa(sid)["issues"] if i["code"] == "TINY_COMPONENT"]
    assert len(issues) == 2 and connected_component(mask, (1, 1)).sum() == 2
    assert issues[0]["issue_id"] != issues[1]["issue_id"]
    assert issues == [i for i in app.qa(sid)["issues"] if i["code"] == "TINY_COMPONENT"]
    preview = _preview(app, sid, issues[0])
    assert not sess.core.can_undo and not sess.persist and preview["pixels"] == 1
    expected = mask.copy()
    expected[1, 1] = False
    np.testing.assert_array_equal(_pixels(app, preview["difference_preview"]), mask ^ expected)
    snapshot = _apply(app, sid, preview)
    assert _apply(app, sid, preview) == snapshot
    assert snapshot["history"]["past_depth"] == 1
    assert snapshot["draft"]["state"] == "saved"
    np.testing.assert_array_equal(sess.core.composited_mask, expected)
    np.testing.assert_array_equal(sess.core.undo().mask, mask)
    np.testing.assert_array_equal(sess.core.redo().mask, expected)
    assert ledger == app.backend.ledger
    restored = _roundtrip(sess.core)
    assert restored._manual_override_mask[1, 1] and not restored._manual_override_values[1, 1]
    assert restored.operation_history[-1]["parameters"]["issue_id"] == issues[0]["issue_id"]
    np.testing.assert_array_equal(restored.composited_mask, expected)


def test_only_one_enclosed_hole_is_filled(tmp_path):
    mask = _holes()
    app, sid, sess = _app(tmp_path, mask)
    holes = [i for i in app.qa(sid)["issues"] if i["code"] == "ENCLOSED_HOLE"]
    assert len(holes) == 2
    preview = _preview(app, sid, holes[0])
    _apply(app, sid, preview)
    expected = mask.copy()
    expected[3, 3] = True
    np.testing.assert_array_equal(sess.core.composited_mask, expected)


@pytest.mark.parametrize("protected", ["manual", "lock", "clip", "prompt"])
def test_repair_is_atomic_on_protected_pixels(tmp_path, protected):
    app, sid, sess = _app(tmp_path, _holes())
    core = sess.core
    if protected == "manual":
        core.edit("erase", points=[(3, 3)])
    elif protected == "lock":
        lock = np.zeros((10, 12), bool)
        lock[3, 3] = True
        core.lock_region(lock, 0)
    elif protected == "prompt":
        app.backend.refine_result = FakeDecode((_holes(),))
        core.refine(core.selected_candidate.candidate_id, (3, 3), 0)
    issue = _issue(app, sid, "ENCLOSED_HOLE", [3, 3, 4, 4])
    before = core.operation_history, core.selected_candidate.candidate_id
    with pytest.raises(ProtocolError, match="手修|鎖定|範圍|提示"):
        _preview(app, sid, issue, clip_rect=[4, 4, 11, 9] if protected == "clip" else None)
    assert before == (core.operation_history, core.selected_candidate.candidate_id)
    np.testing.assert_array_equal(core.composited_mask, _holes())


def test_reference_addition_is_one_direction_one_component(tmp_path):
    mask = np.zeros((10, 12), bool)
    mask[2:6, 3:8] = True
    ref = mask.copy()
    ref[6:8, 3:5] = ref[2, 9] = True
    ref[2, 7] = False
    app, sid, sess = _app(tmp_path, mask, ref)
    issue = _issue(app, sid, "CANDIDATE_ADD", [3, 6, 5, 8])
    _issue(app, sid, "CANDIDATE_REMOVE", [7, 2, 8, 3])
    with pytest.raises(ProtocolError):
        _preview(app, sid, issue, clip_rect=[3, 6, 4, 8])
    preview = _preview(app, sid, issue)
    assert preview["pixels"] == 4
    _apply(app, sid, preview)
    expected = mask.copy()
    expected[6:8, 3:5] = True
    np.testing.assert_array_equal(sess.core.composited_mask, expected)
    assert sess.core.selected_candidate.can_refine


def test_stale_preview_rejected_even_after_same_revision_undo(tmp_path):
    app, sid, sess = _app(tmp_path, _fragments())
    preview = _preview(app, sid, _issue(app, sid, "TINY_COMPONENT", [1, 1, 2, 2]))
    app.edit(sid, request_id="edit", base_revision=1, operation="brush", points=[[5, 5]], radius=0)
    app.undo(sid, request_id="undo", base_revision=1)
    with pytest.raises(ProtocolError):
        _apply(app, sid, preview)
    assert sess.core.can_redo and not sess.core.can_undo


def test_wrong_session_expiry_and_io_failure_do_not_mutate_history(tmp_path, monkeypatch):
    app, sid, sess = _app(tmp_path, _fragments())
    issue = _issue(app, sid, "TINY_COMPONENT", [1, 1, 2, 2])
    preview = _preview(app, sid, issue)
    other = app.create_session(
        dataset_id=sess.dataset_id, item_id=sess.item.item_id, request_id="other"
    )["protocol_session_id"]
    with pytest.raises(ProtocolError):
        _apply(app, other, preview)
    with monkeypatch.context() as patch:
        patch.setattr("segvision.application.service.time.monotonic", lambda: 1e20)
        with pytest.raises(ProtocolError):
            _apply(app, sid, preview)
    preview = _preview(app, sid, issue)
    with monkeypatch.context() as patch:
        patch.setattr(
            app._draft_store(sess), "save", lambda **kwargs: (_ for _ in ()).throw(OSError("disk"))
        )
        with pytest.raises(ProtocolError):
            _apply(app, sid, preview)
    assert not sess.core.can_undo and not sess.persist
    np.testing.assert_array_equal(sess.core.composited_mask, _fragments())
    assert _apply(app, sid, preview)["draft"]["state"] == "saved"


def test_cleanup_preview_counts_xor_and_preserves_original(tmp_path):
    app, sid, _ = _app(tmp_path, _holes())
    preview = app.labelme_preview(sid)
    assets = preview["assets"]
    before = _pixels(app, assets["original_preview"])
    after = _pixels(app, assets["polygon_preview"])
    np.testing.assert_array_equal(before, _holes())
    np.testing.assert_array_equal(before ^ after, _pixels(app, assets["difference_preview"]))
    assert preview["changed_pixels"] == int((before ^ after).sum())
    assert preview["cleanup_id"] == app.labelme_preview(sid)["cleanup_id"]


@pytest.mark.parametrize("operation", ["add", "move", "delete"])
def test_late_decode_cannot_overwrite_same_revision_manual_edit(monkeypatch, operation):
    from segvision.core.errors import StaleRevision

    core, backend = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    core.refine(core.selected_candidate.candidate_id, (15, 15), 1)
    prompts = core.prompt_points
    before = core.composited_mask.copy()
    actual_decode = backend.decode

    def late(*args, **kwargs):
        decoded = actual_decode(*args, **kwargs)
        core.edit("brush", points=[(24, 24)])
        return decoded

    monkeypatch.setattr(backend, "decode", late)
    with pytest.raises(StaleRevision):
        if operation == "add":
            core.refine(core.selected_candidate.candidate_id, (16, 15), 1)
        elif operation == "move":
            core.update_prompt(prompts[0].point_id, (16, 15))
        else:
            core.delete_prompt(prompts[0].point_id)
    before[24, 24] = True
    np.testing.assert_array_equal(core.composited_mask, before)
    assert core.prompt_points == prompts
    core.undo()
    assert core.prompt_points == prompts
    assert not core.composited_mask[24, 24]


def test_nonzero_crop_repair_maps_source_pixels_once(tmp_path):
    app, sid, sess = _app(tmp_path)
    mask = np.zeros((10, 12), bool)
    mask[4, 6] = True
    mask[5:7, 7:9] = True
    app.begin_manual_empty(sid, request_id="manual", base_revision=0, roi_xyxy=[5, 3, 9, 7])
    sess.core.import_mask(mask)
    assert sess.core.context.crop_rect_full[:2] == (4, 2)
    issue = _issue(app, sid, "TINY_COMPONENT", [6, 4, 7, 5])
    preview = _preview(app, sid, issue, clip_rect=[6, 4, 7, 5])
    _apply(app, sid, preview)
    mask[4, 6] = False
    np.testing.assert_array_equal(sess.core.full_image_mask(), mask)
    assert sess.core._manual_override_mask[2, 2]


def test_repair_rejects_wrong_reference_action_and_reused_request(tmp_path):
    app, sid, sess = _app(tmp_path, _fragments())
    issue = _issue(app, sid, "TINY_COMPONENT", [1, 1, 2, 2])
    for forged in (
        {**issue, "reference_id": "other"},
        {**issue, "action": "fill_hole"},
        {**issue, "issue_id": "other"},
    ):
        with pytest.raises(ProtocolError):
            _preview(app, sid, forged)
    preview = _preview(app, sid, issue)
    newer = _preview(app, sid, issue)
    with pytest.raises(ProtocolError):
        _apply(app, sid, preview)
    _apply(app, sid, newer)
    with pytest.raises(ProtocolError):
        _apply(app, sid, preview)
    with pytest.raises(ProtocolError):
        _apply(app, sid, newer, "different-request")
    assert len(sess.core.operation_history) == 1


def test_exact_four_connected_runs_match_bfs_for_irregular_masks():
    from collections import deque

    from segvision.core.mask_ops import components4

    rng = np.random.default_rng(100)
    for shape in [(1, 1), (10, 12), (31, 26)]:
        for probability in [0.0, 0.2, 0.5, 0.9, 1.0]:
            mask = rng.random(shape) < probability
            expected = []
            unseen = set(zip(*np.nonzero(mask), strict=True))
            while unseen:
                first = unseen.pop()
                seen = {first}
                queue = deque([first])
                while queue:
                    y, x = queue.popleft()
                    for point in [(y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)]:
                        if point in unseen:
                            unseen.remove(point)
                            seen.add(point)
                            queue.append(point)
                expected.append(frozenset(seen))
            actual = [
                frozenset((y, x) for y, a, b in runs for x in range(a, b))
                for runs in components4(mask)
            ]
            assert set(actual) == set(expected)


def test_each_repair_is_bound_to_current_grant(tmp_path):
    app, sid, sess = _app(tmp_path, _fragments())
    issue = _issue(app, sid, "TINY_COMPONENT", [1, 1, 2, 2])
    preview = _preview(app, sid, issue)
    app.open_dataset(grant_id="new-grant", resolved_path=str(tmp_path))
    for operation in (
        lambda: _apply(app, sid, preview),
        lambda: _preview(app, sid, issue),
        lambda: app.qa(sid),
        lambda: app.labelme_preview(sid),
    ):
        with pytest.raises(ProtocolError) as exc:
            operation()
        assert exc.value.code == "unauthorized"
    assert not sess.core.can_undo and not list(tmp_path.rglob("*.json"))


def test_short_lived_repair_assets_are_not_retained_until_session_exit(tmp_path, monkeypatch):
    app, sid, _ = _app(tmp_path, _fragments())
    issue = _issue(app, sid, "TINY_COMPONENT", [1, 1, 2, 2])
    first = _preview(app, sid, issue)["difference_preview"]
    second = _preview(app, sid, issue)["difference_preview"]
    with pytest.raises(ProtocolError):
        app.assets.get(first)
    asset = app.assets.get(second)
    with monkeypatch.context() as patch:
        patch.setattr("segvision.application.assets.time.time", lambda: asset.expires_at + 1)
        app.assets.put_mask(_fragments(), session_id=sid, revision=1)
        assert second not in app.assets._items


def test_labelme_equal_area_can_still_change_two_pixels(tmp_path):
    mask = np.zeros((10, 12), bool)
    mask[3:8, 4:9] = True
    mask[5, 6] = False
    mask[0, 0] = True
    app, sid, _ = _app(tmp_path, mask)
    result = app.labelme_preview(sid)
    assert result["area_delta_fraction"] == 0 and result["changed_pixels"] == 2
    changed = _pixels(app, result["assets"]["difference_preview"])
    assert changed[5, 6] and changed[0, 0]


@pytest.mark.parametrize("area,blocking", [(51, False), (50, False), (49, True)])
def test_labelme_exact_two_percent_boundary(area, blocking):
    mask = np.zeros((10, 12), bool)
    mask[2:7, 1:11] = True
    mask[5, 4] = False
    for x in range(area - 49):
        mask[7, x + 1] = True
    cleaned = mask.copy()
    cleaned[5, 4] = True
    report = analyze_mask(mask, polygon_mask=cleaned)
    assert report["blocking"] == blocking
    assert any(i["code"] == "LABELME_AREA_DELTA" for i in report["issues"]) == blocking


def test_checkpoint_rejects_invalid_class_tags_and_missing_working_mask():
    import hashlib
    import json

    from segvision.core.errors import PersistenceError

    core, _ = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    for field in ("enum", "object", "working_mask"):
        data = dump_checkpoint(core, workflow="PROPOSAL_READY", acknowledged=[], brush_mode=False)
        current = data["state"]["items"]["current"]["items"]
        if field == "working_mask":
            current["working_mask"] = None
        else:
            first = next(iter(current["candidates"]["items"].values()))
            target = (
                first if field == "object" else first["fields"]["provenance"]["fields"]["source"]
            )
            assert target["type"] == field
            target["class"] = ["bad-tag"]
        raw = json.dumps(data["state"], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        data["sha256"] = hashlib.sha256(raw.encode()).hexdigest()
        with pytest.raises(PersistenceError, match="unknown checkpoint|no working mask"):
            restore_checkpoint(
                core.engine, core._image, core.image_id, core.class_id, data, core.full_image_mask()
            )


@pytest.mark.parametrize("undo", [False, True])
def test_extended_crop_releases_retired_state_exactly_once_on_roi_change(undo):
    core, backend = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    core.extend_edit_edge("top", 0)
    if undo:
        core.undo()
    core.update_roi((20, 10, 32, 23))
    assert not core.can_redo
    core.close()
    assert sum(x["op"] == "release" for x in backend.ledger) == 1


def test_export_fill_holes_and_local_qa_have_identical_four_connected_interiors():
    from segvision.application.qa import repair_regions
    from segvision.core.mask_ops import fill_holes

    rng = np.random.default_rng(741)
    for probability in [0.0, 0.1, 0.5, 0.9, 1.0]:
        mask = rng.random((18, 32)) < probability
        exterior = np.zeros_like(mask)
        exterior[[0, -1], :] = True
        exterior[:, [0, -1]] = True
        exterior &= ~mask
        while True:
            before = exterior.copy()
            exterior[1:] |= before[:-1]
            exterior[:-1] |= before[1:]
            exterior[:, 1:] |= before[:, :-1]
            exterior[:, :-1] |= before[:, 1:]
            exterior &= ~mask
            if np.array_equal(before, exterior):
                break
        np.testing.assert_array_equal(fill_holes(mask), ~exterior)
        local = mask.copy()
        for issue in repair_regions(mask)[1]:
            if issue.code == "ENCLOSED_HOLE":
                local[issue.selection(mask.shape)] = True
        np.testing.assert_array_equal(local, ~exterior)


def test_reselect_after_manual_refinement_keeps_protection_and_prompts():
    core, backend = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    manual = core.edit("brush", points=[(17, 17)])
    refined = core.refine(manual.candidate_id, (15, 15))
    prompts = core.prompt_points
    core.clear_selection()
    core.select(refined.candidate_id)
    assert core.prompt_points == prompts and core._manual_override_mask[17, 17]
    before = backend.decode_calls
    next_mask = core.refine(refined.candidate_id, (22, 22), 0)
    assert next_mask.mask[17, 17]
    assert backend.decode_calls == before + 1


def test_cv_direct_can_be_saved_and_reopened_as_an_editable_draft_without_encoding():
    from segvision.core.errors import UnsupportedOperation
    from segvision.core.recipe import CVRecipe

    recipe = CVRecipe("direct", "part", enabled=True, threshold_low=200, threshold_high=255)
    core, backend = make_session(count=1, recipe=recipe)
    candidate = core.select(core.propose().candidates[0].candidate_id)
    np.testing.assert_array_equal(core.composited_mask, candidate.mask)
    restored = _roundtrip(core)
    with pytest.raises(UnsupportedOperation):
        restored.refine(candidate.candidate_id, (15, 15))
    edited = restored.edit("brush", points=[(1, 1)])
    assert edited.mask[1, 1]
    assert (backend.encode_calls, backend.decode_calls) == (0, 0)


def test_invalid_edit_geometry_keeps_redo_and_previous_checkpoint():
    from segvision.core.errors import InvalidRoi

    core, backend = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    core.edit("brush", points=[(20, 20)])
    core.undo()
    before = list(backend.ledger)
    with pytest.raises(InvalidRoi):
        core.edit("erase", points=[(6, 6)], clip_rect=[0, 0, 1000, 1000])
    assert core.can_redo and not core.can_undo
    assert core.redo().mask[20, 20]
    assert backend.ledger == before


def test_reference_comparison_sees_the_same_locked_pixels_as_both_preview_panes(tmp_path):
    mask = _fragments()
    reference = mask.copy()
    reference[1, 1] = False
    reference[3, 5] = True
    reference[7, 9] = True
    app, sid, session = _app(tmp_path, mask, reference)
    core = session.core
    for y, x, label in [(1, 1, 1), (3, 5, 0)]:
        protected = np.zeros_like(mask)
        protected[y, x] = True
        core.lock_region(protected, label)
    core.next_region()
    core.update_roi((0, 0, 12, 10))
    core.select(core.propose().candidates[0].candidate_id)
    refs = core.reference_masks()
    assert refs
    for compared in refs.values():
        assert compared[1, 1] and not compared[3, 5]
    changes = [i for i in app.qa(sid)["issues"] if i["code"].startswith("CANDIDATE_")]
    assert [issue["bbox"] for issue in changes] == [[9, 7, 10, 8]]
