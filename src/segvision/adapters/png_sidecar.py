"""Pair-consistent PNG + JSON sidecar persistence adapter."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import os
import re
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from PIL import Image, PngImagePlugin

from segvision.core.errors import InvalidMask, PersistenceError
from segvision.core.types import CommitResult, OutcomeKind, ReviewResult


class PersistenceFault(PersistenceError):
    pass


class PersistenceSchemaUnavailable(PersistenceError):
    """The authoritative persistence schema cannot be safely used."""


_SCHEMA_SHA256 = {
    "accepted-sidecar.schema.json": "ef7572c03e33f13b16c35ceea02721973ae11c5ce1f987e97d6b70c2a3b1c2d6",
    "review-sidecar.schema.json": "d7d458f221cfa5537d177c56722a0b9dbf229903ed2e35106633efee3dfa7147",
}
_MASK_FILENAME = re.compile(r"([a-zA-Z0-9_-]{1,80})\.v[1-9][0-9]*\.png")
_MASK_PNG_TAG = "SegVision mask export v1"


def _schema_path(name: str) -> Path:
    return Path(__file__).resolve().parents[3] / "openspec/changes/build-segvision-v1/acceptance" / name


@lru_cache(maxsize=16)
def _checked_validator(name: str, content: str) -> Draft202012Validator:
    if hashlib.sha256(content.encode("utf-8")).hexdigest() != _SCHEMA_SHA256.get(name):
        raise ValueError("persistence schema content does not match the pinned revision")
    schema = json.loads(content)
    if not isinstance(schema, dict) or schema.get("$id") != f"https://segvision.local/schemas/{name}":
        raise ValueError("unexpected persistence schema identity")
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _schema_validator(name: str) -> Draft202012Validator:
    try:
        return _checked_validator(name, _schema_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, SchemaError) as exc:
        raise PersistenceSchemaUnavailable("標註驗證規則缺失或損壞；請修復應用程式後重試。") from exc


@dataclass(frozen=True, slots=True)
class PersistedPair:
    sidecar_path: Path
    mask_path: Path
    sidecar: dict[str, Any]


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_verified_mask(path: Path, metadata: Mapping[str, Any]) -> np.ndarray:
    if not path.is_file() or path.is_symlink():
        raise PersistenceError("mask must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        data = stream.read()
    if hashlib.sha256(data).hexdigest() != metadata["sha256"]:
        raise PersistenceError("mask hash mismatch")
    with Image.open(BytesIO(data)) as image:
        pixels = np.asarray(image.convert("L"))
    if pixels.shape != (metadata["height"], metadata["width"]) or np.any((pixels != 0) & (pixels != 255)):
        raise InvalidMask("mask must match its published dimensions and binary values")
    return pixels == 255


def _write_mask_png(path: Path, mask: np.ndarray, filename: str) -> None:
    info = PngImagePlugin.PngInfo()
    info.add_text(_MASK_PNG_TAG, filename)
    Image.fromarray(mask.astype(np.uint8) * 255).save(path, format="PNG", pnginfo=info)


def is_generated_mask(path: Path) -> bool:
    """Recognize app exports during auto-discovery of an already scoped path."""
    match = _MASK_FILENAME.fullmatch(path.name)
    if match is None:
        return False
    try:
        with Image.open(path, formats=("PNG",)) as image:
            if image.mode != "L":
                return False
            if image.info.get(_MASK_PNG_TAG) == path.name:
                return True
            size = image.size

        # Older exports have no tag. Their matching sidecar must prove ownership.
        sidecar = path.with_name(f"{match[1]}.json")
        if sidecar.is_symlink() or not sidecar.is_file():
            return False
        record = json.loads(sidecar.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            return False
        status = record.get("status")
        if status == "accepted":
            schema, output = "accepted-sidecar.schema.json", "mask"
        elif status == "needs_review":
            schema, output = "review-sidecar.schema.json", "draft"
        else:
            return False
        if not _schema_validator(schema).is_valid(record):
            return False
        mask = record.get(output)
        if mask and mask["filename"] == path.name and (mask["width"], mask["height"]) == size:
            return mask["sha256"] == _sha(path)
        previous = record.get("supersedes")
        return bool(
            status == "accepted"
            and previous
            and previous["mask_filename"] == path.name
            and previous["mask_sha256"] == _sha(path)
        )
    except (
        OSError,
        ValueError,
        SyntaxError,
        Image.DecompressionBombError,
        PersistenceSchemaUnavailable,
    ):
        return False


def _now() -> str:
    return _dt.datetime.now(_dt.UTC).isoformat().replace("+00:00", "Z")


def _storage_key(key: str) -> str:
    """Return a bounded flat filename key while retaining the original image id in metadata."""
    if not isinstance(key, str) or not key:
        raise PersistenceError("persistence key must be a non-empty string")
    if len(key) <= 80 and all(char.isascii() and (char.isalnum() or char in "-_") for char in key):
        return key
    label = "".join(
        char if char.isascii() and (char.isalnum() or char in "-_") else "_" for char in key
    ).strip("_")[:48]
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"{label or 'image'}-{digest}"


def _discontinuous_timing(provenance: Mapping[str, Any], *, accepted: bool) -> dict[str, Any] | None:
    status = provenance.get("timing_measurement_status")
    if status in (None, "comparable"):
        return None
    if status != "not_comparable_clock_discontinuity":
        raise PersistenceError("unsupported timing measurement status")
    first_roi = provenance.get("first_roi_locked_ns")
    if type(first_roi) is not int or first_roi < 0:
        raise PersistenceError("original first ROI timestamp is required")
    if "decision_time_ms" not in provenance or provenance["decision_time_ms"] is not None:
        raise PersistenceError("discontinuous timing requires an unknown decision time")
    for key in ("first_valid_accept_time_ms", "annotation_time_ms"):
        if (accepted and key not in provenance) or provenance.get(key) is not None:
            raise PersistenceError("discontinuous timing requires unknown elapsed times")
    timing: dict[str, Any] = {
        "first_roi_locked_ns": first_roi,
        "decision_time_ms": None,
        "first_valid_accept_time_ms": None,
        "annotation_time_ms": None,
        "measurement_status": status,
        "had_timeout": bool(provenance.get("had_timeout", False)),
    }
    if accepted:
        if provenance.get("within_30_accept") is not False:
            raise PersistenceError("discontinuous timing cannot claim a timed acceptance")
        latency = provenance.get("save_latency_ms")
        if latency is not None and (type(latency) not in (int, float) or not math.isfinite(latency) or latency < 0):
            raise PersistenceError("save latency must be non-negative and finite")
        timing.update({"within_30_accept": False, "save_latency_ms": latency})
    return timing


def _accepted_operations(operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project signed repairs onto v1 foreground/background writes for export.

    The frozen sidecar has no local_repair kind. A mixed smooth operation has
    two polarities but a single source sequence, checkpoint and selection hash.
    Core history and resumable drafts keep the original, atomic operation.
    """
    output: list[dict[str, Any]] = []
    for op in operations:
        if op.get("kind") != "local_repair":
            output.append({**op, "sequence": len(output) + 1})
            continue
        params = op["parameters"]
        # Older QA repairs record a single target and pixel count.
        writes = (
            [(params["target"], params["pixels"])] if "target" in params
            else [(True, params["added"]), (False, params["removed"])]
        )
        for target, pixels in writes:
            if pixels:
                output.append({
                    "sequence": len(output) + 1,
                    "kind": "brush" if target else "erase",
                    "parameters": {
                        **params, "source_operation": "local_repair",
                        "source_sequence": op["sequence"], "target": target, "pixels": pixels,
                    },
                })
    return output


