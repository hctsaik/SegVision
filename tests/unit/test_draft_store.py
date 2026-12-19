from __future__ import annotations

import hashlib
import json

import numpy as np
import pytest

from segvision.adapters.drafts import DraftStore
from segvision.core.errors import PersistenceError


def test_draft_store_isolated_and_hash_checked(tmp_path):
    source = np.zeros((8, 9, 3), dtype=np.uint8)
    source_sha = hashlib.sha256(source.tobytes()).hexdigest()
    store = DraftStore(tmp_path)
    record = store.save(
        dataset_id="dataset",
        item_id="item",
        source_sha256=source_sha,
        payload={"protocol_version": "1.1", "revision": 3, "class_id": "Defect"},
        mask=np.eye(8, 9, dtype=bool),
    )
    loaded = store.load(dataset_id="dataset", item_id="item", source_sha256=source_sha)
    assert loaded["draft_id"] == record["draft_id"]
    assert store.inspect(dataset_id="dataset", item_id="item")[0]["valid"] is True
    with pytest.raises(PersistenceError, match="fingerprint"):
        store.load(dataset_id="dataset", item_id="item", source_sha256="0" * 64)
    assert not (tmp_path / "accepted").exists()


def test_discard_targets_only_requested_item(tmp_path):
    store = DraftStore(tmp_path)
    for item in ("one", "two"):
        store.save(
            dataset_id="dataset",
            item_id=item,
            source_sha256="1" * 64,
            payload={"protocol_version": "1.1"},
            mask=np.ones((2, 2), dtype=bool),
        )
    assert store.discard(dataset_id="dataset", item_id="one") == 1
    assert store.inspect(dataset_id="dataset", item_id="two")[0]["valid"] is True


def _saved_draft(store):
    return store.save(
        dataset_id="dataset", item_id="item", source_sha256="1" * 64,
        payload={"protocol_version": "1.1"}, mask=np.ones((2, 2), dtype=bool),
    )


def test_new_nested_dataset_root_can_be_created(tmp_path):
    store = DraftStore(tmp_path / "new" / "dataset")
    record = _saved_draft(store)
    assert store.load(dataset_id="dataset", item_id="item")["draft_id"] == record["draft_id"]


def test_versioned_checkpoint_payload_is_preserved(tmp_path):
    store = DraftStore(tmp_path)
    checkpoint = {"format": "segvision-checkpoint-v2", "data": {"revision": 4, "hash": "a" * 64}}
    saved = store.save(dataset_id="dataset", item_id="item", source_sha256="1" * 64,
                       payload={"checkpoint": checkpoint}, mask=np.ones((2, 2), dtype=bool))
    assert saved["checkpoint"] == checkpoint
    assert store.load(dataset_id="dataset", item_id="item")["checkpoint"] == checkpoint


@pytest.mark.parametrize("bad_record", [None, [], {}, {"schema_version": 1}])
def test_malformed_draft_is_visible_and_not_deleted(tmp_path, bad_record):
    store = DraftStore(tmp_path)
    record = _saved_draft(store)
    directory = store._item_dir("dataset", "item")
    sidecar = directory / f"{record['draft_id']}.json"
    raw = json.dumps(bad_record).encode()
    sidecar.write_bytes(raw)
    assert store.inspect(dataset_id="dataset", item_id="item")[0]["valid"] is False
    with pytest.raises(PersistenceError):
        store.load(dataset_id="dataset", item_id="item", draft_id=record["draft_id"])
    with pytest.raises(PersistenceError):
        store.discard(dataset_id="dataset", item_id="item")
    assert sidecar.read_bytes() == raw
    assert (directory / record["mask"]["path"]).is_file()


@pytest.mark.parametrize("mask_path", ["../../../outside.png", "/tmp/outside.png", "nested/outside.png", "other.mask.png"])
def test_foreign_mask_path_is_never_read_or_deleted(tmp_path, mask_path):
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"do not touch source")
    store = DraftStore(tmp_path, retention=1)
    record = _saved_draft(store)
    directory = store._item_dir("dataset", "item")
    sidecar = directory / f"{record['draft_id']}.json"
    record["mask"]["path"] = mask_path
    raw = json.dumps(record).encode()
    sidecar.write_bytes(raw)
    assert store.inspect(dataset_id="dataset", item_id="item")[0]["valid"] is False
    with pytest.raises(PersistenceError):
        store.load(dataset_id="dataset", item_id="item", draft_id=record["draft_id"])
    with pytest.raises(PersistenceError):
        store.discard(dataset_id="dataset", item_id="item")
    _saved_draft(store)  # compaction must also retain the malformed sidecar
    assert sidecar.read_bytes() == raw
    assert outside.read_bytes() == b"do not touch source"


@pytest.mark.parametrize("bad_id", ["../outside", "/tmp/outside", "", "a" * 32 + "/../x", "G" * 32])
def test_invalid_draft_ids_cannot_escape_namespace(tmp_path, bad_id):
    store = DraftStore(tmp_path)
    sentinel = tmp_path / "outside.json"
    sentinel.write_bytes(b"untouched")
    for operation in (store.load, store.discard):
        with pytest.raises(PersistenceError):
            operation(dataset_id="dataset", item_id="item", draft_id=bad_id)
    assert sentinel.read_bytes() == b"untouched"


