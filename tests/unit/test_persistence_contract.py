import json
from copy import deepcopy
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from segvision.adapters import AcceptedStore, PersistenceFault, ReviewStore
from segvision.core.errors import PersistenceError
from segvision.core.types import ReviewResult
from tests.e2e.test_persistence_faults import committed


def test_accepted_pair_roundtrip_and_binary_mask():
    result = committed()
    store = AcceptedStore(tempfile.mkdtemp())
    pair = store.save(result, actor="scripted_test")
    loaded = store.load()
    assert len(loaded) == 1
    assert (store.load_mask(loaded[0]) == result.full_image_mask).all()
    assert pair.sidecar["status"] == "accepted"
    assert pair.sidecar["schema_version"] == 2
    assert pair.sidecar["region_workflow"] == {"pass_index": 1, "frozen_regions": []}


def test_concurrent_accepts_preserve_both_versioned_masks(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import numpy as np

    first = committed()
    second = replace(first, full_image_mask=np.logical_not(first.full_image_mask))
    assert first.full_image_mask.any() and second.full_image_mask.any()
    baseline = AcceptedStore(tmp_path).save(first, actor='scripted_test')
    original_sidecar = baseline.sidecar_path.read_bytes()
    original_mask = baseline.mask_path.read_bytes()
    entered, release = Event(), Event()
    def stage(name):
        if name == 'png_write':
            entered.set()
            assert release.wait(10)
    stores = [AcceptedStore(tmp_path, fault=stage), AcceptedStore(tmp_path, fault=stage)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        pending = executor.submit(stores[0].save, first, actor='scripted_test')
        try:
            assert entered.wait(10)
            with pytest.raises(PersistenceError, match='正在儲存'):
                stores[1].save(second, actor='scripted_test')
            assert baseline.sidecar_path.read_bytes() == original_sidecar
            assert baseline.mask_path.read_bytes() == original_mask
        finally:
            release.set()
        first_pair = pending.result(timeout=20)
    pairs = [first_pair, AcceptedStore(tmp_path).save(second, actor='scripted_test')]
    assert pairs[0].mask_path != pairs[1].mask_path
    assert baseline.mask_path.read_bytes() == original_mask
    for pair, result in zip(pairs, (first, second)):
        assert (stores[0].load_mask(pair) == result.full_image_mask).all()
    current = stores[0].load()
    assert len(current) == 1
    assert (stores[0].load_mask(current[0]) == first.full_image_mask).all() or \
           (stores[0].load_mask(current[0]) == second.full_image_mask).all()


def test_existing_accept_lock_is_not_removed_or_overwritten(tmp_path):
    result = committed()
    store = AcceptedStore(tmp_path)
    lock = tmp_path / f'.{result.image_id}.accept.lock'
    lock.write_bytes(b'prior owner or interrupted save')
    with pytest.raises(PersistenceError, match='正在儲存'):
        store.save(result)
    assert lock.read_bytes() == b'prior owner or interrupted save'
    assert not list(tmp_path.glob('*.png'))
    assert not list(tmp_path.glob('*.json'))


def test_accept_lock_excludes_another_process(tmp_path):
    import subprocess
    import sys
    script = '''
import sys
from segvision.adapters import AcceptedStore
from tests.e2e.test_persistence_faults import committed
def hold(stage):
    if stage == "png_write":
        print("ready", flush=True)
        sys.stdin.readline()
AcceptedStore(sys.argv[1], fault=hold).save(committed(), actor="scripted_test")
'''
    child = subprocess.Popen([sys.executable, '-c', script, str(tmp_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == 'ready'
        with pytest.raises(PersistenceError, match='正在儲存'):
            AcceptedStore(tmp_path).save(committed(), actor='scripted_test')
    finally:
        out, err = child.communicate(input='release\n', timeout=15)
    assert child.returncode == 0, (out, err)
    assert len(AcceptedStore(tmp_path).load()) == 1


def test_loader_remains_backward_compatible_with_v1_sidecar():
    result = committed()
    store = AcceptedStore(tempfile.mkdtemp())
    pair = store.save(result, actor="scripted_test")
    legacy = dict(pair.sidecar)
    legacy["schema_version"] = 1
    legacy.pop("region_workflow")
    pair.sidecar_path.write_text(json.dumps(legacy), encoding="utf-8")

    loaded = store.load()

    assert len(loaded) == 1
    assert loaded[0].sidecar["schema_version"] == 1


def test_accepted_clock_discontinuity_is_versioned_and_does_not_invent_times(tmp_path):
    result = committed()
    provenance = dict(result.provenance)
    provenance.update({
        "timing_measurement_status": "not_comparable_clock_discontinuity",
        "first_roi_locked_ns": 123456789,
        "first_valid_accept_time_ms": None,
        "annotation_time_ms": None,
        "decision_time_ms": None,
        "within_30_accept": False,
    })
    store = AcceptedStore(tmp_path)
    pair = store.save(replace(result, provenance=provenance), actor="scripted_test")
    assert pair.sidecar["schema_version"] == 3
    assert pair.sidecar["timing"] == {
        "first_roi_locked_ns": 123456789,
        "first_valid_accept_time_ms": None,
        "annotation_time_ms": None,
        "decision_time_ms": None,
        "within_30_accept": False,
        "save_latency_ms": None,
        "had_timeout": False,
        "measurement_status": "not_comparable_clock_discontinuity",
    }
    assert store.load()[0].sidecar == pair.sidecar
    assert (store.load_mask(pair) == result.full_image_mask).all()


def test_review_clock_discontinuity_is_versioned_and_preserves_roi_origin(tmp_path):
    result = ReviewResult(
        session_id="test", revision=1, image_id="part", class_id="part", policy_id="policy", reason="review",
        provenance={"timing_measurement_status": "not_comparable_clock_discontinuity",
                    "first_roi_locked_ns": 123456789, "decision_time_ms": None},
    )
    store = ReviewStore(tmp_path)
    sidecar_path = store.save_review(result, actor="scripted_test")
    sidecar = store.load_review(sidecar_path)
    assert sidecar is not None and sidecar["schema_version"] == 2
    assert sidecar["timing"] == {
        "first_roi_locked_ns": 123456789,
        "decision_time_ms": None,
        "first_valid_accept_time_ms": None,
        "annotation_time_ms": None,
        "measurement_status": "not_comparable_clock_discontinuity",
        "had_timeout": False,
    }
    assert sidecar["training_eligible"] is False


def test_comparable_explicit_timing_keeps_legacy_review_schema(tmp_path):
    result = ReviewResult(session_id="test", revision=1, image_id="part", class_id="part", policy_id="policy", reason="review",
                          provenance={"timing_measurement_status": "comparable", "decision_time_ms": 12.5})
    store = ReviewStore(tmp_path)
    sidecar = store.load_review(store.save_review(result))
    assert sidecar is not None
    assert sidecar["schema_version"] == 1
    assert sidecar["timing"]["decision_time_ms"] == 12.5
    assert "measurement_status" not in sidecar["timing"]


@pytest.mark.parametrize("kind", ["accepted", "review"])
def test_discontinuous_timing_schema_rejects_fabricated_or_incomplete_values(tmp_path, kind):
    from segvision.adapters.png_sidecar import _schema_validator

    p = {"timing_measurement_status": "not_comparable_clock_discontinuity",
         "first_roi_locked_ns": 123, "decision_time_ms": None,
         "first_valid_accept_time_ms": None, "annotation_time_ms": None}
    if kind == "accepted":
        p["within_30_accept"] = False
        result = committed()
        result = replace(result, provenance={**dict(result.provenance), **p})
        document = AcceptedStore(tmp_path).save(result).sidecar
        name = "accepted-sidecar.schema.json"
    else:
        result = ReviewResult(session_id="test", revision=1, image_id="part", class_id="part", policy_id="policy", reason="review", provenance=p)
        store = ReviewStore(tmp_path)
        document = store.load_review(store.save_review(result))
        assert document is not None
        name = "review-sidecar.schema.json"
    validator = _schema_validator(name)
    assert validator.is_valid(document)
    for field in ("decision_time_ms", "first_valid_accept_time_ms", "annotation_time_ms"):
        malformed = deepcopy(document)
        malformed["timing"][field] = 0.0
        assert not validator.is_valid(malformed)
    for field in ("first_roi_locked_ns", "measurement_status"):
        malformed = deepcopy(document)
        del malformed["timing"][field]
        assert not validator.is_valid(malformed)
    malformed = deepcopy(document)
    malformed["timing"]["measurement_status"] = "unknown"
    assert not validator.is_valid(malformed)
    if kind == "accepted":
        malformed = deepcopy(document)
        malformed["timing"]["within_30_accept"] = True
        assert not validator.is_valid(malformed)
        malformed = deepcopy(document)
        del malformed["region_workflow"]
        assert not validator.is_valid(malformed)


@pytest.mark.parametrize("kind", ["accepted", "review"])
def test_old_timing_schema_contract_is_preserved_and_new_versions_are_strict(tmp_path, kind):
    from segvision.adapters.png_sidecar import _schema_validator

    if kind == "accepted":
        store = AcceptedStore(tmp_path)
        legacy = store.save(committed()).sidecar
        schema_name = "accepted-sidecar.schema.json"
        old_versions, new_version = (1, 2), 3
    else:
        store = ReviewStore(tmp_path)
        path = store.save_review(ReviewResult(session_id="test", revision=1, image_id="part", class_id="part", policy_id="policy", reason="review"))
        legacy = store.load_review(path)
        assert legacy is not None
        schema_name = "review-sidecar.schema.json"
        old_versions, new_version = (1,), 2
    validator = _schema_validator(schema_name)
    for version in old_versions:
        document = deepcopy(legacy)
        document["schema_version"] = version
        if kind == "accepted" and version == 1:
            document.pop("region_workflow")
        assert validator.is_valid(document)
        bad = deepcopy(document)
        bad["timing"]["decision_time_ms"] = None
        assert not validator.is_valid(bad)
        bad = deepcopy(document)
        bad["timing"]["measurement_status"] = "not_comparable_clock_discontinuity"
        assert not validator.is_valid(bad)
    bad = deepcopy(legacy)
    bad["schema_version"] = new_version
    assert not validator.is_valid(bad), "a new version cannot reuse legacy numeric timing"


@pytest.mark.parametrize("invalid", ["missing_origin", "missing_decision", "numeric_decision", "numeric_elapsed", "timed_accept", "unknown_status"])
def test_invalid_discontinuous_accepted_timing_never_overwrites_existing_pair(tmp_path, invalid):
    result = committed()
    store = AcceptedStore(tmp_path)
    original = store.save(result)
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    provenance = dict(result.provenance)
    provenance.update({"timing_measurement_status": "not_comparable_clock_discontinuity",
                       "first_roi_locked_ns": 123, "first_valid_accept_time_ms": None,
                       "annotation_time_ms": None, "decision_time_ms": None, "within_30_accept": False})
    if invalid == "missing_origin": provenance.pop("first_roi_locked_ns")
    elif invalid == "missing_decision": provenance.pop("decision_time_ms")
    elif invalid == "numeric_decision": provenance["decision_time_ms"] = 0
    elif invalid == "numeric_elapsed": provenance["annotation_time_ms"] = 0
    elif invalid == "timed_accept": provenance["within_30_accept"] = True
    else: provenance["timing_measurement_status"] = "other"
    with pytest.raises(PersistenceError):
        store.save(replace(result, provenance=provenance))
    assert original.sidecar_path.is_file()
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("invalid", ["missing_origin", "missing_decision", "numeric_decision", "numeric_elapsed", "unknown_status"])
def test_invalid_discontinuous_review_timing_never_overwrites_existing_record(tmp_path, invalid):
    result = ReviewResult(session_id="test", revision=1, image_id="part", class_id="part", policy_id="policy", reason="review")
    store = ReviewStore(tmp_path)
    path = store.save_review(result)
    before = path.read_bytes()
    provenance = {"timing_measurement_status": "not_comparable_clock_discontinuity",
                  "first_roi_locked_ns": 123, "first_valid_accept_time_ms": None,
                  "annotation_time_ms": None, "decision_time_ms": None}
    if invalid == "missing_origin": provenance.pop("first_roi_locked_ns")
    elif invalid == "missing_decision": provenance.pop("decision_time_ms")
    elif invalid == "numeric_decision": provenance["decision_time_ms"] = 0
    elif invalid == "numeric_elapsed": provenance["first_valid_accept_time_ms"] = 0
    else: provenance["timing_measurement_status"] = "other"
    with pytest.raises(PersistenceError):
        store.save_review(replace(result, provenance=provenance))
    assert path.read_bytes() == before
    assert store.load_review(path) is not None


def test_sidecar_publication_failure_keeps_loader_empty():
    result = committed()

    def fault(stage: str) -> None:
        if stage == "sidecar_publish":
            raise PersistenceFault(stage)

    store = AcceptedStore(tempfile.mkdtemp(), fault=fault)
    with pytest.raises(PersistenceFault):
        store.save(result, actor="scripted_test")
    assert store.load() == []


def test_nested_image_ids_are_flattened_for_safe_persistence(tmp_path: Path):
    accepted = AcceptedStore(tmp_path)
    result = replace(committed(), image_id="batch-a/part")

    pair = accepted.save(result, actor="scripted_test")

    assert pair.sidecar_path.parent == tmp_path
    assert pair.mask_path.parent == tmp_path
    assert pair.sidecar["image"]["image_id"] == "batch-a/part"
    assert not (tmp_path / "batch-a").exists()

    reviewed = ReviewStore(tmp_path)
    review_path = reviewed.save_review(
        ReviewResult(
            session_id="session",
            revision=1,
            image_id="batch-a/part",
            class_id="part",
            policy_id="policy",
            reason="operator requested review",
        ),
        actor="scripted_test",
    )
    assert review_path.parent == tmp_path / "review"
    assert review_path.exists()


@pytest.mark.parametrize("kind", ["accepted", "review"])
@pytest.mark.parametrize("damage", ["missing", "malformed", "invalid-schema", "wrong-identity", "valid-but-incomplete"])
def test_unavailable_schema_fails_closed_without_changing_records(tmp_path, monkeypatch, kind, damage):
    import segvision.adapters.png_sidecar as persistence

    output = tmp_path / "output"
    if kind == "accepted":
        store = AcceptedStore(output)
        record = committed()
        path = store.save(record).sidecar_path
        schema_name = "accepted-sidecar.schema.json"
        read = store.load
        write = lambda: store.save(record)
        new_write = lambda: store.save(replace(record, image_id="other"))
    else:
        store = ReviewStore(output)
        record = ReviewResult(session_id="test", revision=1, image_id="part", class_id="part", policy_id="policy", reason="review")
        path = store.save_review(record)
        schema_name = "review-sidecar.schema.json"
        read = lambda: store.load_review(path)
        write = lambda: store.save_review(record)
        new_write = lambda: store.save_review(replace(record, image_id="other"))
    before = {p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()}
    damaged = tmp_path / "bad-schema.json"
    if damage == "malformed":
        damaged.write_text("{bad", encoding="utf-8")
    elif damage == "invalid-schema":
        damaged.write_text(json.dumps({"$id": f"https://segvision.local/schemas/{schema_name}", "type": 7}), encoding="utf-8")
    elif damage == "wrong-identity":
        damaged.write_text(json.dumps({"$id": "https://example.invalid/schema", "type": "object"}), encoding="utf-8")
    elif damage == "valid-but-incomplete":
        damaged.write_text(json.dumps({"$id": f"https://segvision.local/schemas/{schema_name}", "type": "object"}), encoding="utf-8")
    original_schema_path = persistence._schema_path
    monkeypatch.setattr(persistence, "_schema_path", lambda name: damaged if name == schema_name else original_schema_path(name))
    for operation in (read, write, new_write):
        with pytest.raises(persistence.PersistenceSchemaUnavailable, match="驗證規則缺失或損壞"):
            operation()
    assert {p.relative_to(output): p.read_bytes() for p in output.rglob("*") if p.is_file()} == before