class AcceptedStore:
    """Writes accepted pairs with sidecar-last publication semantics."""

    def __init__(
        self,
        root: str | Path,
        *,
        review_root: str | Path | None = None,
        fault: Callable[[str], None] | None = None,
        read_only: bool = False,
    ) -> None:
        self.root = Path(root)
        self.review_root = Path(review_root) if review_root else self.root / "review"
        if not read_only:
            self.root.mkdir(parents=True, exist_ok=True)
            self.review_root.mkdir(parents=True, exist_ok=True)
        self.fault = fault

    def _stage(self, stage: str) -> None:
        if self.fault:
            self.fault(stage)

    def _next_mask_name(self, key: str) -> str:
        versions: list[int] = []
        for path in self.root.glob(f"{key}.v*.png"):
            try:
                versions.append(int(path.stem.rsplit(".v", 1)[1]))
            except (IndexError, ValueError):
                continue
        return f"{key}.v{max(versions, default=0) + 1}.png"

    def _build_sidecar(
        self, result: CommitResult, filename: str, mask_hash: str, actor: str
    ) -> dict[str, Any]:
        if actor not in {"interactive_user", "scripted_test"}:
            raise PersistenceError("invalid acceptance actor")
        p = result.provenance if isinstance(result.provenance, dict) else dict(result.provenance)
        geometry = p.get("geometry", {})
        candidate = p.get("candidate", {})
        prov = candidate.get("provenance", {}) if isinstance(candidate, dict) else {}
        source = (
            candidate.get("source", "manual_edit") if isinstance(candidate, dict) else "manual_edit"
        )
        model = prov.get("model")
        if model:
            generator = {
                "kind": "model",
                "backend": model.get("backend_name", "unknown"),
                "model_version": model.get("model_version", "unknown"),
                "checkpoint_sha256": model.get("checkpoint_sha256", "0" * 64),
                "runtime_version": model.get("runtime_version", "unknown"),
                "preprocessing_version": model.get("preprocessing_version", "unknown"),
            }
        elif prov.get("recipe_id"):
            generator = {
                "kind": "cv_recipe",
                "recipe_id": prov["recipe_id"],
                "recipe_sha256": prov.get("recipe_hash", "0" * 64),
            }
        else:
            generator = {"kind": "manual"}
        source_sha = p.get("source_sha256", "0" * 64)
        h, w = result.full_image_mask.shape
        prompt_history = p.get("prompt_points")
        if not isinstance(prompt_history, list):
            prompt_history = candidate.get("prompt_points", [])
        if not isinstance(prompt_history, list):
            prompt_history = []
        discontinuous_timing = _discontinuous_timing(p, accepted=True)
        return {
            "schema_version": 3 if discontinuous_timing is not None else 2,
            "status": "accepted",
            "training_eligible": True,
            "acceptance_actor": actor,
            "image": {
                "image_id": result.image_id,
                "source_sha256": source_sha,
                "height": h,
                "width": w,
            },
            "mask": {
                "filename": filename,
                "sha256": mask_hash,
                "height": h,
                "width": w,
                "dtype": "uint8",
                "values": [0, 255],
            },
            "geometry": {
                "user_roi_full": geometry.get("user_roi_full", [0, 0, w, h]),
                "crop_rect_full": geometry.get("crop_rect_full", [0, 0, w, h]),
                "padding_fraction": 0.1,
                "image_boundary_truncated": any(
                    w.code == "IMAGE_BOUNDARY_TRUNCATED" for w in result.warnings
                ),
            },
            "annotation_policy": {
                "policy_id": result.policy_id,
                "sha256": p.get("policy_sha256", "0" * 64),
            },
            "class_id": result.class_id,
            "revision": result.revision,
            "selected_candidate": {
                "candidate_id": result.candidate_id,
                "source": source,
                "generator": generator,
                "parent_candidate_id": prov.get("parent_candidate_id"),
            },
            "ancestry": [
                *(
                    p.get("ancestry", [])
                    if isinstance(p.get("ancestry", []), list)
                    else []
                ),
                *(
                    []
                    if p.get("ancestry")
                    else [
                        {
                            "candidate_id": result.candidate_id,
                            "source": source,
                            "parent_candidate_id": prov.get("parent_candidate_id"),
                        }
                    ]
                ),
            ],
            "prompts": [
                {
                    **(
                        {"point_id": q["point_id"]}
                        if isinstance(q, dict) and isinstance(q.get("point_id"), str)
                        else {}
                    ),
                    "sequence": i + 1,
                    "kind": "point",
                    "x": q.get("x", 0),
                    "y": q.get("y", 0),
                    "label": "foreground" if q.get("label", 1) else "background",
                }
                for i, q in enumerate(prompt_history)
            ],
            "operations": _accepted_operations(p.get("operations", [])),
            "region_workflow": {
                "pass_index": int(p.get("pass_index", 0)),
                "frozen_regions": (
                    p.get("frozen_regions", [])
                    if isinstance(p.get("frozen_regions", []), list)
                    else []
                ),
            },
            "warnings": sorted({w.code for w in result.warnings}),
            "acknowledgements": sorted(set(result.acknowledged_warning_codes)),
            "timing": discontinuous_timing if discontinuous_timing is not None else {
                "first_roi_locked_ns": int(p.get("first_roi_locked_ns", 0)),
                "first_valid_accept_time_ms": float(p.get("first_valid_accept_time_ms", 0)),
                "annotation_time_ms": float(p.get("annotation_time_ms", 0)),
                "decision_time_ms": float(p.get("decision_time_ms", 0)),
                "within_30_accept": bool(p.get("within_30_accept", False)),
                "save_latency_ms": float(p.get("save_latency_ms", 0)),
                "had_timeout": bool(p.get("had_timeout", False)),
            },
            "runtime": p.get(
                "runtime",
                {
                    "os": "unknown",
                    "cpu": "unknown",
                    "python": "3.11",
                    "dependency_lock_sha256": "0" * 64,
                },
            ),
            "published_at": _now(),
        }

    def save(
        self,
        result: CommitResult,
        *,
        actor: str = "interactive_user",
        key: str | None = None,
        overwrite: bool = False,
    ) -> PersistedPair:
        key = _storage_key(key or result.image_id)
        lock_path = self.root / f".{key}.accept.lock"
        try:
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise PersistenceError("此影像的標註正在儲存，或先前儲存意外中斷；請稍後重試，若問題持續請先備份並檢查輸出資料夾。") from exc
        except OSError as exc:
            raise PersistenceError("無法取得標註儲存鎖；請檢查輸出資料夾。") from exc
        identity = None
        try:
            identity = os.fstat(lock_fd)
            return self._save_locked(result, actor=actor, key=key, overwrite=overwrite)
        finally:
            try:
                current = lock_path.lstat()
                if identity is not None and (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                    lock_path.unlink()
            except FileNotFoundError:
                pass
            finally:
                os.close(lock_fd)

    def _save_locked(
        self,
        result: CommitResult,
        *,
        actor: str,
        key: str,
        overwrite: bool,
    ) -> PersistedPair:
        if result.outcome != OutcomeKind.ACCEPTED:
            raise PersistenceError("only accepted CommitResult may be saved")
        mask = np.asarray(result.full_image_mask)
        if mask.ndim != 2 or mask.dtype != np.bool_ or not mask.any():
            raise InvalidMask("accepted mask must be non-empty 2-D bool")
        key = _storage_key(key or result.image_id)
        # Create and validate temporary files first.  The final sidecar is the
        # only reader-visible commit marker.
        filename = self._next_mask_name(key)
        final_mask, final_sidecar = self.root / filename, self.root / f"{key}.json"
        existing = self._load_pair(final_sidecar) if final_sidecar.exists() and not final_sidecar.is_symlink() else None
        if final_sidecar.is_symlink() or (final_sidecar.exists() and (existing is None or existing.sidecar.get("image", {}).get("image_id") != result.image_id)):
            raise PersistenceError("既有標註資料損壞或衝突；請先備份並修復後再儲存。")
        fd, tmp_mask_name = tempfile.mkstemp(prefix=f".{key}.", suffix=".png.tmp", dir=self.root)
        os.close(fd)
        fd, tmp_side_name = tempfile.mkstemp(prefix=f".{key}.", suffix=".json", dir=self.root)
        os.close(fd)
        tmp_mask, tmp_side = Path(tmp_mask_name), Path(tmp_side_name)
        try:
            self._stage("png_write")
            _write_mask_png(tmp_mask, mask, filename)
            self._stage("png_flush")
            with tmp_mask.open("r+b") as f:
                os.fsync(f.fileno())
            self._stage("png_close")
            mh = _sha(tmp_mask)
            side = self._build_sidecar(result, filename, mh, actor)
            self._stage("sidecar_write")
            tmp_side.write_text(json.dumps(side, sort_keys=True, indent=2) + "\n", encoding="utf-8")
            self._stage("sidecar_flush")
            with tmp_side.open("r+b") as f:
                os.fsync(f.fileno())
            self._stage("sidecar_close")
            self._stage("validation")
            self._validate_sidecar(side, tmp_mask)
            self._stage("png_publish")
            os.replace(tmp_mask, final_mask)
            self._stage("sidecar_publish")
            self._stage("atomic_sidecar_pointer")
            # Never overwrite the previous referenced PNG; replacing the
            # pointer sidecar is the commit marker.
            os.replace(tmp_side, final_sidecar)
            return PersistedPair(final_sidecar, final_mask, side)
        except Exception as exc:
            for p in (tmp_mask, tmp_side):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            if isinstance(exc, PersistenceError):
                raise
            raise PersistenceError(str(exc)) from exc

    def _validate_sidecar(self, side: dict[str, Any], mask_path: Path) -> None:
        errors = list(_schema_validator("accepted-sidecar.schema.json").iter_errors(side))
        if errors:
            raise PersistenceError(f"sidecar schema: {errors[0].message}")
        if _sha(mask_path) != side["mask"]["sha256"]:
            raise PersistenceError("mask hash mismatch")

    def _load_pair(self, side_path: Path) -> PersistedPair | None:
        try:
            if side_path.is_symlink():
                return None
            _schema_validator("accepted-sidecar.schema.json")
            side = json.loads(side_path.read_text(encoding="utf-8"))
            if not isinstance(side, dict) or side.get("status") != "accepted" or side.get("training_eligible") is not True:
                return None
            name = side["mask"]["filename"]
            if not isinstance(name, str) or Path(name).name != name:
                return None
            mask_path = side_path.parent / name
            if mask_path.is_symlink():
                return None
            if not mask_path.exists() or _sha(mask_path) != side["mask"]["sha256"]:
                return None
            self._validate_sidecar(side, mask_path)
            with Image.open(mask_path) as image:
                arr = np.asarray(image.convert("L"))
            if arr.shape != (side["mask"]["height"], side["mask"]["width"]):
                return None
            if not set(np.unique(arr).tolist()) <= {0, 255}:
                return None
            return PersistedPair(side_path, mask_path, side)
        except PersistenceSchemaUnavailable:
            raise
        except (OSError, ValueError, KeyError, TypeError, AttributeError, PersistenceError):
            return None

    def load(self) -> list[PersistedPair]:
        return [pair for path in sorted(self.root.glob("*.json")) if (pair := self._load_pair(path)) is not None]

    def load_for_image(self, image_id: str) -> PersistedPair | None:
        pair = self._load_pair(self.root / f"{_storage_key(image_id)}.json")
        if pair is None or pair.sidecar["image"]["image_id"] != image_id:
            return None
        return pair

    def load_mask(self, pair: PersistedPair) -> np.ndarray:
        return _load_verified_mask(pair.mask_path, pair.sidecar["mask"])


class ReviewStore(AcceptedStore):
    """Review metadata is written under a namespace excluded by AcceptedStore.load."""

    def load_for_review(self, image_id: str) -> dict[str, Any] | None:
        if self.review_root.is_symlink():
            return None
        side = self.load_review(self.review_root / f"{_storage_key(image_id)}.json")
        if side is None or side["image_id"] != image_id:
            return None
        return side

    def load_review_mask(self, side: Mapping[str, Any]) -> np.ndarray | None:
        draft = side["draft"]
        if draft is None:
            return None
        return _load_verified_mask(self.review_root / draft["filename"], draft)

    def load_review(self, side_path: Path) -> dict[str, Any] | None:
        try:
            if side_path.is_symlink():
                return None
            validator = _schema_validator("review-sidecar.schema.json")
            side = json.loads(side_path.read_text(encoding="utf-8"))
            if not isinstance(side, dict) or side.get("status") != "needs_review" or side.get("training_eligible") is not False:
                return None
            if list(validator.iter_errors(side)):
                return None
            draft = side.get("draft")
            if draft is not None:
                name = draft["filename"]
                if not isinstance(name, str) or Path(name).name != name:
                    return None
                mask_path = side_path.parent / name
                if mask_path.is_symlink():
                    return None
                if _sha(mask_path) != draft["sha256"]:
                    return None
                with Image.open(mask_path) as image:
                    mask = np.asarray(image.convert("L"))
                if mask.shape != (draft["height"], draft["width"]) or not set(np.unique(mask).tolist()) <= {0, 255}:
                    return None
            return side
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def save_review(
        self, result: ReviewResult, *, actor: str = "interactive_user", key: str | None = None
    ) -> Path:
        if actor not in {"interactive_user", "scripted_test"}:
            raise PersistenceError("invalid review actor")
        key = _storage_key(key or result.image_id)
        target = self.review_root / f"{key}.json"
        existing = self.load_review(target) if target.exists() and not target.is_symlink() else None
        if target.is_symlink() or (target.exists() and (existing is None or existing.get("image_id") != result.image_id)):
            raise PersistenceError("既有複核資料損壞或衝突；請先備份並修復後再儲存。")
        discontinuous_timing = _discontinuous_timing(result.provenance, accepted=False)
        side = {
            "schema_version": 2 if discontinuous_timing is not None else 1,
            "status": "needs_review",
            "training_eligible": False,
            "actor": actor,
            "image_id": result.image_id,
            "source_sha256": result.provenance.get("source_sha256", "0" * 64),
            "user_roi_full": result.provenance.get("geometry", {}).get(
                "user_roi_full", [0, 0, 1, 1]
            ),
            "crop_rect_full": result.provenance.get("geometry", {}).get(
                "crop_rect_full", [0, 0, 1, 1]
            ),
            "revision": result.revision,
            "reason": result.reason,
            "annotation_policy": {"policy_id": result.policy_id, "sha256": "0" * 64},
            "timing": discontinuous_timing if discontinuous_timing is not None else {
                "decision_time_ms": float(result.provenance.get("decision_time_ms", 0.0)),
                "first_valid_accept_time_ms": result.provenance.get("first_valid_accept_time_ms"),
                "annotation_time_ms": result.provenance.get("annotation_time_ms"),
                "had_timeout": False,
            },
            "draft": None,
            "published_at": _now(),
        }
        draft_tmp: Path | None = None
        if result.draft_mask is not None:
            draft = np.asarray(result.draft_mask)
            if draft.ndim != 2 or draft.dtype != np.bool_ or not draft.any():
                raise InvalidMask("review draft must be a non-empty 2-D bool mask")
            geometry = result.provenance.get("geometry", {})
            crop_rect = geometry.get("crop_rect_full") if isinstance(geometry, dict) else None
            if isinstance(crop_rect, (list, tuple)) and len(crop_rect) == 4:
                expected_shape = (int(crop_rect[3] - crop_rect[1]), int(crop_rect[2] - crop_rect[0]))
                if draft.shape != expected_shape:
                    raise InvalidMask("review draft shape must match crop_rect_full")
            versions = []
            for path in self.review_root.glob(f"{key}.v*.png"):
                try:
                    versions.append(int(path.stem.rsplit(".v", 1)[1]))
                except (IndexError, ValueError):
                    continue
            filename = f"{key}.v{max(versions, default=0) + 1}.png"
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{key}.", suffix=".png.tmp", dir=self.review_root
            )
            os.close(fd)
            draft_tmp = Path(tmp_name)
            _write_mask_png(draft_tmp, draft, filename)
            with draft_tmp.open("r+b") as f:
                os.fsync(f.fileno())
            side["draft"] = {
                "filename": filename,
                "sha256": _sha(draft_tmp),
                "height": int(draft.shape[0]),
                "width": int(draft.shape[1]),
                "ancestry": result.provenance.get("ancestry", []),
                "operations": result.provenance.get("operations", []),
            }
        tmp = target.with_name(f".{target.name}.tmp")
        try:
            errors = list(_schema_validator("review-sidecar.schema.json").iter_errors(side))
            if errors:
                raise PersistenceError(f"review sidecar schema: {errors[0].message}")
            if draft_tmp is not None:
                self._stage("review_draft_publish")
                os.replace(draft_tmp, self.review_root / side["draft"]["filename"])
            tmp.write_text(json.dumps(side, sort_keys=True, indent=2) + "\n", encoding="utf-8")
            with tmp.open("r+b") as f:
                os.fsync(f.fileno())
            self._stage("review_publish")
            os.replace(tmp, target)
            return target
        except Exception as exc:
            if draft_tmp is not None:
                draft_tmp.unlink(missing_ok=True)
            tmp.unlink(missing_ok=True)
            if isinstance(exc, PersistenceError):
                raise
            raise PersistenceError(str(exc)) from exc
