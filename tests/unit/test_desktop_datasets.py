from __future__ import annotations

import hashlib
from io import BytesIO
import json
import os
import subprocess
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from segvision.adapters import AcceptedStore, ReviewStore
from segvision.application.datasets import open_dataset
from segvision.application.errors import ProtocolError
from segvision.application.service import DesktopApplication
from segvision.core.geometry import reconstruct_full_mask
from segvision.core.types import ReviewResult
from segvision.defaults import DEFAULT_CLASS_ID
from tests.e2e.test_persistence_faults import committed
from tests.e2e.helpers import make_session


def _write_image(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(np.zeros((8, 12, 3), dtype=np.uint8)).save(path)


def _create_directory_link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError as exc:
        if os.name != "nt":
            raise AssertionError(f"could not create directory symlink: {exc}") from exc
        symlink_error = exc

    env = os.environ.copy()
    env["SEGVISION_LINK_PATH"] = str(link)
    env["SEGVISION_LINK_TARGET"] = str(target)
    result = subprocess.run(
        [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            (
                "New-Item -ItemType Junction -Path $env:SEGVISION_LINK_PATH "
                "-Target $env:SEGVISION_LINK_TARGET | Out-Null"
            ),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(
            "could not create directory junction without symlink privileges: "
            f"{result.stdout}\n{result.stderr}"
        ) from symlink_error


def test_dataset_discovers_one_nested_image_and_excludes_gold_files(tmp_path: Path) -> None:
    _write_image(tmp_path / "batch-a" / "part.png")
    Image.fromarray(np.ones((8, 12), dtype=np.uint8) * 255, mode="L").save(
        tmp_path / "batch-a" / "part_gold.png"
    )
    _write_image(tmp_path / "gold" / "not-an-item.png")

    dataset = open_dataset(str(tmp_path), grant_id="grant")

    assert [item.image_id for item in dataset.items] == ["batch-a/part"]
    assert dataset.class_id == DEFAULT_CLASS_ID
    assert dataset.items[0].class_id == DEFAULT_CLASS_ID
    assert dataset.items[0].gold_path == tmp_path / "batch-a" / "part_gold.png"


def test_dataset_identity_is_stable_when_host_reissues_folder_grant(tmp_path: Path) -> None:
    root = tmp_path / "same-folder"
    _write_image(root / "part.png")

    first = open_dataset(str(root), grant_id="hostgrant_first")
    reopened = open_dataset(str(root), grant_id="hostgrant_second")

    assert reopened.dataset_id == first.dataset_id
    assert reopened.items[0].item_id == first.items[0].item_id


@pytest.mark.parametrize("outcome", ["accepted", "needs_review"])
def test_reopen_previews_the_saved_mask_only_from_the_granted_output(tmp_path: Path, outcome: str) -> None:
    core, _ = make_session(count=1)
    proposal = core.propose()
    core.select(proposal.candidates[0].candidate_id)
    source = tmp_path / "source"
    source.mkdir()
    photo = source / "e2e-image.png"
    Image.fromarray(core._image).save(photo)
    output = tmp_path / "output"
    default_output = source / "accepted"
    if outcome == "accepted":
        result = core.accept()
        AcceptedStore(output).save(result)
        AcceptedStore(default_output).save(result)
        expected = result.full_image_mask
    else:
        result = core.needs_review("review", include_draft=True)
        ReviewStore(output).save_review(result)
        ReviewStore(default_output).save_review(result)
        assert result.draft_mask is not None
        expected = reconstruct_full_mask(result.draft_mask, core.context)

    app = DesktopApplication()
    dataset = app.open_dataset(grant_id="dataset-grant", resolved_path=str(source))
    dataset_id = dataset["dataset_id"]
    item_id = app.list_items(dataset_id)["items"][0]["item_id"]
    opened = app.create_session(dataset_id=dataset_id, item_id=item_id, request_id="with-grant", output_root=str(output))
    assert opened["workflow_state"] == "IMAGE_OPEN"
    assert opened["controls"]["roi"] and not opened["controls"]["accept"]
    assert opened["persist"] == {"kind": outcome, "training_eligible": outcome == "accepted"}
    assert not opened["candidates"]
    saved_asset = app.assets.get(opened["assets"]["mask"])
    with Image.open(BytesIO(saved_asset.body)) as image:
        assert np.array_equal(np.asarray(image) > 0, expected)

    ungranted = app.create_session(dataset_id=dataset_id, item_id=item_id, request_id="no-grant")
    assert ungranted["assets"]["mask"] is None
    assert not ungranted["persist"]
    empty_output = tmp_path / "empty-output"
    empty_output.mkdir()
    other = app.create_session(
        dataset_id=dataset_id, item_id=item_id, request_id="other-grant", output_root=str(empty_output)
    )
    assert other["assets"]["mask"] is None
    assert not list(empty_output.iterdir())

    Image.new("RGB", (core.image_width, core.image_height), "red").save(photo)
    with pytest.raises(ProtocolError, match="已儲存的標註與原圖不符"):
        app.create_session(dataset_id=dataset_id, item_id=item_id, request_id="changed-source", output_root=str(output))


def test_reopen_keeps_originals_after_repeated_saves_to_the_dataset(tmp_path: Path) -> None:
    _write_image(tmp_path / "part.png")
    Image.new("L", (12, 8), 255).save(tmp_path / "part.v1.png")
    _write_image(tmp_path / "review" / "user-image.png")
    originals = ["part", "part.v1", "review/user-image"]

    def check_during_save(stage: str) -> None:
        if stage in {"png_flush", "review_draft_publish"}:
            dataset = open_dataset(str(tmp_path), grant_id="during-save")
            assert [item.image_id for item in dataset.items] == originals

    accepted = AcceptedStore(tmp_path, fault=check_during_save)
    review = ReviewStore(tmp_path, fault=check_during_save)
    result = committed()
    draft = ReviewResult(
        session_id="session",
        revision=1,
        image_id="part",
        class_id="part",
        policy_id="policy",
        reason="review",
        draft_mask=np.ones((1, 1), dtype=bool),
    )

    accepted.save(result, key="part")
    latest = accepted.save(result, key="part")
    review.save_review(draft)
    review.save_review(draft)

    dataset = open_dataset(str(tmp_path), grant_id="reopened")
    assert [item.image_id for item in dataset.items] == originals

    (tmp_path / "manifest.json").write_text(
        json.dumps({"items": [latest.mask_path.name]}), encoding="utf-8"
    )
    dataset = open_dataset(str(tmp_path), grant_id="explicit")
    assert [item.path for item in dataset.items] == [latest.mask_path]


def test_legacy_mask_exclusion_requires_matching_digest(tmp_path: Path) -> None:
    _write_image(tmp_path / "part.png")
    result = committed()
    pair = AcceptedStore(tmp_path).save(result, key="part")
    Image.fromarray(result.full_image_mask.astype(np.uint8) * 255).save(pair.mask_path)
    pair.sidecar["mask"]["sha256"] = hashlib.sha256(pair.mask_path.read_bytes()).hexdigest()
    pair.sidecar_path.write_text(json.dumps(pair.sidecar), encoding="utf-8")

    dataset = open_dataset(str(tmp_path), grant_id="legacy")
    assert [item.image_id for item in dataset.items] == ["part"]

    Image.new("L", result.full_image_mask.shape[::-1], 127).save(pair.mask_path)
    dataset = open_dataset(str(tmp_path), grant_id="legacy")
    assert [item.image_id for item in dataset.items] == ["part", "part.v1"]


def test_empty_manifest_class_id_uses_defect_default(tmp_path: Path) -> None:
    _write_image(tmp_path / "part.png")
    (tmp_path / "manifest.json").write_text(
        json.dumps({"class_id": "", "items": ["part.png"]}), encoding="utf-8"
    )

    dataset = open_dataset(str(tmp_path), grant_id="grant")

    assert dataset.class_id == DEFAULT_CLASS_ID
    assert dataset.items[0].class_id == DEFAULT_CLASS_ID


def test_dataset_pairs_mvtec_ground_truth_inside_explicit_test_public_grant(
    tmp_path: Path,
) -> None:
    root = tmp_path / "test_public"
    _write_image(root / "bad" / "000_regular.png")
    (root / "ground_truth" / "bad").mkdir(parents=True)
    Image.fromarray(np.ones((8, 12), dtype=np.uint8) * 255, mode="L").save(
        root / "ground_truth" / "bad" / "000_regular_mask.png"
    )

    dataset = open_dataset(str(root), grant_id="grant")

    assert [item.image_id for item in dataset.items] == ["bad/000_regular"]
    assert dataset.items[0].gold_path == (
        root / "ground_truth" / "bad" / "000_regular_mask.png"
    )


def test_manifest_cannot_escape_the_granted_dataset_root(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside.png"
    _write_image(outside)
    (tmp_path / "manifest.json").write_text(
        json.dumps({"class_id": "part", "items": ["../outside.png"]}), encoding="utf-8"
    )

    with pytest.raises(ProtocolError, match="manifest item") as excinfo:
        open_dataset(str(tmp_path), grant_id="grant")

    assert excinfo.value.code == "validation_failed"


def test_discovery_rejects_source_and_gold_links_outside_the_granted_root(
    tmp_path: Path,
) -> None:
    root = tmp_path / "dataset"
    root.mkdir()
    outside = tmp_path / "outside"
    _write_image(outside / "source.png")
    _write_image(outside / "gold.png")
    _write_image(outside / "part.png")

    source_link = root / "source-link.png"
    try:
        source_link.symlink_to(outside / "source.png")
        source_error = "source image escapes"
    except OSError:
        source_link = root / "source-link"
        _create_directory_link(source_link, outside)
        source_error = "dataset directory escapes"
    with pytest.raises(ProtocolError, match=source_error):
        open_dataset(str(root), grant_id="grant")

    if source_link.is_dir():
        source_link.rmdir()
    else:
        source_link.unlink()
    _write_image(root / "part.png")
    gold_link = root / "part_gold.png"
    try:
        gold_link.symlink_to(outside / "gold.png")
    except OSError:
        gold_link = root / "gold"
        _create_directory_link(gold_link, outside)

    with pytest.raises(ProtocolError, match="gold mask escapes"):
        open_dataset(str(root), grant_id="grant")

    if gold_link.is_dir():
        gold_link.rmdir()
    else:
        gold_link.unlink()


def test_verified_relink_keeps_draft_keys_but_reads_only_the_new_root(tmp_path: Path):
    old = tmp_path.resolve() / "photos"
    _write_image(old / "sub" / "image.png")
    before = open_dataset(str(old), grant_id="first")
    new = old.with_name("moved")
    old.rename(new)
    after = open_dataset(str(new), grant_id="next", identity_root=str(old))
    assert after.dataset_id == before.dataset_id
    assert [item.item_id for item in after.items] == [item.item_id for item in before.items]
    assert after.root == new and after.items[0].path == new / "sub" / "image.png"
    assert open_dataset(str(new), grant_id="other").dataset_id != before.dataset_id
