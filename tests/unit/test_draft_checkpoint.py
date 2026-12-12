from __future__ import annotations

import copy
import hashlib
import json

import numpy as np
import pytest

from segvision.application.backend import CropAwareFakeBackend
from segvision.core.api import SegVisionEngine
from segvision.core.draft_checkpoint import dump_checkpoint, restore_checkpoint
from segvision.core.errors import PersistenceError
from segvision.core.geometry import reconstruct_full_mask


def test_checkpoint_and_retention_classifiers_agree_on_version_fields():
    from segvision.adapters.drafts import _CHECKPOINT_FIELDS
    from segvision.core.draft_checkpoint import _STATE_FIELDS
    assert _CHECKPOINT_FIELDS == _STATE_FIELDS


def _session():
    image = np.zeros((120, 160, 3), dtype=np.uint8)
    image[30:90, 45:125] = (80, 0, 0)
    engine = SegVisionEngine(CropAwareFakeBackend())
    core = engine.start(image, "part", "part", [70, 50, 130, 95])
    proposal = core.propose()
    core.select(proposal.candidates[0].candidate_id)
    core.refine(core.selected_candidate.candidate_id, (90, 65), 1)
    foreground = np.zeros(core.context.shape, dtype=bool)
    foreground[10:14, 10:14] = True
    background = np.zeros(core.context.shape, dtype=bool)
    background[0:2, 0:2] = True
    core.lock_region(foreground, 1)
    core.lock_region(background, 0)
    core.edit("grow")
    core.undo()
    return image, core


def _full(core):
    mask = reconstruct_full_mask(core.composited_mask, core.context)
    mask[core.locked_foreground_full] = True
    mask[core.locked_background_full] = False
    return mask


def _dump(core):
    return dump_checkpoint(core, workflow="LOCAL_EDITING", acknowledged=[], brush_mode=False)


def test_checkpoint_restores_multiregion_prompts_ancestry_and_undo_redo():
    image, original = _session()
    payload = _dump(original)
    engine = SegVisionEngine(CropAwareFakeBackend())
    restored, extra = restore_checkpoint(engine, image, "part", "part", payload, _full(original))
    assert extra == {"workflow": "LOCAL_EDITING", "acknowledged": [], "brush_mode": False}
    assert [p.to_dict(include_id=True) for p in restored.prompt_points] == [p.to_dict(include_id=True) for p in original.prompt_points]
    assert [r.to_dict() for r in restored.frozen_regions] == [r.to_dict() for r in original.frozen_regions]
    assert restored.selected_candidate.candidate_id == original.selected_candidate.candidate_id
    assert restored.selected_candidate.provenance.to_dict() == original.selected_candidate.provenance.to_dict()
    assert restored.operation_history == original.operation_history
    assert restored.can_undo == original.can_undo and restored.can_redo == original.can_redo
    np.testing.assert_array_equal(restored.composited_mask, original.composited_mask)
    np.testing.assert_array_equal(restored.locked_foreground_full, original.locked_foreground_full)
    np.testing.assert_array_equal(restored.locked_background_full, original.locked_background_full)
    for method in ("redo", "undo"):
        getattr(restored, method)(); getattr(original, method)()
        np.testing.assert_array_equal(restored.composited_mask, original.composited_mask)
        assert restored.operation_history == original.operation_history


def test_checkpoint_preserves_manual_overrides_across_sam_refinement():
    image, original = _session()
    manual = original.edit("erase", points=[(20, 20)])
    assert manual.can_refine and not manual.mask[20, 20]
    refined = original.refine(manual.candidate_id, (91, 66), 1)
    assert refined.can_refine and not refined.mask[20, 20]

    payload = dump_checkpoint(original, workflow="REFINED_READY", acknowledged=[], brush_mode=False)
    restored, _ = restore_checkpoint(
        SegVisionEngine(CropAwareFakeBackend()), image, "part", "part", payload, _full(original)
    )
    np.testing.assert_array_equal(restored._manual_override_mask, original._manual_override_mask)
    np.testing.assert_array_equal(restored._manual_override_values, original._manual_override_values)
    assert restored.selected_candidate.can_refine
    assert not restored.composited_mask[20, 20]

    continued = restored.refine(restored.selected_candidate.candidate_id, (92, 67), 1)
    assert continued.can_refine and not continued.mask[20, 20]


