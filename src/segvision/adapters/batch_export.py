"""Publish verified copies of accepted pairs as one no-clobber local directory."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from segvision.application.datasets import open_dataset_file
from segvision.application.errors import ProtocolError

from .png_sidecar import AcceptedStore, PersistedPair


def validate_destination(origin: Path, destination: Path) -> None:
    if (
        not destination.is_dir()
        or destination.resolve() != destination
        or origin.resolve() != origin
        or origin.is_relative_to(destination)
        or destination.is_relative_to(origin)
        or any(destination.iterdir())
    ):
        raise ValueError("請另選與來源不重疊的空資料夾。")


def _digest(path: Path) -> str:
    with open_dataset_file(path.parent, path) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass(frozen=True)
class ExportEntry:
    item_id: str
    pair: PersistedPair
    sidecar_hash: str
    mask_hash: str

    @classmethod
    def read(cls, item_id: str, pair: PersistedPair) -> ExportEntry:
        return cls(item_id, pair, _digest(pair.sidecar_path), _digest(pair.mask_path))


def _publish(stage: Path, final: Path) -> None:
    # POSIX rename() replaces empty directories. Refuse that race even if an
    # unrelated directory appeared after the last destination check.
    if os.name == "nt":
        stage.rename(final)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    source, target = os.fsencode(stage), os.fsencode(final)
    if sys.platform == "darwin":
        result = libc.renamex_np(source, target, 4)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, source, -100, target, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError("此平台沒有安全的獨佔目錄發布操作。")
    if result:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def export_pairs(
    origin: Path,
    destination: Path,
    batch_id: str,
    items: Sequence[ExportEntry],
    excluded: list[dict[str, str]],
    *,
    check: Callable[[str], None] = lambda _: None,
    guard: AbstractContextManager[Any] | None = None,
) -> dict[str, Any]:
    if not items or not re.fullmatch("[a-zA-Z0-9_-]+", batch_id):
        raise ValueError("沒有合法匯出項目。")
    check("prepare")
    validate_destination(origin, destination)
    final = destination / ("segvision-" + batch_id)
    stage = Path(tempfile.mkdtemp(prefix=".segvision-", dir=destination))
    stage_identity = stage.stat()
    rows = []
    staged_markers = []
    try:
        for item in items:
            check("copy")
            pair = item.pair
            if not re.fullmatch("[a-zA-Z0-9_-]+", item.item_id) or any(
                p.parent != origin or p.is_symlink() or p.stat().st_nlink != 1
                for p in (pair.sidecar_path, pair.mask_path)
            ):
                raise ValueError("匯出檔案身分不符。")
            base = stage / item.item_id
            base.mkdir()
            row = {"item_id": item.item_id, "class_id": pair.sidecar["class_id"]}
            for name, path, expected in [
                ("mask", pair.mask_path, item.mask_hash),
                ("sidecar", pair.sidecar_path, item.sidecar_hash),
            ]:
                final_path = base / path.name
                target = final_path
                if name == "sidecar":
                    target = base / (path.name + ".pending")
                    staged_markers.append((target, final_path))
                with open_dataset_file(origin, path) as src, target.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                if _digest(target) != expected:
                    raise ValueError("匯出來源已變更。")
                row[name] = final_path.relative_to(stage).as_posix()
                row[name + "_sha256"] = expected
            check("verify")
            loaded = AcceptedStore(base, read_only=True)._load_pair(staged_markers[-1][0])
            if (
                loaded is None
                or loaded.sidecar != pair.sidecar
                or loaded.mask_path.name != pair.mask_path.name
            ):
                raise ValueError("匯出複驗失敗。")
            rows.append(row)
        receipt = {
            "folder": final.name,
            "manifest": "manifest.json",
            "exported": len(rows),
            "excluded": len(excluded),
        }
        manifest = {
            "schema_version": 1,
            "batch_id": batch_id,
            "items": rows,
            "excluded": excluded,
            "counts": {"exported": len(rows), "excluded": len(excluded)},
        }
        manifest_path = stage / "manifest.json.pending"
        staged_markers.append((manifest_path, stage / "manifest.json"))
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if json.loads(manifest_path.read_bytes()) != manifest:
            raise OSError("清單驗證失敗。")
        with guard if guard is not None else nullcontext():
            check("publish")
            if (
                stage.resolve() != stage
                or not os.path.samestat(stage_identity, stage.stat())
                or set(destination.iterdir()) != {stage}
            ):
                raise ValueError("目的地已變更。")
            # Only complete, re-read pairs receive a loadable marker, and only
            # inside this exclusive publication barrier.
            for pending, target in staged_markers:
                if pending.resolve() != pending or target.exists() or target.is_symlink():
                    raise ValueError("暫存檔案已變更。")
                pending.rename(target)
            _publish(stage, final)
        return receipt
    finally:
        if stage.exists():
            try:
                check("cleanup")
                if stage.resolve() != stage or not os.path.samestat(stage_identity, stage.stat()):
                    raise PermissionError
                shutil.rmtree(stage)
            except (PermissionError, ProtocolError, OSError) as exc:
                raise ProtocolError(
                    "unauthorized", "匯出未發布，授權或暫存區已變動，請檢查目的地並清理私有暫存。"
                ) from exc
