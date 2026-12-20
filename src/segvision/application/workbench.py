"""Bounded, read-only comparison queries and revision source validation."""

from __future__ import annotations

import hashlib
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
from PIL import Image

from segvision.adapters.mask_comparison import MaskSource, read_pair
from segvision.adapters.png_sidecar import _storage_key
from segvision.application.datasets import Dataset, open_dataset_file
from segvision.application.errors import ProtocolError
from segvision.application.mask_comparison import compare_masks

if TYPE_CHECKING:
    from segvision.application.service import DesktopApplication, DesktopSession


@dataclass(frozen=True)
class Comparison:
    identifier: str
    pair_hash: str
    revision: int
    grant_id: str
    expires: float


def _check_source(dataset: Dataset, sess: DesktopSession) -> None:
    try:
        with open_dataset_file(dataset.root, sess.item.path) as stream, Image.open(stream) as image:
            if image.size != (sess.image.shape[1], sess.image.shape[0]) or not np.array_equal(
                np.asarray(image.convert("RGB")), sess.image
            ):
                raise ProtocolError("revision_conflict", "原圖內容已變更，請重新開啟。")
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ProtocolError("validation_failed", "原圖無法驗證，請重新授權資料夾。") from exc


def _checked_dataset(
    app: DesktopApplication, sess: DesktopSession, *, local_edit: bool = False,
) -> Dataset:
    # A handoff owns exactly one temporary image. Only the bound editor may
    # repair it. Comparison and revision drafts still require a real dataset.
    task = app._annotation_handoff
    if task and task.dataset_id == sess.dataset_id and (
        not local_edit or task.session_id != sess.protocol_session_id
        or task.task_id != sess.dataset_grant or task.awaiting_label_choice
        or sess.item.path.parent != Path(task.directory.name).resolve()
    ):
        raise ProtocolError("unauthorized", "目前交接無法使用這項操作。")
    dataset = app._datasets.get(sess.dataset_id)
    if (
        not dataset
        or not any(item is sess.item for item in dataset.items)
        or app._dataset_grants.get(sess.dataset_id) != sess.dataset_grant
        or not dataset.root.is_dir()
        or dataset.root.resolve() != dataset.root
    ):
        raise ProtocolError("unauthorized", "圖片資料夾授權已失效，請重新開啟。")
    return dataset


def comparison_query(
    app: DesktopApplication,
    sess: DesktopSession,
    base_revision: int,
    cancelled: Callable[[], bool],
) -> dict[str, Any]:
    sid = sess.protocol_session_id
    dataset = _checked_dataset(app, sess)
    with sess.mutation_lock:
        app._require_revision(sess, base_revision, allow_pending_draft=True)
        query = uuid.uuid4().hex
        sess.comparison_query = query
        core, class_id = sess.core, sess.class_id
        candidate = core.selected_candidate if core else None

    def check() -> None:
        if cancelled():
            raise ProtocolError("stale_job", "已取消遮罩比較。")
        if (
            app._datasets.get(sess.dataset_id) is not dataset
            or app._dataset_grants.get(sess.dataset_id) != sess.dataset_grant
        ):
            raise ProtocolError("unauthorized", "資料夾授權已變更。")
        if (
            sess.closed
            or sess.comparison_query != query
            or sess.core is not core
            or sess.class_id != class_id
            or (
                core
                and (core.revision != base_revision or core.selected_candidate is not candidate)
            )
        ):
            raise ProtocolError("stale_job", "比較結果已過期。")

    check()
    _check_source(dataset, sess)
    pair = read_pair(
        dataset.root, image_id=sess.item.image_id, class_id=class_id, source=sess.image, check=check
    )
    # Keep uncommitted assets private to this query. A cancelled or superseded
    # render must not dispose of a newer query's tokens or leak its own.
    with ExitStack() as rollback:
        tokens: list[str] = []

        def token(mask: np.ndarray) -> str:
            check()
            key = app.assets.put_mask(mask, session_id=sid, revision=base_revision)
            rollback.callback(app.assets.discard, key)
            tokens.append(key)
            return key

        def source(value: MaskSource) -> dict[str, str]:
            return {"mask_token": token(value.mask), "sha256": value.sha256, "version": value.version}

        metrics = None
        if pair.reference is not None:
            metrics, fp, fn = compare_masks(pair.prediction.mask, pair.reference.mask, check=check)
            metrics.update(fp_token=token(fp), fn_token=token(fn))
        result = {
            "comparison_id": query,
            "image_id": sess.item.image_id,
            "class_id": class_id,
            "source_sha256": hashlib.sha256(sess.image.tobytes()).hexdigest(),
            "prediction": source(pair.prediction),
            "reference": source(pair.reference) if pair.reference else None,
            "metrics": metrics,
        }
        with sess.mutation_lock:
            check()
            sess.comparison = Comparison(
                query, pair.identity, base_revision, sess.dataset_grant, time.monotonic() + 900
            )
            previous, sess.comparison_tokens = sess.comparison_tokens, tuple(tokens)
            rollback.pop_all()
        for key in previous:
            app.assets.discard(key)
        return result