def test_checkpoint_rejects_legacy_corruption_and_wrong_backend():
    image, original = _session()
    payload = _dump(original)
    engine = SegVisionEngine(CropAwareFakeBackend())
    with pytest.raises(PersistenceError):
        restore_checkpoint(engine, image, "part", "part", None, _full(original))
    altered = copy.deepcopy(payload)
    altered["state"]["items"]["class_id"] = "other"
    with pytest.raises(PersistenceError, match="hash mismatch"):
        restore_checkpoint(engine, image, "part", "part", altered, _full(original))
    wrong = SegVisionEngine(CropAwareFakeBackend(model_name="different-model"))
    with pytest.raises(PersistenceError, match="model identity"):
        restore_checkpoint(wrong, image, "part", "part", payload, _full(original))
    changed = image.copy(); changed[0, 0] = (1, 2, 3)
    with pytest.raises(PersistenceError, match="source image"):
        restore_checkpoint(engine, changed, "part", "part", payload, _full(original))


def test_restored_prompt_update_uses_reencoded_backend_and_original_mask_state():
    image = np.zeros((120, 160, 3), dtype=np.uint8)
    engine = SegVisionEngine(CropAwareFakeBackend())
    original = engine.start(image, "part", "part", [70, 50, 130, 95])
    proposal = original.propose()
    original.select(proposal.candidates[0].candidate_id)
    original.refine(original.selected_candidate.candidate_id, (90, 65), 1)
    saved = _dump(original)
    fresh = SegVisionEngine(CropAwareFakeBackend())
    restored, _ = restore_checkpoint(fresh, image, "part", "part", saved, _full(original))
    assert fresh.backend.encode_calls == 1
    original_point = original.prompt_points[0]
    assert restored.prompt_points[0].point_id == original_point.point_id
    restored.update_prompt(original_point.point_id, (91, 66), 1)
    original.update_prompt(original_point.point_id, (91, 66), 1)
    assert restored.prompt_points == original.prompt_points
    np.testing.assert_array_equal(restored.composited_mask, original.composited_mask)


def test_controlled_mobilesam_logits_and_prompt_replay_survive_restart(tmp_path):
    from tests.mobile_sam_double import controlled_backend

    image = np.zeros((120, 160, 3), dtype=np.uint8)
    original = SegVisionEngine(controlled_backend(tmp_path)).start(image, "part", "part", [70, 50, 130, 95])
    proposal = original.propose()
    assert proposal.candidates
    original.select(proposal.candidates[0].candidate_id)
    original.refine(original.selected_candidate.candidate_id, (90, 65), 1)
    saved = _dump(original)
    fresh = SegVisionEngine(controlled_backend(tmp_path))
    restored, _ = restore_checkpoint(fresh, image, "part", "part", saved, _full(original))
    np.testing.assert_array_equal(restored.selected_candidate._mask_state, original.selected_candidate._mask_state)
    assert fresh.backend.ledger[-1]["op"] == "encode"
    point_id = original.prompt_points[0].point_id
    restored.update_prompt(point_id, (91, 66), 1)
    original.update_prompt(point_id, (91, 66), 1)
    np.testing.assert_array_equal(restored.composited_mask, original.composited_mask)
    np.testing.assert_array_equal(restored.selected_candidate._mask_state, original.selected_candidate._mask_state)