def test_symlink_payload_is_preserved(tmp_path):
    store = DraftStore(tmp_path, retention=1)
    record = _saved_draft(store)
    directory = store._item_dir("dataset", "item")
    sidecar = directory / f"{record['draft_id']}.json"
    payload = directory / record["mask"]["path"]
    outside = tmp_path / "outside.png"
    outside.write_bytes(payload.read_bytes())
    payload.unlink()
    try:
        payload.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not supported by this test environment")
    raw = sidecar.read_bytes()
    assert store.inspect(dataset_id="dataset", item_id="item")[0]["valid"] is False
    with pytest.raises(PersistenceError):
        store.discard(dataset_id="dataset", item_id="item")
    _saved_draft(store)
    assert sidecar.read_bytes() == raw
    assert payload.is_symlink()
    assert outside.read_bytes() == payload.read_bytes()


def test_symlink_sidecar_is_not_followed_or_deleted(tmp_path):
    store = DraftStore(tmp_path, retention=1)
    record = _saved_draft(store)
    directory = store._item_dir("dataset", "item")
    sidecar = directory / f"{record['draft_id']}.json"
    outside = tmp_path / "outside.json"
    outside.write_bytes(sidecar.read_bytes())
    sidecar.unlink()
    try:
        sidecar.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not supported by this test environment")
    raw = outside.read_bytes()
    assert store.inspect(dataset_id="dataset", item_id="item")[0]["valid"] is False
    with pytest.raises(PersistenceError):
        store.discard(dataset_id="dataset", item_id="item")
    _saved_draft(store)
    assert sidecar.is_symlink()
    assert outside.read_bytes() == raw


@pytest.mark.parametrize("field", ["dataset_id", "item_id", "draft_id"])
def test_mismatched_identity_is_preserved(tmp_path, field):
    store = DraftStore(tmp_path, retention=1)
    record = _saved_draft(store)
    directory = store._item_dir("dataset", "item")
    sidecar = directory / f"{record['draft_id']}.json"
    record[field] = "f" * 32
    raw = json.dumps(record).encode()
    sidecar.write_bytes(raw)
    assert store.inspect(dataset_id="dataset", item_id="item")[0]["valid"] is False
    with pytest.raises(PersistenceError):
        store.discard(dataset_id="dataset", item_id="item")
    _saved_draft(store)
    assert sidecar.read_bytes() == raw


@pytest.mark.parametrize("field,value", [
    ("schema_version", True), ("source_sha256", None), ("source_sha256", "bad"),
    ("mask", None), ("mask", []),
])
def test_invalid_metadata_is_preserved(tmp_path, field, value):
    store = DraftStore(tmp_path, retention=1)
    record = _saved_draft(store)
    directory = store._item_dir("dataset", "item")
    sidecar = directory / f"{record['draft_id']}.json"
    record[field] = value
    raw = json.dumps(record).encode()
    sidecar.write_bytes(raw)
    assert store.inspect(dataset_id="dataset", item_id="item")[0]["valid"] is False
    with pytest.raises(PersistenceError):
        store.load(dataset_id="dataset", item_id="item", draft_id=record["draft_id"])
    with pytest.raises(PersistenceError):
        store.discard(dataset_id="dataset", item_id="item")
    _saved_draft(store)
    assert sidecar.read_bytes() == raw


def test_invalid_mask_bytes_with_matching_digest_remain_untouched(tmp_path):
    store = DraftStore(tmp_path, retention=1)
    record = _saved_draft(store)
    directory = store._item_dir("dataset", "item")
    sidecar = directory / f"{record['draft_id']}.json"
    payload = directory / record["mask"]["path"]
    broken = b"not a PNG"
    payload.write_bytes(broken)
    record["mask"]["sha256"] = hashlib.sha256(broken).hexdigest()
    raw = json.dumps(record).encode()
    sidecar.write_bytes(raw)
    assert store.inspect(dataset_id="dataset", item_id="item")[0]["valid"] is False
    with pytest.raises(PersistenceError):
        store.discard(dataset_id="dataset", item_id="item")
    _saved_draft(store)
    assert sidecar.read_bytes() == raw and payload.read_bytes() == broken


def test_no_validator_preserves_all_legacy_pairs(tmp_path):
    store = DraftStore(tmp_path, retention=1)
    first = _saved_draft(store)
    directory = store._item_dir("dataset", "item")
    second = _saved_draft(store)
    assert (directory / f"{first['draft_id']}.json").is_file()
    assert (directory / first["mask"]["path"]).is_file()
    assert (directory / f"{second['draft_id']}.json").is_file()
    assert store.discard_resumable(dataset_id="dataset", item_id="item") == 0
    assert store.discard(dataset_id="dataset", item_id="item", draft_id=second["draft_id"]) == 1
    assert (directory / f"{first['draft_id']}.json").is_file()