def revision_source(
    app: DesktopApplication,
    sess: DesktopSession,
    comparison_id: str | None,
    output_root: str | None,
) -> tuple[np.ndarray, dict[str, Any]]:
    ds = _checked_dataset(app, sess)
    _check_source(ds, sess)
    if comparison_id is not None:
        current = sess.comparison
        if (
            not current
            or comparison_id != current.identifier
            or comparison_id != sess.comparison_query
            or current.revision != 0
            or current.grant_id != sess.dataset_grant
            or current.expires <= time.monotonic()
        ):
            raise ProtocolError("revision_conflict", "比較結果已過期或不屬於目前影像。")

        def validate_grant() -> None:
            _checked_dataset(app, sess)

        pair = read_pair(
            ds.root,
            image_id=sess.item.image_id,
            class_id=sess.class_id,
            source=sess.image,
            check=validate_grant,
        )
        if pair.identity != current.pair_hash:
            raise ProtocolError("revision_conflict", "配對資料已變更，請重新比較。")
        return pair.prediction.mask, {
            "kind": "prediction",
            "version": pair.prediction.version,
            "sha256": pair.prediction.sha256,
            "identity": pair.identity,
        }
    if (
        not output_root
        or not sess.saved_annotation
        or sess.saved_annotation[1] is None
        or not sess.saved_source
        or Path(output_root).resolve() != sess.saved_output
        or not Path(output_root).is_dir()
    ):
        raise ProtocolError("unauthorized", "請使用開啟原標註時的儲存資料夾授權。")
    # Re-read via the verified loaders into detached state so a changed or
    # corrupt sidecar cannot replace what the operator is currently viewing.
    verified = replace(sess, saved_source=None)
    current_saved = app._load_saved_annotation(verified, output_root)
    if (
        current_saved is None
        or current_saved[1] is None
        or verified.saved_source != sess.saved_source
        or not np.array_equal(current_saved[1], sess.saved_annotation[1])
    ):
        raise ProtocolError("revision_conflict", "原標註已變更或沒有可修訂的遮罩。")
    _checked_dataset(app, sess)
    return current_saved[1], dict(sess.saved_source)


def require_new_destination(sess: DesktopSession, output_root: str | None) -> None:
    if not sess.revision_source:
        return
    if not output_root:
        raise ProtocolError("unauthorized", "修訂草稿需另選儲存資料夾。")
    base = Path(output_root)
    key = f"{_storage_key(sess.item.image_id)}.json"
    for path in (base / key, base / "review" / key):
        if path.is_symlink() or path.exists():
            raise ProtocolError(
                "validation_failed", "已有標註，請更換儲存資料夾另存，原始版本將保留。"
            )