def test_checkpoint_rejects_rehashed_corrupted_array():
    image, original = _session()
    payload = _dump(original)
    broken = copy.deepcopy(payload)
    def first_array(value):
        if isinstance(value, dict):
            if value.get("type") == "array": return value
            for entry in value.values():
                found = first_array(entry)
                if found is not None: return found
        if isinstance(value, list):
            for entry in value:
                found = first_array(entry)
                if found is not None: return found
        return None
    array = first_array(broken["state"])
    assert array and array["data"]
    array["data"] = ("A" if array["data"][0] != "A" else "B") + array["data"][1:]
    raw = json.dumps(broken["state"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    broken["sha256"] = hashlib.sha256(raw).hexdigest()
    with pytest.raises(PersistenceError, match="array"):
        restore_checkpoint(SegVisionEngine(CropAwareFakeBackend()), image, "part", "part", broken, _full(original))


def test_clock_discontinuity_restores_work_and_excludes_timing_evidence(tmp_path):
    from segvision.acceptance.events import validate_event_stream
    from segvision.acceptance.reporting import build_report
    from segvision.acceptance.quality import evaluate_domain_records
    from segvision.adapters.png_sidecar import AcceptedStore, ReviewStore

    image, original = _session()
    checkpoint = _dump(original)
    old_events = copy.deepcopy(original.events)
    original_origin = original.first_roi_locked_at
    # Simulate an OS clock-origin change without changing the host clock.
    checkpoint["state"]["items"]["clock_origin_id"] = "simulated-other-boot"
    raw = json.dumps(checkpoint["state"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    checkpoint["sha256"] = hashlib.sha256(raw).hexdigest()
    engine = SegVisionEngine(CropAwareFakeBackend())
    resumed, _ = restore_checkpoint(engine, image, "part", "part", checkpoint, _full(original))
    assert resumed._timing_measurement_status == "not_comparable_clock_discontinuity"
    assert resumed.first_roi_locked_at == original_origin
    assert [event["monotonic_ns"] for event in resumed.events] == [event["monotonic_ns"] for event in old_events]
    np.testing.assert_array_equal(resumed.composited_mask, original.composited_mask)
    # The ineligible status survives a further save/reopen in the new epoch.
    again, _ = restore_checkpoint(SegVisionEngine(CropAwareFakeBackend()), image, "part", "part", _dump(resumed), _full(resumed))
    assert again._timing_measurement_status == "not_comparable_clock_discontinuity"
    inconsistent = _dump(resumed)
    inconsistent["state"]["items"]["timing_measurement_status"] = "comparable"
    raw = json.dumps(inconsistent["state"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    inconsistent["sha256"] = hashlib.sha256(raw).hexdigest()
    with pytest.raises(PersistenceError, match="contradicts"):
        restore_checkpoint(SegVisionEngine(CropAwareFakeBackend()), image, "part", "part", inconsistent, _full(resumed))
    acks = [warning.code for warning in resumed.selected_candidate.warnings]
    result = resumed.accept(acknowledge_warnings=acks, acceptance_actor="scripted_test")
    assert result.provenance["first_roi_locked_ns"] == int(original_origin * 1_000_000_000)
    assert result.provenance["first_valid_accept_time_ms"] is None
    assert result.provenance["annotation_time_ms"] is None
    assert result.provenance["decision_time_ms"] is None
    assert result.provenance["within_30_accept"] is False
    assert result.provenance["timing_measurement_status"] == "not_comparable_clock_discontinuity"
    assert any(event["details"].get("clock_discontinuity") is True for event in resumed.events)
    with pytest.raises(ValueError, match="not comparable"):
        validate_event_stream(resumed.events)
    pair = AcceptedStore(tmp_path / "accepted").save(result, actor="scripted_test")
    side = json.loads(pair.sidecar_path.read_text())
    assert side["schema_version"] == 3 and side["timing"]["measurement_status"] == "not_comparable_clock_discontinuity"
    assert side["timing"]["annotation_time_ms"] is None and side["timing"]["within_30_accept"] is False
    review = again.needs_review("needs review")
    review_path = ReviewStore(tmp_path / "review-output").save_review(review, actor="scripted_test")
    review_side = json.loads(review_path.read_text())
    assert review_side["schema_version"] == 2 and review_side["timing"]["decision_time_ms"] is None
    assert review_side["timing"]["first_roi_locked_ns"] == int(original_origin * 1_000_000_000)
    records = [{"outcome": "accepted", "annotation_time_ms": None,
                "timing_measurement_status": "not_comparable_clock_discontinuity"}]
    report = build_report(records)["outcomes"]
    assert report["accepted_under_30_count"] == report["accepted_over_30_count"] == 0
    assert report["accepted_timing_unavailable_count"] == 1
    assert evaluate_domain_records(records)["accepted_under_30_count"] == 0


def test_full_bounded_undo_history_remains_available_after_reload():
    image = np.zeros((24, 32, 3), dtype=np.uint8)
    original = SegVisionEngine(CropAwareFakeBackend()).start(image, "part", "part", [0, 0, 32, 24])
    original.begin_manual_empty()
    for i in range(70):
        original.edit("brush", points=[(4 + i % 20, 5 + i % 10)], radius=1)
    assert len(original._undo) == 64
    restored, _ = restore_checkpoint(SegVisionEngine(CropAwareFakeBackend()), image, "part", "part", _dump(original), _full(original))
    assert len(restored._undo) == 64
    for _ in range(64):
        restored.undo(); original.undo()
        np.testing.assert_array_equal(restored.composited_mask, original.composited_mask)
    assert not restored.can_undo and restored.can_redo


def test_large_repeated_history_compresses_without_256_mib_total_cap():
    from segvision.core.draft_checkpoint import _pack

    mask = np.zeros((2048, 2048), dtype=np.bool_)
    mask[300:1700, 300:1700] = True
    budget = [0, mask.size]
    packed = _pack([mask] * 65, "test-session", budget)
    assert budget[0] > 256 * 1024 * 1024
    assert len(json.dumps(packed).encode()) < 10 * 1024 * 1024


def test_saved_checkpoint_matches_public_draft_envelope_schema(tmp_path):
    from pathlib import Path
    from jsonschema import Draft202012Validator
    from segvision.adapters.drafts import DraftStore

    image, core = _session()
    record = DraftStore(tmp_path).save(dataset_id="dataset", item_id="item",
        source_sha256=hashlib.sha256(image.tobytes()).hexdigest(),
        payload={"class_id": "part", "protocol_version": "1.1", "checkpoint": _dump(core)}, mask=_full(core))
    schema_path = Path(__file__).resolve().parents[2] / "packages/desktop-protocol/draft.schema.json"
    schema = json.loads(schema_path.read_text())
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(record)


def test_unavailable_boot_identity_uses_distinct_process_fallback(monkeypatch):
    from segvision.core import draft_checkpoint

    monkeypatch.setattr(draft_checkpoint.sys, "platform", "darwin")
    def unavailable(*args, **kwargs):
        raise OSError("boot identity unavailable")
    monkeypatch.setattr(draft_checkpoint.subprocess, "run", unavailable)
    assert draft_checkpoint._clock_origin_id() != draft_checkpoint._clock_origin_id()


def test_valid_boot_identity_is_stable_across_clock_origin_checks(monkeypatch):
    from types import SimpleNamespace
    from segvision.core import draft_checkpoint

    monkeypatch.setattr(draft_checkpoint.sys, "platform", "darwin")
    monkeypatch.setattr(draft_checkpoint.subprocess, "run", lambda *args, **kwargs:
                        SimpleNamespace(stdout="12345678-1234-5678-1234-567812345678\n"))
    assert draft_checkpoint._clock_origin_id() == draft_checkpoint._clock_origin_id()