def test_retention_and_terminal_cleanup_preserve_legacy_and_bad_checkpoints(tmp_path):
    from segvision.application.backend import CropAwareFakeBackend
    from segvision.core.api import SegVisionEngine
    from segvision.core.draft_checkpoint import dump_checkpoint, restore_checkpoint
    from segvision.core.geometry import reconstruct_full_mask

    image = np.zeros((12, 14, 3), dtype=np.uint8)
    engine = SegVisionEngine(CropAwareFakeBackend())
    core = engine.start(image, "part", "Defect", [2, 2, 10, 10])
    core.begin_manual_empty()
    core.edit("brush", points=[(4, 4)], radius=2)
    mask = reconstruct_full_mask(core.composited_mask, core.context)
    checkpoint = dump_checkpoint(core, workflow="LOCAL_EDITING", acknowledged=[], brush_mode=True)
    source_sha256 = hashlib.sha256(image.tobytes()).hexdigest()
    validations = []

    def verify(record, actual_mask):
        assert actual_mask.dtype == np.bool_
        validations.append(record["draft_id"])
        restored, _metadata = restore_checkpoint(engine, image, "part", "Defect", record["checkpoint"], actual_mask)
        restored.close()
        return True

    store = DraftStore(tmp_path, retention=1)
    directory = store._item_dir("dataset", "item")
    legacy = _saved_draft(store)
    one = store.save(dataset_id="dataset", item_id="item", source_sha256=source_sha256,
                     payload={"checkpoint": checkpoint}, mask=mask, checkpoint_validator=verify)
    unknown = {**checkpoint, "version": 999}
    unknown_record = store.save(dataset_id="dataset", item_id="item", source_sha256=source_sha256,
                                payload={"checkpoint": unknown}, mask=mask, checkpoint_validator=verify)
    corrupt = {**checkpoint, "sha256": "0" * 64}
    corrupt_record = store.save(dataset_id="dataset", item_id="item", source_sha256=source_sha256,
                                payload={"checkpoint": corrupt}, mask=mask, checkpoint_validator=verify)
    partial_state = {**checkpoint["state"], "items": dict(checkpoint["state"]["items"])}
    del partial_state["items"]["undo"]
    partial_hash = hashlib.sha256(json.dumps(partial_state, sort_keys=True, separators=(",", ":"),
                                             ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    partial_record = store.save(dataset_id="dataset", item_id="item", source_sha256=source_sha256,
                                payload={"checkpoint": {"version": checkpoint["version"], "sha256": partial_hash, "state": partial_state}},
                                mask=mask, checkpoint_validator=verify)
    two = store.save(dataset_id="dataset", item_id="item", source_sha256=source_sha256,
                     payload={"checkpoint": checkpoint}, mask=mask, checkpoint_validator=verify)
    assert not (directory / f"{one['draft_id']}.json").exists()
    assert not (directory / one["mask"]["path"]).exists()
    for record in (legacy, unknown_record, corrupt_record, partial_record, two):
        assert (directory / f"{record['draft_id']}.json").is_file()
        assert (directory / record["mask"]["path"]).is_file()
    assert one["draft_id"] in validations
    assert unknown_record["draft_id"] not in validations and corrupt_record["draft_id"] not in validations
    assert partial_record["draft_id"] not in validations
    assert store.discard_resumable(dataset_id="dataset", item_id="item", checkpoint_validator=lambda _r, _m: False) == 0
    def unavailable(_record, _mask):
        raise RuntimeError("backend unavailable")
    assert store.discard_resumable(dataset_id="dataset", item_id="item", checkpoint_validator=unavailable) == 0
    assert store.discard_resumable(dataset_id="dataset", item_id="item", checkpoint_validator=verify) == 1
    assert not (directory / f"{two['draft_id']}.json").exists()
    for record in (legacy, unknown_record, corrupt_record, partial_record):
        assert (directory / f"{record['draft_id']}.json").is_file()


def test_symlink_directory_and_metadata_override_are_rejected(tmp_path):
    target = tmp_path / "outside"
    target.mkdir()
    try:
        (tmp_path / "drafts").symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not supported by this test environment")
    with pytest.raises(PersistenceError):
        DraftStore(tmp_path)
    (tmp_path / "drafts").unlink()
    store = DraftStore(tmp_path)
    with pytest.raises(PersistenceError):
        store.save(dataset_id="dataset", item_id="item", source_sha256="1" * 64,
                   payload={"mask": {"path": str(target)}}, mask=np.ones((2, 2), dtype=bool))
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("link_level", ["dataset", "item"])
def test_nested_draft_directory_symlink_is_rejected(tmp_path, link_level):
    store = DraftStore(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "protected.txt"
    sentinel.write_bytes(b"protected")
    dataset = store.root / store._safe_key("dataset")
    if link_level == "item":
        dataset.mkdir()
        link = dataset / store._safe_key("item")
    else:
        link = dataset
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not supported by this test environment")
    for op in (store.inspect, store.load, store.discard):
        with pytest.raises(PersistenceError):
            op(dataset_id="dataset", item_id="item")
    with pytest.raises(PersistenceError):
        _saved_draft(store)
    assert link.is_symlink()
    assert sentinel.read_bytes() == b"protected"
