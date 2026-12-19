"""Crash-safe, isolated editable draft persistence.

Drafts are deliberately separate from :mod:`png_sidecar` Accepted/Review
stores.  The sidecar is published last so an interrupted write can never
replace the previous valid checkpoint.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from segvision.application.config import DRAFT_RETENTION, DRAFT_SCHEMA_VERSION
from segvision.core.errors import PersistenceError


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _mask_bytes(mask: np.ndarray) -> bytes:
    array = np.asarray(mask, dtype=np.bool_)
    if array.ndim != 2:
        raise PersistenceError("draft mask must be a 2-D array")
    buffer = BytesIO()
    Image.fromarray(array.astype(np.uint8) * 255, mode="L").save(buffer, format="PNG")
    return buffer.getvalue()


def _is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _draft_id(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise PersistenceError("invalid draft identity")
    return value


def _regular_file(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise PersistenceError("draft payload is unavailable") from exc
    if _is_link_or_reparse(path) or not stat.S_ISREG(info.st_mode):
        raise PersistenceError("draft payload must be a regular non-link file")


_CHECKPOINT_FIELDS = frozenset({
    "session_id", "lineage_id", "image_id", "class_id", "source_sha256", "roi", "crop", "recipe", "policy",
    "candidate_policy", "model", "backend_capabilities", "workflow", "acknowledged", "brush_mode", "boot_anchor",
    "first_roi_locked_at", "clock_origin_id", "timing_measurement_status", "timing_clock_epoch", "clock_transition_pending",
    "events", "current", "history", "proposal", "undo", "redo",
    "candidate_counter", "point_counter", "region_counter",
})


def _checkpoint_integrity(record: dict[str, Any]) -> bool:
    """Check the known checkpoint envelope before an external restoration check."""
    checkpoint = record.get("checkpoint")
    if not isinstance(checkpoint, dict) or set(checkpoint) != {"version", "sha256", "state"}:
        return False
    if type(checkpoint["version"]) is not int or checkpoint["version"] != 4:
        return False
    state = checkpoint["state"]
    if not isinstance(state, dict) or set(state) != {"type", "items"} or state["type"] != "dict":
        return False
    if not isinstance(state["items"], dict) or set(state["items"]) != _CHECKPOINT_FIELDS:
        return False
    digest = checkpoint["sha256"]
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        return False
    try:
        canonical = json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return False
    return hashlib.sha256(canonical).hexdigest() == digest


def _can_retire(record: dict[str, Any], mask: np.ndarray,
                validator: Callable[[dict[str, Any], np.ndarray], bool] | None) -> bool:
    if validator is None or not _checkpoint_integrity(record):
        return False
    try:
        # The caller verifies full restoration against its actual source and
        # backend. A checksum alone cannot establish resumability.
        return validator(record, mask) is True
    except Exception:  # noqa: BLE001 - failure must preserve the original pair
        return False


class DraftStore:
    """Persist and validate one editable draft namespace."""

    def __init__(self, root: str | Path, *, retention: int = DRAFT_RETENTION) -> None:
        base = Path(root).resolve()
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise PersistenceError("draft root is unavailable") from exc
        self.root = base / "drafts"
        self._ensure_directory(self.root)
        self.retention = max(1, int(retention))

    @staticmethod
    def _ensure_directory(path: Path) -> None:
        try:
            if _is_link_or_reparse(path):
                raise PersistenceError("draft directory cannot be a link or junction")
            path.mkdir(exist_ok=True)
            if _is_link_or_reparse(path) or not path.is_dir():
                raise PersistenceError("draft directory must be a regular directory")
        except OSError as exc:
            raise PersistenceError("draft directory is unavailable") from exc

    @staticmethod
    def _safe_key(value: str) -> str:
        if not isinstance(value, str) or not value:
            raise PersistenceError("draft dataset and item identities are required")
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]

    def _item_dir(self, dataset_id: str, item_id: str) -> Path:
        self._ensure_directory(self.root)
        dataset = self.root / self._safe_key(dataset_id)
        self._ensure_directory(dataset)
        path = dataset / self._safe_key(item_id)
        self._ensure_directory(path)
        return path

    def save(
        self,
        *,
        dataset_id: str,
        item_id: str,
        source_sha256: str,
        payload: dict[str, Any],
        mask: np.ndarray,
        checkpoint_validator: Callable[[dict[str, Any], np.ndarray], bool] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(payload, dict) or set(payload) & {"schema_version", "draft_id", "dataset_id", "item_id", "source_sha256", "mask"}:
            raise PersistenceError("draft payload cannot replace protected metadata")
        if not isinstance(source_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", source_sha256) is None:
            raise PersistenceError("draft source fingerprint is invalid")
        mask_bytes = _mask_bytes(mask)
        item_dir = self._item_dir(dataset_id, item_id)
        nonce = uuid.uuid4().hex
        mask_tmp = item_dir / f".{nonce}.mask.tmp"
        sidecar_tmp = item_dir / f".{nonce}.json.tmp"
        mask_name = f"{nonce}.mask.png"
        mask_path = item_dir / mask_name
        sidecar_path = item_dir / f"{nonce}.json"
        record = {
            "schema_version": DRAFT_SCHEMA_VERSION,
            "draft_id": nonce,
            "dataset_id": dataset_id,
            "item_id": item_id,
            "source_sha256": source_sha256,
            "mask": {
                "path": mask_name,
                "sha256": _sha256_bytes(mask_bytes),
                "height": int(np.asarray(mask).shape[0]),
                "width": int(np.asarray(mask).shape[1]),
            },
            **dict(payload),
        }
        published_mask = False
        try:
            mask_tmp.write_bytes(mask_bytes)
            with mask_tmp.open("r+b") as stream:
                os.fsync(stream.fileno())
            os.replace(mask_tmp, mask_path)
            published_mask = True
            sidecar_tmp.write_text(
                json.dumps(record, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
            with sidecar_tmp.open("r+b") as stream:
                os.fsync(stream.fileno())
            # The JSON commit marker is intentionally last.
            os.replace(sidecar_tmp, sidecar_path)
        except OSError as exc:
            for path in (mask_tmp, sidecar_tmp):
                path.unlink(missing_ok=True)
            # Only this attempt's private nonce can be removed. A committed
            # marker always wins, including when an OS error is ambiguous.
            if published_mask and not os.path.lexists(sidecar_path):
                mask_path.unlink(missing_ok=True)
            raise PersistenceError(f"draft publication failed: {exc}") from exc
        self._compact(item_dir, keep=nonce, dataset_id=dataset_id, item_id=item_id, checkpoint_validator=checkpoint_validator)
        return record

    def _compact(self, item_dir: Path, *, keep: str, dataset_id: str, item_id: str,
                 checkpoint_validator: Callable[[dict[str, Any], np.ndarray], bool] | None) -> None:
        if checkpoint_validator is None:
            return
        sidecars = sorted(item_dir.glob("*.json"), key=lambda p: p.lstat().st_mtime_ns, reverse=True)
        valid: list[tuple[Path, dict[str, Any]]] = []
        for sidecar in sidecars:
            try:
                record = self._validate(sidecar, dataset_id=dataset_id, item_id=item_id)
                mask = self._decode_mask(item_dir, record)
            except PersistenceError:
                continue
            if _can_retire(record, mask, checkpoint_validator):
                valid.append((sidecar, record))
        for sidecar, record in valid[self.retention :]:
            if record["draft_id"] == keep:
                continue
            try:
                # Revalidate immediately before deleting either member.
                record = self._validate(sidecar, dataset_id=dataset_id, item_id=item_id)
                mask = self._decode_mask(item_dir, record)
                if not _can_retire(record, mask, checkpoint_validator):
                    continue
                sidecar.unlink()
                (item_dir / record["mask"]["path"]).unlink()
            except (OSError, PersistenceError):
                continue

    def _validate(self, sidecar: Path, *, source_sha256: str | None = None, dataset_id: str | None = None, item_id: str | None = None) -> dict[str, Any]:
        _regular_file(sidecar)
        try:
            record = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError) as exc:
            raise PersistenceError("draft sidecar is invalid JSON") from exc
        if not isinstance(record, dict):
            raise PersistenceError("draft sidecar must be an object")
        if type(record.get("schema_version")) is not int or record["schema_version"] != DRAFT_SCHEMA_VERSION:
            raise PersistenceError("draft schema version is unsupported")
        identifier = _draft_id(record.get("draft_id"))
        if sidecar.name != f"{identifier}.json":
            raise PersistenceError("draft identity does not match its sidecar")
        if dataset_id is not None and record.get("dataset_id") != dataset_id:
            raise PersistenceError("draft dataset identity does not match")
        if item_id is not None and record.get("item_id") != item_id:
            raise PersistenceError("draft item identity does not match")
        if "revision_source" in record:
            source = record["revision_source"]
            if (not isinstance(source, dict) or set(source) != {"kind", "version", "sha256", "identity"}
                    or source["kind"] not in ("accepted", "needs_review", "prediction")
                    or not isinstance(source["version"], str) or not source["version"].strip()
                    or len(source["version"]) > 128
                    or any(not isinstance(source[k], str) or not re.fullmatch(r"[a-f0-9]{64}", source[k])
                           for k in ("sha256", "identity"))):
                raise PersistenceError("revision draft source is invalid")
        fingerprint = record.get("source_sha256")
        if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
            raise PersistenceError("draft source fingerprint is invalid")
        if source_sha256 is not None and record.get("source_sha256") != source_sha256:
            raise PersistenceError("draft source image fingerprint changed")
        mask = record.get("mask")
        if not isinstance(mask, dict) or mask.get("path") != f"{identifier}.mask.png":
            raise PersistenceError("draft mask metadata is missing")
        digest = mask.get("sha256")
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise PersistenceError("draft mask hash is invalid")
        if any(type(mask.get(key)) is not int or mask[key] < 1 for key in ("height", "width")):
            raise PersistenceError("draft mask dimensions are invalid")
        path = sidecar.parent / mask["path"]
        _regular_file(path)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise PersistenceError("draft mask payload is missing") from exc
        if _sha256_bytes(data) != digest:
            raise PersistenceError("draft mask hash mismatch")
        try:
            with Image.open(BytesIO(data)) as image:
                if image.format != "PNG" or image.size != (mask["width"], mask["height"]):
                    raise PersistenceError("draft mask dimensions or format do not match metadata")
                image.verify()
        except (OSError, ValueError) as exc:
            raise PersistenceError("draft mask payload is unreadable") from exc
        return record

    def inspect(self, *, dataset_id: str, item_id: str) -> list[dict[str, Any]]:
        item_dir = self._item_dir(dataset_id, item_id)
        records: list[dict[str, Any]] = []
        for sidecar in sorted(item_dir.glob("*.json"), key=lambda p: p.lstat().st_mtime_ns, reverse=True):
            try:
                record = self._validate(sidecar, dataset_id=dataset_id, item_id=item_id)
                records.append({
                    "draft_id": record["draft_id"], "valid": True, "revision": record.get("revision"),
                    **({"revision_draft": True} if record.get("revision_source") else {}),
                })
            except PersistenceError as exc:
                records.append({"draft_id": sidecar.stem, "valid": False, "error": str(exc)})
        return records

    def load(self, *, dataset_id: str, item_id: str, draft_id: str | None = None, source_sha256: str | None = None) -> dict[str, Any]:
        item_dir = self._item_dir(dataset_id, item_id)
        candidates = [item_dir / f"{_draft_id(draft_id)}.json"] if draft_id is not None else sorted(
            item_dir.glob("*.json"), key=lambda p: p.lstat().st_mtime_ns, reverse=True
        )
        first_error: PersistenceError | None = None
        for sidecar in candidates:
            if not sidecar.exists() and not sidecar.is_symlink():
                continue
            try:
                return self._validate(sidecar, source_sha256=source_sha256, dataset_id=dataset_id, item_id=item_id)
            except PersistenceError as exc:
                first_error = first_error or exc
                if draft_id:
                    raise
        if first_error is not None and source_sha256 is not None:
            raise first_error
        raise PersistenceError("no valid resumable draft found")

    def load_with_mask(
        self,
        *,
        dataset_id: str,
        item_id: str,
        draft_id: str | None = None,
        source_sha256: str | None = None,
    ) -> tuple[dict[str, Any], np.ndarray]:
        """Load a verified sidecar and its mask payload as one pair.

        The sidecar is validated before the mask is decoded; callers can
        therefore never restore a mask whose hash or source fingerprint does
        not match the commit marker.
        """
        record = self.load(
            dataset_id=dataset_id,
            item_id=item_id,
            draft_id=draft_id,
            source_sha256=source_sha256,
        )
        item_dir = self._item_dir(dataset_id, item_id)
        return record, self._decode_mask(item_dir, record)

    @staticmethod
    def _decode_mask(item_dir: Path, record: dict[str, Any]) -> np.ndarray:
        path = item_dir / record["mask"]["path"]
        _regular_file(path)
        try:
            data = path.read_bytes()
            if _sha256_bytes(data) != record["mask"]["sha256"]:
                raise PersistenceError("draft mask hash mismatch")
            with Image.open(BytesIO(data)) as image:
                mask = np.asarray(image.convert("L"), dtype=np.uint8) > 127
        except (OSError, ValueError) as exc:
            raise PersistenceError("draft mask payload is unreadable") from exc
        expected_shape = (int(record["mask"]["height"]), int(record["mask"]["width"]))
        if mask.shape != expected_shape:
            raise PersistenceError("draft mask dimensions do not match metadata")
        return np.ascontiguousarray(mask, dtype=np.bool_)

    def discard_resumable(self, *, dataset_id: str, item_id: str,
                          checkpoint_validator: Callable[[dict[str, Any], np.ndarray], bool] | None = None) -> int:
        """Remove only fully verified checkpoints after durable terminal publication.

        Legacy, unknown, corrupt, or not provably restorable drafts are retained.
        This does not replace the explicit user-requested ``discard`` operation.
        """
        if checkpoint_validator is None:
            return 0
        item_dir = self._item_dir(dataset_id, item_id)
        removed = 0
        for sidecar in item_dir.glob("*.json"):
            try:
                record = self._validate(sidecar, dataset_id=dataset_id, item_id=item_id)
                mask = self._decode_mask(item_dir, record)
                if not _can_retire(record, mask, checkpoint_validator):
                    continue
                record = self._validate(sidecar, dataset_id=dataset_id, item_id=item_id)
                mask = self._decode_mask(item_dir, record)
                if not _can_retire(record, mask, checkpoint_validator):
                    continue
                sidecar.unlink()
                (item_dir / record["mask"]["path"]).unlink()
                removed += 1
            except (OSError, PersistenceError):
                continue
        return removed

    def discard(self, *, dataset_id: str, item_id: str, draft_id: str | None = None) -> int:
        item_dir = self._item_dir(dataset_id, item_id)
        removed = 0
        sidecars = [item_dir / f"{_draft_id(draft_id)}.json"] if draft_id is not None else list(item_dir.glob("*.json"))
        validated: list[tuple[Path, dict[str, Any]]] = []
        for sidecar in sidecars:
            if not sidecar.exists() and not sidecar.is_symlink():
                continue
            validated.append((sidecar, self._validate(sidecar, dataset_id=dataset_id, item_id=item_id)))
        for sidecar, record in validated:
            record = self._validate(sidecar, dataset_id=dataset_id, item_id=item_id)
            sidecar.unlink()
            (item_dir / record["mask"]["path"]).unlink()
            removed += 1
        return removed
