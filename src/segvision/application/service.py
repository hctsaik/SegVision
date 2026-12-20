"""Desktop application service: protocol sessions over existing core."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from segvision.adapters.drafts import DraftStore
from segvision.adapters.labelme import (
    clean_mask_for_polygon,
    labelme_dict,
    preview_mask,
    rasterize_labelme,
)
from segvision.adapters.png_sidecar import AcceptedStore, ReviewStore, _storage_key
from segvision.adapters.yolo_review import write_yolo_review
from segvision.application.config import QA_THRESHOLDS
from segvision.application.qa import RepairRegion, analyze_mask, repair_regions
from segvision.core.api import AnnotationSession, SegVisionEngine
from segvision.core.candidate_policy import uncertainty
from segvision.core.errors import PersistenceError, SegVisionError
from segvision.core.geometry import CropContext, reconstruct_full_mask, validate_roi
from segvision.core.recipe import CVRecipe
from segvision.gui.controller import AnnotationController, WorkflowState
from segvision.prototype import PrototypeStore
from segvision.runtime.jobs import Job, JobResult, JobRunner

from .assets import AssetStore
from .backend import default_backend
from .datasets import (
    Dataset,
    DatasetItem,
    open_dataset,
    open_dataset_file,
    read_gold,
    read_item_image,
)
from .errors import ProtocolError, map_exception
from .explorer import Explorer, identity
from .local_edits import LocalPlan, clear_local
from .local_proposals import LocalJob
from .lookahead import ImageLookahead
from .protocol import EVENT_KINDS, PROTOCOL_VERSION, event_validator
from .workbench import Comparison, comparison_query, require_new_destination, revision_source

_TERMINAL = {WorkflowState.ACCEPTED, WorkflowState.NEEDS_REVIEW}
REPAIR_TTL_S = 120.0
ANNOTATION_IMAGE_LIMIT = 32 * 1024 * 1024
ANNOTATION_METADATA_LIMIT = 1024 * 1024


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class PendingRepair:
    preview_id: str
    expires_at: float
    params: dict[str, Any]
    token: str


@dataclass
class DesktopSession:
    protocol_session_id: str
    dataset_id: str
    item: DatasetItem
    image: np.ndarray
    class_id: str
    recipe_id: str | None = None
    workflow_state: WorkflowState = WorkflowState.IMAGE_OPEN
    revision: int = 0
    core: AnnotationSession | None = None
    controller: AnnotationController | None = None
    acknowledged: list[str] = field(default_factory=list)
    job_id: str | None = None
    job_kind: str | None = None
    job_status: str | None = None
    persist: dict[str, Any] = field(default_factory=dict)
    last_error: str | None = None
    closed: bool = False
    output_root: str | None = None
    saved_annotation: tuple[str, np.ndarray | None] | None = None
    saved_source: dict[str, Any] | None = None
    saved_output: Path | None = None
    revision_source: dict[str, Any] | None = None
    revision_request: tuple[str, str | None, int] | None = None
    review_reason: str | None = None
    dataset_grant: str = ""
    comparison: Comparison | None = None
    comparison_query: str | None = None
    comparison_tokens: tuple[str, ...] = ()
    prototype_status: dict[str, Any] | None = None
    local_plan: LocalPlan | None = None
    local_job: LocalJob | None = None
    local_timer: threading.Timer | None = field(default=None, repr=False, compare=False)
    local_requests: dict[str, bytes] = field(default_factory=dict)
    pending_repair: PendingRepair | None = None
    repair_requests: dict[str, tuple[str, int]] = field(default_factory=dict)
    mutation_lock: Any = field(default_factory=threading.Lock, repr=False, compare=False)


@dataclass
class AnnotationHandoff:
    task_id: str
    dataset_id: str
    session_id: str
    name: str
    directory: tempfile.TemporaryDirectory[str]
    imported_candidate_id: str | None = None
    awaiting_label_choice: bool = False


def _exclusive_session_mutation(method):
    """Admit one mutation per session, including revision check and job startup."""
    @wraps(method)
    def guarded(self, session_id, *args, **kwargs):
        sess = self.get_session(session_id)
        if not sess.mutation_lock.acquire(blocking=False):
            raise ProtocolError("validation_failed", "標註操作仍在執行，請等候完成後再操作。")
        try:
            if self._sessions.get(session_id) is not sess:
                raise ProtocolError("not_found", "session not found")
            return method(self, session_id, *args, **kwargs)
        finally:
            sess.mutation_lock.release()
    return guarded


def _exclusive_optional_session_mutation(method):
    """Protect draft restoration when it replaces an existing session."""
    @wraps(method)
    def guarded(self, *args, **kwargs):
        session_id = kwargs.get("session_id")
        if not session_id:
            return method(self, *args, **kwargs)
        sess = self.get_session(session_id)
        if not sess.mutation_lock.acquire(blocking=False):
            raise ProtocolError("validation_failed", "標註操作仍在執行，請等候完成後再操作。")
        try:
            if self._sessions.get(session_id) is not sess:
                raise ProtocolError("not_found", "session not found")
            if sess.job_status == "running":
                raise ProtocolError("validation_failed", "標註計算仍在執行，請等候完成後再操作。")
            return method(self, *args, **kwargs)
        finally:
            sess.mutation_lock.release()
    return guarded


class DesktopApplication:
    def __init__(
        self,
        *,
        actor: str = "interactive_user",
        prefer_real: bool = False,
        lazy_real: bool = False,
    ) -> None:
        self.actor = actor
        self._lazy_real = bool(lazy_real)
        self._real_ready = threading.Event()
        self.assets = AssetStore()
        self._lookahead = ImageLookahead()
        self.jobs = JobRunner(max_workers=1)
        self._lock = threading.RLock()
        if lazy_real:
            self.backend, self.setup = default_backend(prefer_real=False)
            self.setup = {
                **self.setup,
                "setup_state": "loading_model",
                "name": "fake",
            }
            self.engine = SegVisionEngine(self.backend)
            threading.Thread(
                target=self._load_real_backend,
                name="segvision-load-mobilesam",
                daemon=True,
            ).start()
        else:
            self.backend, self.setup = default_backend(prefer_real=prefer_real)
            self.engine = SegVisionEngine(self.backend)
            self._real_ready.set()
        self._datasets: dict[str, Dataset] = {}
        self._batch_workspaces: dict[str, Any] = {}
        self._dataset_explorers: dict[str, Explorer] = {}
        self._dataset_grants: dict[str, str] = {}
        self._sessions: dict[str, DesktopSession] = {}
        self._idempotency: dict[tuple[str, str], dict[str, Any]] = {}
        self._events: list[dict[str, Any]] = []
        self._event_wait = threading.Event()
        self._subscribers: list[Callable[[dict[str, Any]], None]] = []
        self._tokens: dict[str, Job] = {}
        self.prototype = PrototypeStore()
        self._draft_stores: dict[str, DraftStore] = {}
        # Output grants are host-resolved and may live outside the dataset;
        # retain only the opaque per-dataset association for work-queue scans.
        self._output_roots: dict[str, str] = {}
        self._labels_by_dataset: dict[str, tuple[dict[str, str], ...]] = {}
        self._annotation_handoff: AnnotationHandoff | None = None

    def _load_real_backend(self) -> None:
        try:
            backend, setup = default_backend(prefer_real=True)
            with self._lock:
                self.backend = backend
                self.setup = dict(setup)
                self.engine = SegVisionEngine(self.backend)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.setup = {
                    **self.setup,
                    "setup_state": "model_unavailable",
                    "diagnostic": type(exc).__name__,
                }
        finally:
            self._real_ready.set()

    def _await_real_backend(self) -> None:
        """Block only SAM paths. Folder open / listing must not call this."""
        if not self._lazy_real:
            return
        self._real_ready.wait(180)

    def health(self) -> dict[str, Any]:
        with self._lock:
            setup = dict(self.setup)
        loading = self._lazy_real and not self._real_ready.is_set()
        return {
            "protocol_version": PROTOCOL_VERSION,
            "ready": True,
            "backend": {
                "name": setup["name"],
                "approved": bool(setup.get("approved", True)),
                "approval_scope": setup.get("approval_scope"),
                "release_approved": bool(setup.get("release_approved", False)),
                "capabilities": {
                    "box": True,
                    "point": True,
                    "cpu_only": True,
                },
            },
            "setup_state": "loading_model" if loading else setup.get("setup_state", "ready"),
            "setup_diagnostic": setup.get("diagnostic"),
            "cpu_only": True,
            "model_loading": loading,
        }

    def subscribe(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._subscribers.append(fn)

    def events_since(self, index: int) -> tuple[list[dict[str, Any]], int]:
        with self._lock:
            return list(self._events[index:]), len(self._events)

    def wait_event(self, timeout: float = 1.0) -> None:
        self._event_wait.wait(timeout)
        self._event_wait.clear()

    def _emit(self, **payload: Any) -> None:
        event = {
            "event_id": uuid.uuid4().hex,
            "request_id": payload.get("request_id") or "system",
            "job_id": payload.get("job_id") or "none",
            "session_id": payload.get("session_id") or "none",
            "revision": int(payload.get("revision") or 0),
            "kind": payload["kind"],
            "timestamp": _now(),
            "progress": payload.get("progress"),
            "message": payload.get("message"),
            "error_code": payload.get("error_code"),
            "protocol_version": PROTOCOL_VERSION,
            "operation": payload.get("operation"),
            "draft_state": payload.get("draft_state"),
            "payload": payload.get("payload"),
        }
        if event["kind"] not in EVENT_KINDS:
            raise ProtocolError("validation_failed", "unknown event kind")
        event_validator().validate(event)
        with self._lock:
            self._events.append(event)
        self._event_wait.set()
        for fn in list(self._subscribers):
            fn(event)

    def _replay(self, session_id: str | None, request_id: str | None) -> dict[str, Any] | None:
        if not session_id or not request_id:
            return None
        return self._idempotency.get((session_id, request_id))

    def _clear_repair(self, sess: DesktopSession) -> None:
        clear_local(self, sess)
        if sess.pending_repair is not None:
            self.assets.discard(sess.pending_repair.token)
            sess.pending_repair = None

    def _remember(self, session_id: str, request_id: str, body: dict[str, Any]) -> None:
        sess = self._sessions.get(session_id)
        if sess is not None:
            self._clear_repair(sess)
        if sess is not None and sess.core is not None and sess.workflow_state not in _TERMINAL:
            self._autosave(sess, body)
        self._idempotency[(session_id, request_id)] = body

    def _draft_store(self, sess: DesktopSession) -> DraftStore:
        key = sess.dataset_id
        store = self._draft_stores.get(key)
        if store is None:
            store = DraftStore(self._datasets[sess.dataset_id].root)
            self._draft_stores[key] = store
        return store

    def _autosave(self, sess: DesktopSession, body: dict[str, Any]) -> None:
        core = sess.core
        if core is None:
            return
        mask = core.composited_mask
        if mask is None:
            return
        full = reconstruct_full_mask(mask, core.context)
        full[core.locked_foreground_full] = True
        full[core.locked_background_full] = False
        sess.persist["draft"] = {"state": "flushing", "dirty": True, "revision": core.revision}
        payload: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "revision": core.revision,
            "class_id": sess.class_id,
            "image_id": sess.item.image_id,
            "roi_xyxy": list(core.context.user_roi_full),
            "crop_rect_xyxy": list(core.context.crop_rect_full),
            "prompt_points": [p.to_dict(include_id=True) for p in core.prompt_points],
            "locked_region_ids": [r.region_id for r in core.frozen_regions],
            "operation_history": list(core.operation_history),
            "history": {
                "past_depth": len(getattr(core, "_undo", ())),
                "future_depth": len(getattr(core, "_redo", ())),
            },
            "model": self.setup.get("name"),
            "ancestry": core.selected_candidate.provenance.to_dict()
            if core.selected_candidate is not None
            else None,
        }
        if sess.revision_source:
            payload["revision_source"] = dict(sess.revision_source)
        try:
            from segvision.core.draft_checkpoint import (
                dump_checkpoint,
                validate_checkpoint_for_save,
            )

            if sess.controller is None or sess.workflow_state not in {
                WorkflowState.PROPOSAL_READY, WorkflowState.REFINED_READY,
                WorkflowState.LOCAL_EDITING, WorkflowState.MANUAL_EMPTY,
            }:
                raise ValueError("only stable annotation states can be saved as resumable drafts")
            payload["checkpoint"] = dump_checkpoint(
                core, workflow=sess.workflow_state.value, acknowledged=list(sess.acknowledged),
                brush_mode=sess.controller._brush_mode,
            )
            validate_checkpoint_for_save(core, payload["checkpoint"], full)
            record = self._draft_store(sess).save(
                dataset_id=sess.dataset_id,
                item_id=sess.item.item_id,
                source_sha256=getattr(core, "_source_sha256", ""),
                payload=payload,
                mask=full,
            )
            sess.persist["draft"] = {
                "state": "saved",
                "dirty": False,
                "resumable": True,
                "draft_id": record["draft_id"],
                "revision": core.revision,
                **({"source": dict(sess.revision_source)} if sess.revision_source else {}),
            }
            body["draft"] = dict(sess.persist["draft"])
        except Exception as exc:  # noqa: BLE001
            sess.persist["draft"] = {"state": "failed", "dirty": True, "error": str(exc)}
            body["draft"] = dict(sess.persist["draft"])

    def open_dataset(self, *, grant_id: str, resolved_path: str, identity_root: str | None = None) -> dict[str, Any]:
        if not resolved_path:
            raise ProtocolError("unauthorized", "host must resolve the dataset grant")
        ds = open_dataset(resolved_path, grant_id=grant_id, identity_root=identity_root)
        self._lookahead.clear()
        old_workspace = self._batch_workspaces.pop(ds.dataset_id, None)
        if old_workspace is not None:
            old_workspace.close()
        old_explorer = self._dataset_explorers.pop(ds.dataset_id, None)
        if old_explorer is not None:
            old_explorer.clear()
        self._datasets[ds.dataset_id] = ds
        self._dataset_grants[ds.dataset_id] = grant_id
        self._labels_by_dataset[ds.dataset_id] = ds.labels
        return {
            "dataset_id": ds.dataset_id,
            "display_name": ds.display_name,
            "item_count": len(ds.items),
            "class_id": ds.class_id,
            "labels": [dict(label) for label in ds.labels],
        }

    def open_annotation_handoff(self, *, task_id: str, name: str, image: bytes, annotation: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(task_id, str) or not re.fullmatch(r"[0-9a-f]{32}", task_id):
            raise ProtocolError("validation_failed", "影像交接識別碼無效。")
        if (
            not isinstance(name, str) or not name or len(name) > 255 or name in {".", ".."}
            or any(char in "/\\" or ord(char) < 32 for char in name)
        ):
            raise ProtocolError("validation_failed", "影像必須使用單一檔名。")
        if not isinstance(annotation, dict) or not isinstance(annotation.get("shapes"), list):
            raise ProtocolError("validation_failed", "交接的 LabelMe 標註無效。")
        if not image or len(image) > ANNOTATION_IMAGE_LIMIT:
            raise ProtocolError("validation_failed", "交接影像大小超過 32 MB。")
        try:
            with Image.open(io.BytesIO(image)) as picture:
                suffix = {"PNG": ".png", "JPEG": ".jpg"}.get(picture.format or "")
                if suffix is None or picture.width * picture.height > 24_000_000:
                    raise ValueError("format or dimensions")
                width, height = picture.size
                picture.verify()
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise ProtocolError("validation_failed", "交接影像須為不超過 2400 萬像素的有效 PNG 或 JPEG。") from exc
        if (
            type(annotation.get("imageWidth")) is not int or type(annotation.get("imageHeight")) is not int
            or (annotation["imageWidth"], annotation["imageHeight"]) != (width, height)
        ):
            raise ProtocolError("validation_failed", "交接的標註與影像尺寸不一致。")

        with self._lock:
            if self._annotation_handoff:
                raise ProtocolError("validation_failed", "請先完成目前的 Annotation 交接。")
            directory = tempfile.TemporaryDirectory(prefix="segvision-annotation-")
            dataset: dict[str, Any] | None = None
            snapshot: dict[str, Any] | None = None
            try:
                path = Path(directory.name) / f"image{suffix}"
                path.write_bytes(image)
                document = {**annotation, "imagePath": path.name, "imageData": None}
                path.with_suffix(".json").write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
                dataset = self.open_dataset(grant_id=task_id, resolved_path=directory.name)
                ds = self._datasets[dataset["dataset_id"]]
                item = ds.items[0]
                snapshot = self.create_session(dataset_id=ds.dataset_id, item_id=item.item_id, request_id=task_id)
                labels: list[str] = []
                if document["shapes"]:
                    imported = self.labelme_import(snapshot["protocol_session_id"], None, use_sidecar=True, preserve_label=True)
                    snapshot = imported.get("snapshot") or snapshot
                    labels = imported.get("choose_label", [])
                self._annotation_handoff = AnnotationHandoff(
                    task_id, ds.dataset_id, snapshot["protocol_session_id"], name, directory,
                    snapshot.get("selected_candidate_id"), bool(labels),
                )
                return {
                    "dataset_id": ds.dataset_id,
                    "item": {
                        "item_id": item.item_id,
                        "image_id": item.image_id,
                        "display_name": name,
                        "class_id": item.class_id,
                        "status": "unstarted",
                    },
                    "snapshot": snapshot,
                    "choose_label": labels,
                }
            except Exception:
                self._idempotency.pop(("create", task_id), None)
                if snapshot:
                    self._sessions.pop(snapshot["protocol_session_id"], None)
                if dataset:
                    self._remove_annotation_dataset(dataset["dataset_id"])
                directory.cleanup()
                raise

    def _remove_annotation_dataset(self, dataset_id: str) -> None:
        explorer = self._dataset_explorers.pop(dataset_id, None)
        if explorer is not None:
            explorer.clear()
        self._datasets.pop(dataset_id, None)
        self._dataset_grants.pop(dataset_id, None)
        self._labels_by_dataset.pop(dataset_id, None)
        self._draft_stores.pop(dataset_id, None)
        self._output_roots.pop(dataset_id, None)

    def dataset_explorer(self, ds: Dataset) -> Explorer:
        """One thumbnail budget for legacy lists and the full explorer."""
        with self._lock:
            grant = self._dataset_grants[ds.dataset_id]
            root_identity = identity(ds.root)[:2]

            def check() -> None:
                if (self._datasets.get(ds.dataset_id) is not ds
                        or self._dataset_grants.get(ds.dataset_id) != grant
                        or identity(ds.root)[:2] != root_identity):
                    raise ProtocolError("unauthorized", "資料集授權已失效。")

            check()
            if ds.dataset_id not in self._dataset_explorers:
                self._dataset_explorers[ds.dataset_id] = Explorer(ds, self.assets, check=check)
            return self._dataset_explorers[ds.dataset_id]

    def list_items(self, dataset_id: str, *, cursor: str | None = None, limit: int = 32) -> dict[str, Any]:
        ds = self._datasets.get(dataset_id)
        if ds is None:
            raise ProtocolError("not_found", "dataset not found")
        status_index = {
            record["item_id"]: record
            for record in self.work_status(dataset_id)["items"]
        }
        start = int(cursor or 0)
        page = ds.items[start : start + limit]
        items = []
        explorer = self.dataset_explorer(ds)
        for item in page:
            try:
                thumb = explorer.thumbnail(item)
            except ProtocolError as exc:
                if exc.code == "unauthorized":
                    raise
                thumb = None
            try:
                gold = read_gold(item)
            except (OSError, ValueError, Image.DecompressionBombError):
                gold = None
            gold_token = None
            if gold is not None:
                gold_token = self.assets.put_mask(
                    gold, session_id=f"dataset:{ds.dataset_id}", revision=0, check=explorer.check
                )
            items.append(
                {
                    "item_id": item.item_id,
                    "image_id": item.image_id,
                    "class_id": item.class_id,
                    "display_name": item.path.name,
                    "thumbnail_token": thumb,
                    "gold_mask_token": gold_token,
                    "status": status_index.get(item.item_id, {}).get("status", "unstarted"),
                }
            )
        nxt = start + limit if start + limit < len(ds.items) else None
        return {"items": items, "next_cursor": None if nxt is None else str(nxt)}

    def create_session(
        self, *, dataset_id: str, item_id: str, request_id: str, prototype_match: bool = False,
        output_root: str | None = None,
    ) -> dict[str, Any]:
        cached = self._idempotency.get(("create", request_id))
        if cached is not None:
            return cached
        ds = self._datasets.get(dataset_id)
        if ds is None:
            raise ProtocolError("not_found", "dataset not found")
        item = next((i for i in ds.items if i.item_id == item_id), None)
        if item is None:
            raise ProtocolError("not_found", "item not found")
        records = self.work_status(dataset_id, output_root=output_root)["items"]
        index = next(i for i, record in enumerate(records) if record["item_id"] == item_id)
        status = records[index]
        if status["status"] == "conflict-or-corrupt":
            raise ProtocolError("validation_failed", "既有標註資料損壞或衝突；請先備份並修復後重試。")
        check = self.dataset_explorer(ds).check
        image = self._lookahead.take(ds, item, check)
        if image is None:
            image = read_item_image(item)
        sid = uuid.uuid4().hex
        sess = DesktopSession(sid, dataset_id, item, image, item.class_id,
                              dataset_grant=self._dataset_grants[dataset_id])
        if status["draft"] and (status["status"] != "needs-review" or status.get("revision_draft")):
            # A fresh session must advertise the existing checkpoint before
            # prototype matching or editing can write another draft.
            sess.persist["draft"] = {"state": "available", "dirty": False, "resumable": True}
        elif output_root and status["status"] in {"accepted", "needs-review"}:
            sess.saved_annotation = self._load_saved_annotation(sess, output_root)
            sess.saved_output = Path(output_root).resolve()
        self._sessions[sid] = sess
        if prototype_match and not sess.persist and sess.saved_annotation is None:
            snap = self._match_prototype_and_maybe_lock(sess, request_id)
        else:
            snap = self.snapshot(sid)
        self._remember(sid, request_id, snap)
        self._idempotency[("create", request_id)] = snap
        # The UI still chooses the actual next item using its filters and draft guards.
        for i in range(index + 1, len(records)):
            if records[i]["status"] in {"unstarted", "draft"}:
                self._lookahead.prepare(ds, ds.items[i], check)
                break
        return snap

    def _load_saved_annotation(self, sess: DesktopSession, output_root: str) -> tuple[str, np.ndarray | None] | None:
        source_sha = hashlib.sha256(np.ascontiguousarray(sess.image).tobytes()).hexdigest()
        shape = sess.image.shape[:2]
        try:
            accepted = AcceptedStore(output_root, read_only=True)
            pair = accepted.load_for_image(sess.item.image_id)
            if pair is not None:
                metadata = pair.sidecar["image"]
                if metadata["source_sha256"] != source_sha or (metadata["height"], metadata["width"]) != shape:
                    raise PersistenceError("saved source image does not match")
                mask = accepted.load_mask(pair)
                if mask.shape != shape:
                    raise PersistenceError("saved mask shape does not match source")
                sess.class_id = pair.sidecar["class_id"]
                sess.saved_source = self._published_identity("accepted", pair.sidecar, "mask")
                return "accepted", mask

            review = ReviewStore(output_root, read_only=True)
            side = review.load_for_review(sess.item.image_id)
            if side is None:
                return None
            if side["source_sha256"] != source_sha:
                raise PersistenceError("saved source image does not match")
            sess.review_reason = side["reason"]
            draft = review.load_review_mask(side)
            if draft is None:
                return "needs_review", None
            roi = validate_roi(side["user_roi_full"], shape)
            crop = validate_roi(side["crop_rect_full"], shape)
            if not (crop[0] <= roi[0] < roi[2] <= crop[2] and crop[1] <= roi[1] < roi[3] <= crop[3]):
                raise PersistenceError("saved review ROI falls outside its crop")
            context = CropContext(shape[0], shape[1], roi, crop)
            sess.saved_source = self._published_identity("needs_review", side, "draft")
            return "needs_review", reconstruct_full_mask(draft, context)
        except (OSError, ValueError, PersistenceError) as exc:
            raise ProtocolError("validation_failed", "已儲存的標註與原圖不符或已損壞；請確認原圖與儲存資料夾。") from exc

    def get_session(self, session_id: str) -> DesktopSession:
        sess = self._sessions.get(session_id)
        if sess is None or sess.closed:
            raise ProtocolError("not_found", "session not found")
        return sess

    def snapshot(self, session_id: str) -> dict[str, Any]:
        return self._snapshot_for(self.get_session(session_id))

    def _snapshot_for(self, sess: DesktopSession) -> dict[str, Any]:
        session_id = sess.protocol_session_id
        core = sess.core
        controller = sess.controller
        revision = core.revision if core is not None else 0
        sess.revision = revision
        source = self.assets.put_rgb(
            sess.image, session_id=session_id, revision=revision, kind="source_image"
        )
        candidates = []
        selected = None
        user_roi = crop = None
        mask_token = None
        locked_foreground_token = None
        locked_background_token = None
        disagreement_mask_token = None
        crop_edge_risk_mask_token = None
        warnings_by_code: dict[str, dict[str, Any]] = {}
        first_locked = None
        prompt_points: list[dict[str, Any]] = []
        frozen_regions: list[dict[str, Any]] = []
        pass_index = 0
        if core is not None:
            context = core.context
            user_roi = list(context.user_roi_full)
            crop = list(context.crop_rect_full)
            first_locked = core.first_roi_locked_at
            prompt_points = [point.to_dict(include_id=True) for point in core.prompt_points]
            frozen_regions = [region.to_dict() for region in core.frozen_regions]
            pass_index = core.pass_index
            if core.locked_foreground_full.any():
                locked_foreground_token = self.assets.put_mask(
                    core.locked_foreground_full, session_id=session_id, revision=revision
                )
            if core.locked_background_full.any():
                locked_background_token = self.assets.put_mask(
                    core.locked_background_full, session_id=session_id, revision=revision
                )
            active_candidate = core.selected_candidate
            selected = active_candidate.candidate_id if active_candidate is not None else None
            shown = list(core.candidates[:3])
            # Undo and draft restore can expose older candidates ahead of the
            # active refinement. Keep its card and mask in the bounded snapshot.
            if active_candidate is not None and not any(c.candidate_id == selected for c in shown):
                shown = [*shown[:2], active_candidate]
            for c in shown:
                token = self.assets.put_mask(c.mask, session_id=session_id, revision=revision)
                if c.candidate_id == selected:
                    mask_token = token
                candidates.append(
                    {
                        "candidate_id": c.candidate_id,
                        "source": c.source.value,
                        "capabilities": {
                            "can_refine": c.can_refine,
                            "can_local_edit": c.can_local_edit,
                            "can_commit": c.can_commit,
                        },
                        "mask_token": token,
                        "quality": float(c.quality),
                        "warnings": [w.to_dict() for w in c.warnings],
                        # Candidate cards retain the v1 shape; point IDs live in the
                        # session-owned top-level prompt history used by deletion UI.
                        "prompt_points": [p.to_dict() for p in c.prompt_points],
                    }
                )
                for warning in c.warnings:
                    warnings_by_code.setdefault(warning.code, warning.to_dict())
            # Build the layers from the cards in this snapshot. Undo may restore
            # an active candidate not present in the original proposal.
            if shown and all(c.revision == revision and c.mask.shape == context.shape for c in shown):
                layers = uncertainty(shown, context.shape, context)
                if layers.disagreement_mask_roi.any():
                    disagreement_mask_token = self.assets.put_mask(
                        layers.disagreement_mask_roi, session_id=session_id, revision=revision
                    )
                if layers.crop_edge_risk_mask_roi.any():
                    crop_edge_risk_mask_token = self.assets.put_mask(
                        layers.crop_edge_risk_mask_roi, session_id=session_id, revision=revision
                    )
        persist = {key: value for key, value in sess.persist.items() if key != "path"}
        if core is None and sess.saved_annotation is not None:
            kind, saved_mask = sess.saved_annotation
            persist = {"kind": kind, "training_eligible": kind == "accepted"}
            if saved_mask is not None:
                mask_token = self.assets.put_mask(saved_mask, session_id=session_id, revision=revision)
        dataset = self._datasets.get(sess.dataset_id)
        if dataset is not None:
            try:
                with open_dataset_file(dataset.root, sess.item.path.with_suffix(".json")):
                    persist["has_labelme_sidecar"] = True
            except (OSError, ValueError, ProtocolError):
                pass  # The optional sidecar is absent, inaccessible or not a regular file.
        controls = (
            controller.controls
            if controller is not None
            else {
                "roi": True,
                "refine": False,
                "local_edit": False,
                "accept": False,
                "needs_review": False,
                "next": False,
                "fusion": False,
            }
        )
        controls["local_repair"] = bool(core and selected and controls["local_edit"]
                                        and sess.workflow_state not in _TERMINAL)
        controls["mask_comparison"] = bool(dataset and not (
            self._annotation_handoff and self._annotation_handoff.dataset_id == sess.dataset_id))
        controls["revision_draft"] = bool(
            core is None and sess.saved_annotation and sess.saved_annotation[1] is not None
            and sess.saved_annotation[1].any()
        )
        return {
            **({"review_reason": sess.review_reason} if sess.review_reason else {}),
            "protocol_session_id": session_id,
            "workflow_state": sess.workflow_state.value,
            "revision": revision,
            "image_id": sess.item.image_id,
            "class_id": sess.class_id if core is not None else None,
            "recipe_id": sess.recipe_id,
            "user_roi_full": user_roi,
            "crop_rect_full": crop,
            "selected_candidate_id": selected,
            "candidates": candidates,
            "prompt_points": prompt_points,
            "frozen_regions": frozen_regions,
            "pass_index": pass_index,
            "warnings": list(warnings_by_code.values()),
            "acknowledged_warnings": list(sess.acknowledged),
            "job": {"job_id": sess.job_id, "kind": sess.job_kind, "status": sess.job_status},
            "assets": {
                "source_image": source,
                "thumbnail": None,
                "mask": mask_token,
                "locked_foreground": locked_foreground_token,
                "locked_background": locked_background_token,
                "disagreement_mask": disagreement_mask_token,
                "crop_edge_risk_mask": crop_edge_risk_mask_token,
            },
            "first_roi_locked_at": first_locked,
            "timing_measurement_status": core._timing_measurement_status if core is not None else None,
            "annotation_elapsed_seconds": (
                max(0.0, time.monotonic() - first_locked)
                if core is not None and core._timing_measurement_status == "comparable" and first_locked is not None
                else None
            ),
            "persist": persist,
            "controls": controls,
            "last_error": sess.last_error,
            "prototype": sess.prototype_status,
            "history": {
                "can_undo": bool(core and core.can_undo),
                "can_redo": bool(core and core.can_redo),
                "past_depth": len(getattr(core, "_undo", ())) if core else 0,
                "future_depth": len(getattr(core, "_redo", ())) if core else 0,
                "current_revision": revision,
                "operations": self._history_projection(core),
            },
            "draft": dict(sess.persist.get("draft", {"state": "clean", "dirty": False})),
            "qa": sess.persist.get("qa", {"schema_version": 1, "issues": [], "blocking": False}),
        }

    def _require_revision(self, sess: DesktopSession, base_revision: int, *, allow_pending_draft: bool = False) -> None:
        current = sess.core.revision if sess.core is not None else 0
        if int(base_revision) != int(current):
            raise ProtocolError("revision_conflict", "base_revision is not current")
        if sess.job_status == "running":
            raise ProtocolError("validation_failed", "標註計算仍在執行，請等候完成後再操作。")
        if not allow_pending_draft and sess.persist.get("draft", {}).get("state") == "available":
            raise ProtocolError(
                "validation_failed",
                "現有草稿尚無法完整恢復；已保留原始草稿，請先備份並等待支援後再編輯。",
            )

    @staticmethod
    def _history_projection(core: AnnotationSession | None) -> list[dict[str, Any]]:
        """Project checkpoint ancestry without exposing masks or model payloads."""
        if core is None:
            return []
        current = list(core.operation_history)
        result: list[dict[str, Any]] = []
        seen: set[tuple[int, str]] = set()
        for record in current:
            value = dict(record)
            sequence = int(value.get("sequence", len(result) + 1))
            kind = str(value.get("kind", "operation"))
            value.update({"revision": core.revision, "status": "current"})
            result.append(value)
            seen.add((sequence, kind))
        # Redo checkpoints are authoritative history, but their operations are
        # not currently reflected in pixels.  Expose them as undone so the UI
        # cannot present a stale branch as the current annotation.
        for checkpoint in reversed(getattr(core, "_redo", ())):
            revision = int(checkpoint.get("revision", core.revision))
            for record in checkpoint.get("operations", ()):
                value = dict(record)
                sequence = int(value.get("sequence", 0))
                kind = str(value.get("kind", "operation"))
                key = (sequence, kind)
                if key in seen:
                    continue
                value.update({"revision": revision, "status": "undone"})
                result.append(value)
                seen.add(key)
        return result

    def _stores(self, sess: DesktopSession) -> tuple[AcceptedStore | None, ReviewStore | None]:
        if not sess.output_root:
            return None, None
        accepted = AcceptedStore(sess.output_root)
        return accepted, ReviewStore(sess.output_root)

    @_exclusive_session_mutation
    def lock_roi(
        self,
        session_id: str,
        *,
        request_id: str,
        base_revision: int,
        class_id: str,
        roi: list[int],
        recipe_id: str | None,
        output_root: str | None,
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        self._await_real_backend()
        sess = self.get_session(session_id)
        self._require_revision(sess, base_revision)
        handoff = self._annotation_handoff
        is_handoff = handoff is not None and handoff.session_id == session_id
        if handoff is not None and is_handoff and handoff.awaiting_label_choice:
            raise ProtocolError("validation_failed", "請先選擇要編輯的標註類別，再使用 SAM 框選。")
        expected_class = sess.class_id if is_handoff else sess.item.class_id
        if not class_id or class_id != expected_class:
            raise ProtocolError("validation_failed", "class_id must come from dataset metadata")
        if output_root:
            sess.output_root = output_root
            self._output_roots[sess.dataset_id] = output_root
        recipe = CVRecipe.disabled(class_id)
        controller: AnnotationController
        if sess.core is None:
            core = self.engine.start(sess.image, sess.item.image_id, class_id, roi, recipe)
            accepted, review = self._stores(sess)
            controller = AnnotationController(
                core, accepted_store=accepted, review_store=review, actor=self.actor
            )
            sess.core = core
            sess.saved_annotation = None
            sess.controller = controller
            sess.class_id = class_id
            sess.recipe_id = recipe_id
            self._run_sync(sess, request_id, "propose", controller.lock_roi)
        elif handoff is not None and is_handoff and sess.workflow_state == WorkflowState.LOCAL_EDITING:
            current = sess.core.selected_candidate
            if current is None or current.candidate_id != handoff.imported_candidate_id:
                raise ProtocolError("validation_failed", "目前遮罩已有手動修改，請先返回 Annotation 保存；不能用 SAM 覆蓋手動編輯。")
            # The sidecar is an immutable handoff copy.  Start a separate SAM
            # candidate only for the untouched import, preserving the original
            # controller if inference fails. Annotation itself is unchanged
            # until the operator explicitly returns and applies the result.
            old_core, old_controller = sess.core, sess.controller
            assert old_controller is not None
            core = self.engine.start(sess.image, sess.item.image_id, class_id, roi, recipe)
            # Preserve the session's monotonic revision across the new core.
            core.revision = old_core.revision + 1
            accepted, review = self._stores(sess)
            controller = AnnotationController(core, accepted_store=accepted, review_store=review, actor=self.actor)
            sess.core, sess.controller = core, controller
            try:
                self._run_sync(sess, request_id, "propose", controller.lock_roi)
                if not core.selected_candidate or not core.selected_candidate.can_refine:
                    raise ProtocolError("validation_failed", controller.last_error or "SAM 未產生可使用的遮罩，原標註已保留。")
            except Exception:
                sess.core, sess.controller = old_core, old_controller
                sess.workflow_state = old_controller.state
                self._autosave(sess, {})
                raise
        else:
            if sess.workflow_state in _TERMINAL:
                raise ProtocolError("validation_failed", "terminal workflow")
            existing_controller = sess.controller
            assert existing_controller is not None
            controller = existing_controller
            self._run_sync(sess, request_id, "propose", lambda: controller.redraw_roi(roi))
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    def _propose(self, sess: DesktopSession) -> None:
        assert sess.controller is not None and sess.core is not None
        sess.controller.state = WorkflowState.PROPOSING
        try:
            proposal = sess.core.propose()
            sess.controller.state = (
                WorkflowState.PROPOSAL_READY if proposal.candidates else WorkflowState.MANUAL_EMPTY
            )
            if proposal.candidates:
                sess.core.select(proposal.candidates[0].candidate_id)
        except Exception as exc:
            sess.last_error = str(exc)
            sess.controller.state = WorkflowState.MANUAL_EMPTY
            raise

    def _run_sync(
        self, sess: DesktopSession, request_id: str, kind: str, fn: Callable[[], Any]
    ) -> Any:
        job_id = uuid.uuid4().hex
        sess.job_id = job_id
        sess.job_kind = kind
        sess.job_status = "running"
        job = Job(sess.protocol_session_id, sess.core.revision if sess.core else 0, kind)
        self._tokens[job_id] = job
        self._emit(
            kind="progress",
            request_id=request_id,
            job_id=job_id,
            session_id=sess.protocol_session_id,
            revision=sess.core.revision if sess.core else 0,
            operation=kind,
        )

        def work(_token: Any) -> Any:
            return fn()

        future = self.jobs.submit(job, work)
        result: JobResult = future.result()
        return self._finish_job(sess, request_id, job_id, result)

    def _finish_job(
        self, sess: DesktopSession, request_id: str, job_id: str, result: JobResult
    ) -> Any:
        if result.stale:
            sess.job_status = "stale"
            self._emit(
                kind="stale",
                request_id=request_id,
                job_id=job_id,
                session_id=sess.protocol_session_id,
                revision=sess.core.revision if sess.core else 0,
                error_code="stale_job",
                operation=sess.job_kind,
            )
            raise ProtocolError("stale_job", "job result is stale")
        if result.error is not None:
            from segvision.runtime.jobs import CancelledError

            if isinstance(result.error, CancelledError):
                sess.job_status = "cancelled"
                sess.workflow_state = (
                    sess.controller.state if sess.controller else sess.workflow_state
                )
                self._emit(
                    kind="cancelled",
                    request_id=request_id,
                    job_id=job_id,
                    session_id=sess.protocol_session_id,
                    revision=sess.core.revision if sess.core else 0,
                    operation=sess.job_kind,
                )
                return None
            mapped = map_exception(result.error)
            sess.last_error = mapped.message
            sess.job_status = "failed"
            self._emit(
                kind="failed",
                request_id=request_id,
                job_id=job_id,
                session_id=sess.protocol_session_id,
                revision=sess.core.revision if sess.core else 0,
                error_code=mapped.code,
                operation=sess.job_kind,
            )
            raise mapped
        sess.job_status = "completed"
        if sess.controller is not None:
            sess.workflow_state = sess.controller.state
        self._emit(
            kind="completed",
            request_id=request_id,
            job_id=job_id,
            session_id=sess.protocol_session_id,
            revision=sess.core.revision if sess.core else 0,
            operation=sess.job_kind,
        )
        return result.value

    @_exclusive_session_mutation
    def propose(self, session_id: str, *, request_id: str, base_revision: int) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        self._await_real_backend()
        sess = self.get_session(session_id)
        if sess.core is None:
            raise ProtocolError("validation_failed", "lock_roi is required before propose")
        self._require_revision(sess, base_revision)
        self._run_sync(sess, request_id, "propose", lambda: self._propose(sess))
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def select(
        self,
        session_id: str,
        *,
        request_id: str,
        base_revision: int,
        candidate_id: str | None,
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        if sess.core is None:
            raise ProtocolError("validation_failed", "no core session")
        self._require_revision(sess, base_revision)
        if candidate_id:
            sess.core.select(candidate_id)
        else:
            if sess.controller is None:
                raise ProtocolError("validation_failed", "no workflow controller")
            sess.controller.clear_selection()
        if sess.controller is not None:
            sess.workflow_state = sess.controller.state
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def refine(
        self,
        session_id: str,
        *,
        request_id: str,
        base_revision: int,
        x: int,
        y: int,
        label: int,
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        self._await_real_backend()
        sess = self.get_session(session_id)
        controller = sess.controller
        if controller is None:
            raise ProtocolError("validation_failed", "no core session")
        self._require_revision(sess, base_revision)
        encode_before = getattr(self.backend, "encode_calls", 0)
        self._run_sync(sess, request_id, "refine", lambda: controller.point(x, y, label))
        if getattr(self.backend, "encode_calls", 0) != encode_before:
            raise ProtocolError("validation_failed", "refinement must not encode")
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def delete_prompt(
        self,
        session_id: str,
        *,
        request_id: str,
        base_revision: int,
        prompt_id: str,
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        controller = sess.controller
        if controller is None:
            raise ProtocolError("validation_failed", "no core session")
        self._require_revision(sess, base_revision)
        if not prompt_id:
            raise ProtocolError("validation_failed", "prompt_id is required")
        encode_before = getattr(self.backend, "encode_calls", 0)
        self._run_sync(
            sess, request_id, "refine", lambda: controller.delete_prompt(prompt_id)
        )
        if getattr(self.backend, "encode_calls", 0) != encode_before:
            raise ProtocolError("validation_failed", "prompt deletion must not encode")
        sess.workflow_state = controller.state
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def lock_region(
        self,
        session_id: str,
        *,
        request_id: str,
        base_revision: int,
        x: int,
        y: int,
        guard: bool = True,
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        controller = sess.controller
        if controller is None:
            raise ProtocolError("validation_failed", "no core session")
        self._require_revision(sess, base_revision)
        if not guard:
            raise ProtocolError("validation_failed", "region lock requires explicit guard")
        controller.lock_region(x, y, label=1)
        sess.workflow_state = controller.state
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def unlock_region(
        self,
        session_id: str,
        *,
        request_id: str,
        base_revision: int,
        region_id: str | None,
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        controller = sess.controller
        if controller is None:
            raise ProtocolError("validation_failed", "no core session")
        self._require_revision(sess, base_revision)
        controller.unlock_region(region_id)
        sess.workflow_state = controller.state
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def start_next_region(
        self, session_id: str, *, request_id: str, base_revision: int
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        controller = sess.controller
        if controller is None:
            raise ProtocolError("validation_failed", "no core session")
        self._require_revision(sess, base_revision)
        controller.start_next_region()
        sess.workflow_state = controller.state
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def edit(
        self,
        session_id: str,
        *,
        request_id: str,
        base_revision: int,
        operation: str,
        points: list[list[int]],
        radius: int,
        clip_rect: list[int] | None = None,
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        if sess.controller is None:
            raise ProtocolError("validation_failed", "no core session")
        self._require_revision(sess, base_revision)
        pts = [(int(p[0]), int(p[1])) for p in points]
        clip = None if clip_rect is None else [(int(value)) for value in clip_rect]
        sess.controller.edit(operation, points=pts, radius=radius, clip_rect=clip)
        sess.workflow_state = sess.controller.state
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def undo(self, session_id: str, *, request_id: str, base_revision: int) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        if sess.core is None:
            raise ProtocolError("validation_failed", "no core session")
        self._require_revision(sess, base_revision)
        if sess.controller is not None:
            candidate = sess.controller.undo()
            # The protocol snapshot reports the semantic checkpoint state;
            # local edit capability remains available from the candidate even
            # when the controller keeps its edit-mode affordances active.
            sess.workflow_state = (
                sess.controller._state_for_candidate(candidate)
                if candidate is not None
                else sess.controller.state
            )
        else:
            sess.core.undo()
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def redo(self, session_id: str, *, request_id: str, base_revision: int) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        if sess.core is None:
            raise ProtocolError("validation_failed", "no core session")
        self._require_revision(sess, base_revision)
        encode_before = getattr(self.backend, "encode_calls", 0)
        decode_before = getattr(self.backend, "decode_calls", 0)
        if sess.controller is not None:
            sess.controller.redo()
            sess.workflow_state = sess.controller.state
        else:
            sess.core.redo()
        if (
            getattr(self.backend, "encode_calls", 0) != encode_before
            or getattr(self.backend, "decode_calls", 0) != decode_before
        ):
            raise ProtocolError("validation_failed", "redo must not invoke the model")
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def update_prompt(
        self,
        session_id: str,
        *,
        request_id: str,
        base_revision: int,
        prompt_id: str,
        x: int | None,
        y: int | None,
        label: int | None,
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        if sess.controller is None:
            raise ProtocolError("validation_failed", "no core session")
        self._require_revision(sess, base_revision)
        encode_before = getattr(self.backend, "encode_calls", 0)
        point = None if x is None or y is None else (int(x), int(y))
        controller = sess.controller
        self._run_sync(
            sess,
            request_id,
            "prompt_update",
            lambda: controller.update_prompt(prompt_id, point, label),
        )
        if getattr(self.backend, "encode_calls", 0) != encode_before:
            raise ProtocolError("validation_failed", "prompt update must not encode")
        sess.workflow_state = sess.controller.state
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @staticmethod
    def _published_identity(kind: str, side: dict[str, Any], key: str) -> dict[str, Any]:
        return {
            "kind": kind, "version": str(side["revision"]), "sha256": side[key]["sha256"],
            "identity": hashlib.sha256(json.dumps(side, sort_keys=True).encode()).hexdigest(),
        }

    def validate_dataset_grant(self, grant_id: str, path: str) -> dict[str, Any]:
        for ds in tuple(self._datasets.values()):
            if (self._dataset_grants.get(ds.dataset_id) == grant_id and ds.root.is_dir()
                    and ds.root == Path(path).resolve()):
                return {"dataset_id": ds.dataset_id, "class_id": ds.class_id,
                        "item_count": len(ds.items), "display_name": ds.display_name}
        raise ProtocolError("unauthorized", "資料夾授權已失效。")

    def require_dataset_grant(self, session_id: str, grant: str | None, path: str | None) -> None:
        sess = self.get_session(session_id)
        dataset = self._datasets.get(sess.dataset_id)
        if (not dataset or self._dataset_grants.get(sess.dataset_id) != sess.dataset_grant
                or grant is not None and grant != sess.dataset_grant
                or path and Path(path).resolve() != dataset.root):
            raise ProtocolError("unauthorized", "資料夾授權與目前影像不符。")

    def compare_masks(
        self, session_id: str, *, base_revision: int, cancelled: Callable[[], bool] = lambda: False,
    ) -> dict[str, Any]:
        return comparison_query(self, self.get_session(session_id), base_revision, cancelled)

    @_exclusive_session_mutation
    def revision_draft(
        self, session_id: str, *, request_id: str, base_revision: int,
        comparison_id: str | None = None, output_root: str | None = None,
    ) -> dict[str, Any]:
        sess = self.get_session(session_id)
        replay = self._replay(session_id, request_id)
        identity = (request_id, comparison_id, base_revision)
        if replay is not None:
            if sess.revision_request != identity:
                raise ProtocolError("validation_failed", "修訂請求編號已被使用。")
            return replay
        self._require_revision(sess, base_revision)
        if sess.core is not None or sess.persist.get("draft", {}).get("dirty"):
            raise ProtocolError("validation_failed", "已有編輯，請先處理草稿再建立修訂。")
        mask, source = revision_source(self, sess, comparison_id, output_root)
        if not mask.any():
            raise ProtocolError("validation_failed", "空遮罩無法建立修訂草稿。")
        roi = [0, 0, sess.image.shape[1], sess.image.shape[0]]
        core = self.engine.start(sess.image, sess.item.image_id, sess.class_id, roi,
                                 CVRecipe.disabled(sess.class_id))
        core.import_mask(mask, revision_source=source)
        controller = AnnotationController(core, actor=self.actor)
        controller.state = WorkflowState.LOCAL_EDITING
        staged = replace(sess, core=core, controller=controller, workflow_state=controller.state,
                         persist={}, saved_annotation=None, review_reason=None, revision_source=source)
        snap = self._snapshot_for(staged)
        # Protect a concurrent fork of the same item in another session.
        with self._lock:
            self.require_dataset_grant(session_id, sess.dataset_grant, None)
            if any(
                not other.closed and other.dataset_id == sess.dataset_id
                and other.item.item_id == sess.item.item_id
                and other.persist.get("draft", {}).get("dirty")
                for other in tuple(self._sessions.values())
            ):
                raise ProtocolError("revision_conflict", "此圖另有未儲存的編輯，請先處理草稿。")
            existing = self._draft_store(sess).inspect(dataset_id=sess.dataset_id, item_id=sess.item.item_id)
            if any(d.get("revision_draft") or not d.get("valid") for d in existing) or (
                    existing and (not sess.saved_annotation or sess.saved_annotation[0] != "needs_review")):
                raise ProtocolError("revision_conflict", "已存在草稿，請先恢復或處理原有草稿。")
            self._autosave(staged, snap)
            if snap["draft"].get("state") != "saved":
                raise ProtocolError("validation_failed", "修訂草稿儲存失敗，原始版本未變更。")
            sess.core, sess.controller, sess.workflow_state = core, controller, controller.state
            sess.revision, sess.persist, sess.acknowledged = core.revision, staged.persist, []
            sess.saved_annotation, sess.review_reason, sess.comparison = None, None, None
            sess.revision_source, sess.revision_request = source, identity
            self._idempotency[(session_id, request_id)] = snap
        return snap

    def draft_inspect(self, *, dataset_id: str, item_id: str) -> dict[str, Any]:
        ds = self._datasets.get(dataset_id)
        if ds is None:
            raise ProtocolError("not_found", "dataset not found")
        return {"dataset_id": dataset_id, "item_id": item_id, "drafts": self._draft_store_for_dataset(ds).inspect(dataset_id=dataset_id, item_id=item_id)}

    def _draft_store_for_dataset(self, dataset: Dataset) -> DraftStore:
        store = self._draft_stores.get(dataset.dataset_id)
        if store is None:
            store = DraftStore(dataset.root)
            self._draft_stores[dataset.dataset_id] = store
        return store

    @_exclusive_session_mutation
    def draft_flush(self, session_id: str, *, request_id: str, base_revision: int) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        self._require_revision(sess, base_revision)
        snap = self.snapshot(session_id)
        self._autosave(sess, snap)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_optional_session_mutation
    def draft_load(
        self,
        *,
        dataset_id: str,
        item_id: str,
        draft_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        ds = self._datasets.get(dataset_id)
        if ds is None:
            raise ProtocolError("not_found", "dataset not found")
        item = next((item for item in ds.items if item.item_id == item_id), None)
        if item is None:
            raise ProtocolError("not_found", "item not found")
        source = read_item_image(item)
        source_sha = __import__("hashlib").sha256(source.tobytes()).hexdigest()
        try:
            record, mask = self._draft_store_for_dataset(ds).load_with_mask(
                dataset_id=dataset_id, item_id=item_id, draft_id=draft_id, source_sha256=source_sha
            )
        except Exception as exc:
            raise ProtocolError("validation_failed", str(exc)) from exc
        result: dict[str, Any] = {"dataset_id": dataset_id, "item_id": item_id, "draft": record}
        # Legacy drafts lack the region payloads and undo/redo checkpoints
        # required for exact recovery; preserve them without importing a mask.
        if session_id:
            sess = self.get_session(session_id)
            if sess.dataset_id != dataset_id or sess.item.item_id != item_id:
                raise ProtocolError("validation_failed", "draft does not belong to this session")
            from segvision.core.draft_checkpoint import restore_checkpoint

            try:
                class_id = record.get("class_id")
                if not isinstance(class_id, str) or not class_id:
                    raise ValueError("draft class is missing")
                if record.get("protocol_version") != PROTOCOL_VERSION or record.get("image_id") != sess.item.image_id:
                    raise ValueError("draft protocol or image identity does not match")
                core, extra = restore_checkpoint(self.engine, sess.image, sess.item.image_id, class_id, record.get("checkpoint"), mask)
                origins = [
                    event.get("details", {}).get("source")
                    for event in core.events if event.get("event") == "revision_draft"
                ]
                if origins != ([record["revision_source"]] if "revision_source" in record else []):
                    raise ValueError("修訂草稿來源與檢查點不符。")
                workflow = WorkflowState(extra["workflow"])
                if workflow not in {WorkflowState.PROPOSAL_READY, WorkflowState.REFINED_READY,
                                    WorkflowState.LOCAL_EDITING, WorkflowState.MANUAL_EMPTY}:
                    raise ValueError("draft workflow state is unsupported")
                if not isinstance(extra["acknowledged"], list) or any(not isinstance(v, str) for v in extra["acknowledged"]) or type(extra["brush_mode"]) is not bool:
                    raise ValueError("draft controller state is invalid")
            except Exception as exc:
                raise ProtocolError("validation_failed", f"草稿無法完整恢復；原始資料已保留，請先備份並檢查。{exc}") from exc
            accepted, review = self._stores(sess)
            controller = AnnotationController(core, accepted_store=accepted, review_store=review, actor=self.actor)
            controller.state = workflow
            controller._brush_mode = extra["brush_mode"]
            sess.core, sess.controller, sess.class_id, sess.workflow_state = core, controller, class_id, workflow
            self._clear_repair(sess)
            sess.acknowledged = extra["acknowledged"]
            sess.revision_source = record.get("revision_source")
            sess.persist["draft"] = {"state": "saved", "dirty": False, "resumable": True,
                                     "draft_id": record.get("draft_id"), "revision": core.revision}
            if sess.revision_source:
                sess.persist["draft"]["source"] = dict(sess.revision_source)
            result["snapshot"] = self.snapshot(session_id)
        return result

    def draft_discard(self, *, dataset_id: str, item_id: str, draft_id: str | None = None) -> dict[str, Any]:
        ds = self._datasets.get(dataset_id)
        if ds is None:
            raise ProtocolError("not_found", "dataset not found")
        removed = self._draft_store_for_dataset(ds).discard(
            dataset_id=dataset_id, item_id=item_id, draft_id=draft_id
        )
        return {"dataset_id": dataset_id, "item_id": item_id, "discarded": removed}

    @staticmethod
    def _display_mask(sess: DesktopSession) -> np.ndarray | None:
        if sess.core is not None:
            return sess.core.full_image_mask()
        return sess.saved_annotation[1] if sess.saved_annotation is not None else None

    def qa(self, session_id: str) -> dict[str, Any]:
        sess = self.get_session(session_id)
        self.require_dataset_grant(session_id, sess.dataset_grant, None)
        # Hold the mutation lock only to detach the inputs. Scanning a large
        # image must not hold up an edit or mutate the session's persist state.
        with sess.mutation_lock:
            core = sess.core
            full = self._display_mask(sess)
            crop = core.context.crop_rect_full if core else None
            references = core.reference_masks() if core else None
        if full is None:
            return {"schema_version": 1, "thresholds": dict(QA_THRESHOLDS),
                    "has_mask": False, "issues": [], "blocking": False}
        polygon_mask = clean_mask_for_polygon(full) if core and full.any() else None
        report = analyze_mask(full, crop_rect=crop, polygon_mask=polygon_mask, references=references)
        self.require_dataset_grant(session_id, sess.dataset_grant, None)
        return report

    def _resolve_repair(
        self, sess: DesktopSession, *, base_revision: int, candidate_id: str,
        issue_id: str, action: str, reference_id: str | None, clip_rect: list[int] | None,
    ) -> tuple[RepairRegion, np.ndarray]:
        self.require_dataset_grant(sess.protocol_session_id, sess.dataset_grant, None)
        self._require_revision(sess, base_revision)
        core = sess.core
        if core is None or sess.controller is None or sess.workflow_state not in {
            WorkflowState.PROPOSAL_READY, WorkflowState.REFINED_READY,
            WorkflowState.LOCAL_EDITING, WorkflowState.MANUAL_EMPTY,
        }:
            raise ProtocolError("validation_failed", "請先建立可編輯的遮罩。")
        active = core.selected_candidate
        if active is None or candidate_id != active.candidate_id:
            raise ProtocolError("revision_conflict", "選項已變更，請重新檢查。")
        full = core.full_image_mask()
        assert full is not None
        references = core.reference_masks() if reference_id is not None else {}
        if reference_id is not None and reference_id not in references:
            raise ProtocolError("revision_conflict", "參照選項已失效，請重新檢查。")
        _, regions = repair_regions(full, references)
        region = next((r for r in regions if r.issue_id == issue_id and r.action == action
                       and r.reference_id == reference_id), None)
        if region is None:
            raise ProtocolError("revision_conflict", "找不到這處差異，請重新檢查。")
        selected = region.selection(full.shape)
        try:
            core.validate_repair(selected, region.target, clip_rect=clip_rect)
        except (SegVisionError, ValueError) as exc:
            raise ProtocolError("validation_failed", str(exc)) from exc
        return region, selected

    @_exclusive_session_mutation
    def repair_preview(
        self, session_id: str, *, base_revision: int, candidate_id: str, issue_id: str,
        action: str, reference_id: str | None = None, clip_rect: list[int] | None = None,
    ) -> dict[str, Any]:
        sess = self.get_session(session_id)
        params: dict[str, Any] = {
            "base_revision": base_revision, "candidate_id": candidate_id,
            "issue_id": issue_id, "action": action, "reference_id": reference_id,
            "clip_rect": list(clip_rect) if clip_rect is not None else None,
        }
        region, selected = self._resolve_repair(sess, **params)
        preview_id = uuid.uuid4().hex
        self.require_dataset_grant(session_id, sess.dataset_grant, None)
        token = self.assets.put_mask(selected, session_id=session_id, revision=base_revision,
                                     kind="difference_preview", ttl_s=REPAIR_TTL_S)
        self._clear_repair(sess)
        sess.pending_repair = PendingRepair(preview_id, time.monotonic() + REPAIR_TTL_S, params, token)
        return {
            "preview_id": preview_id, "base_revision": base_revision, "action": action,
            "issue_id": issue_id, "bbox": region.bbox, "pixels": region.pixels,
            "difference_preview": token,
        }

    @_exclusive_session_mutation
    def repair_apply(
        self, session_id: str, *, request_id: str, base_revision: int, preview_id: str,
    ) -> dict[str, Any]:
        sess = self.get_session(session_id)
        self.require_dataset_grant(session_id, sess.dataset_grant, None)
        if not request_id or not request_id.strip():
            raise ProtocolError("validation_failed", "需要唯一的修補請求編號。")
        cached = self._replay(session_id, request_id)
        if cached is not None:
            if sess.repair_requests.get(request_id) != (preview_id, base_revision):
                raise ProtocolError("validation_failed", "此請求編號已用於其他操作。")
            return cached
        pending = sess.pending_repair
        if (pending is None or pending.preview_id != preview_id
                or pending.expires_at <= time.monotonic()
                or pending.params["base_revision"] != base_revision):
            raise ProtocolError("revision_conflict", "修補預覽已過期，請重新預覽。")
        self.assets.get(pending.token)
        region, selected = self._resolve_repair(sess, **pending.params)
        assert sess.core is not None and sess.controller is not None
        # Stage on detached mutable containers. No pixels or history are
        # published if rendering or the durable draft write fails.
        core = sess.core.stage_local_edit()
        controller = copy(sess.controller)
        controller.session = core
        controller.apply_repair(
            selected=selected, target=region.target, action=region.action, issue_id=region.issue_id,
            reference_id=region.reference_id, clip_rect=pending.params["clip_rect"],
        )
        staged = replace(sess, core=core, controller=controller, workflow_state=controller.state,
                         acknowledged=[], persist=dict(sess.persist), pending_repair=None)
        snap = self._snapshot_for(staged)
        self.require_dataset_grant(session_id, sess.dataset_grant, None)
        self._autosave(staged, snap)
        if snap.get("draft", {}).get("state") != "saved":
            raise ProtocolError("validation_failed", "修補草稿無法儲存，原遮罩已保留，請重試。")
        sess.core, sess.controller, sess.workflow_state = core, controller, controller.state
        self._clear_repair(sess)
        sess.persist, sess.acknowledged = staged.persist, []
        sess.repair_requests[request_id] = (preview_id, base_revision)
        self._idempotency[(session_id, request_id)] = snap
        return snap

    def labelme_preview(self, session_id: str) -> dict[str, Any]:
        sess = self.get_session(session_id)
        self.require_dataset_grant(session_id, sess.dataset_grant, None)
        with sess.mutation_lock:
            full = self._display_mask(sess)
            revision = sess.core.revision if sess.core else 0
            label = sess.class_id or "Defect"
        if full is None:
            raise ProtocolError("validation_failed", "LabelMe preview requires an annotation mask")
        preview = preview_mask(full, image_path=f"{sess.item.image_id}.png", label=label)
        cleaned = clean_mask_for_polygon(full)
        difference = np.logical_xor(full, cleaned)
        preview["changed_pixels"] = int(difference.sum())
        identity = hashlib.sha256(f"{session_id}:{revision}:{label}".encode())
        identity.update(full.tobytes())
        identity.update(cleaned.tobytes())
        preview["cleanup_id"] = identity.hexdigest()
        self.require_dataset_grant(session_id, sess.dataset_grant, None)
        preview["assets"] = {
            "original_preview": self.assets.put_mask(full, session_id=session_id, revision=revision),
            "polygon_preview": self.assets.put_mask(
                cleaned, session_id=session_id, revision=revision, kind="polygon_preview",
            ),
            "difference_preview": self.assets.put_mask(
                difference, session_id=session_id, revision=revision, kind="difference_preview",
            ),
        }
        return preview

    def _labelme_export_document(
        self, sess: DesktopSession, image_path: str, *, acknowledge_cleanup: bool, allow_empty: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        core = sess.core
        full = core.full_image_mask() if core else None
        if full is None:
            raise ProtocolError("validation_failed", "LabelMe export requires an annotation mask")
        label = sess.class_id or "Defect"
        if allow_empty and not full.any():
            return {
                "version": "5.5.0", "flags": {}, "shapes": [],
                "imagePath": image_path, "imageData": None, "imageWidth": full.shape[1], "imageHeight": full.shape[0],
            }, {}
        preview = preview_mask(full, image_path=image_path, label=label)
        from .config import LABELME_AREA_DELTA_TOLERANCE

        if float(preview["area_delta_fraction"]) > LABELME_AREA_DELTA_TOLERANCE and not acknowledge_cleanup:
            raise ProtocolError(
                "validation_failed",
                "LabelMe 清理會改變超過容許範圍的像素，請先在預覽中確認並明確允許輸出。",
            )
        return labelme_dict(full, image_path=image_path, label=label), preview

    @_exclusive_session_mutation
    def annotation_handoff_result(
        self, session_id: str, *, task_id: str, base_revision: int, candidate_id: str, acknowledge_cleanup: bool,
    ) -> dict[str, Any]:
        handoff = self._annotation_handoff
        if handoff is None or handoff.task_id != task_id or handoff.session_id != session_id:
            raise ProtocolError("not_found", "找不到這個 Annotation 交接。")
        sess = self.get_session(session_id)
        self._require_revision(sess, base_revision)
        candidate = sess.core.selected_candidate if sess.core is not None else None
        if candidate is None or candidate.candidate_id != candidate_id:
            raise ProtocolError("revision_conflict", "遮罩已更新，請再確認一次目前的結果。")
        annotation, _ = self._labelme_export_document(
            sess, handoff.name, acknowledge_cleanup=acknowledge_cleanup, allow_empty=True,
        )
        if len(json.dumps(annotation, ensure_ascii=True).encode("utf-8")) > ANNOTATION_METADATA_LIMIT:
            raise ProtocolError("validation_failed", "多邊形資料超過 1 MB，請簡化遮罩後再試。")
        return {"label": sess.class_id or "Defect", "annotation": annotation}

    @_exclusive_session_mutation
    def labelme_export(
        self,
        session_id: str,
        *,
        output_root: str | None = None,
        acknowledge_cleanup: bool = False,
        review_package: bool = False,
    ) -> dict[str, Any]:
        sess = self.get_session(session_id)
        if not output_root:
            raise ProtocolError("unauthorized", "LabelMe export requires an output grant")
        document, preview = self._labelme_export_document(
            sess, sess.item.path.name, acknowledge_cleanup=acknowledge_cleanup,
        )
        if review_package:
            # Publish the whole dataset at once; an existing user's sidecar is never replaced.
            destination = Path(output_root)
            stem = sess.item.path.stem[:60]
            package = destination / f"{stem}-review-{uuid.uuid4().hex[:10]}"
            with tempfile.TemporaryDirectory(prefix=".segvision-", dir=destination) as staging:
                folder = Path(staging) / "dataset"
                folder.mkdir()
                image = folder / sess.item.path.name
                with open_dataset_file(self._datasets[sess.dataset_id].root, sess.item.path) as source, image.open("xb") as output:
                    shutil.copyfileobj(source, output)
                with Image.open(image) as decoded:
                    if not np.array_equal(np.asarray(decoded.convert("RGB")), sess.image):
                        raise ProtocolError("validation_failed", "原圖已變更，請重新載入後再匯出。")
                target = image.with_suffix(".json")
                target.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                write_yolo_review(folder, image.name, document)
                folder.rename(package)
            return {"package": package.name, "path": f"{package.name}/{target.name}",
                    "label": sess.class_id, "shape_count": len(document["shapes"])}
        target = __import__("pathlib").Path(output_root) / f"{sess.item.path.stem}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                             prefix=f".{target.name}.", suffix=".tmp", delete=False) as stream:
                temporary = __import__("pathlib").Path(stream.name)
                stream.write(__import__("json").dumps(document, ensure_ascii=False, indent=2) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            # Link publishes complete bytes atomically and fails if any target
            # entry exists, including a symlink or a concurrent exporter.
            os.link(temporary, target)
        except FileExistsError as exc:
            raise ProtocolError("validation_failed", "輸出已有同名 LabelMe 標註；請選擇其他資料夾。") from exc
        except OSError as exc:
            raise ProtocolError("validation_failed", "無法安全建立 LabelMe 標註；請檢查輸出資料夾或選擇其他位置。") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return {
            "path": target.name,
            "label": document["shapes"][0]["label"] if document["shapes"] else sess.class_id,
            "shape_count": len(document["shapes"]),
            "preview": {
                "area_delta_fraction": preview.get("area_delta_fraction", 0.0),
                "cleanup_identity": preview.get("cleanup_identity"),
                "acknowledged": bool(acknowledge_cleanup),
            },
        }

    @_exclusive_session_mutation
    def labelme_import(
        self,
        session_id: str,
        document: dict[str, Any] | None,
        *,
        use_sidecar: bool = False,
        preserve_label: bool = False,
        selected_label: str | None = None,
        label_mapping: dict[str, str] | None = None,
        decision: str | None = None,
    ) -> dict[str, Any]:
        sess = self.get_session(session_id)
        if sess.workflow_state in _TERMINAL:
            raise ProtocolError("validation_failed", "cannot import into a terminal session")
        if use_sidecar:
            sidecar = sess.item.path.with_suffix(".json")
            try:
                with open_dataset_file(self._datasets[sess.dataset_id].root, sidecar) as stream:
                    if os.fstat(stream.fileno()).st_size > 16 * 1024 * 1024:
                        raise ValueError("同名標註檔過大。")
                    document = json.load(stream)
            except (OSError, ValueError) as exc:
                raise ProtocolError("validation_failed", "無法讀取這張圖片旁的 LabelMe JSON。") from exc
        if not isinstance(document, dict):
            raise ProtocolError("validation_failed", "需要有效的 LabelMe JSON。")
        expected_path = sess.item.path.relative_to(self._datasets[sess.dataset_id].root).as_posix()
        supplied_path = str(document.get("imagePath") or "").replace("\\", "/")
        allowed_paths = {expected_path, sess.item.path.name}
        if not supplied_path or (supplied_path not in allowed_paths and supplied_path.rsplit("/", 1)[-1] != sess.item.path.name):
            raise ProtocolError("validation_failed", "LabelMe imagePath 與目前影像不一致。")
        if sess.persist.get("draft", {}).get("dirty") and decision not in {"replace", "cancel"}:
            raise ProtocolError("validation_failed", "目前有未儲存草稿，請先選擇取代或取消匯入。")
        if decision == "cancel":
            return {"session_id": session_id, "cancelled": True, "snapshot": self.snapshot(session_id)}
        shapes = document.get("shapes")
        if not isinstance(shapes, list) or not all(isinstance(shape, dict) and isinstance(shape.get("label"), str) for shape in shapes):
            raise ProtocolError("validation_failed", "LabelMe 圖形或類別無效。")
        labels = [shape["label"] for shape in shapes]
        if preserve_label:
            choices = list(dict.fromkeys(labels))
            if not choices or any(not name.strip() or len(name) > 64 or any(ord(c) < 32 for c in name) for name in choices):
                raise ProtocolError("validation_failed", "LabelMe 類別無效。")
            if len(choices) > 1 and selected_label is None:
                return {"session_id": session_id, "choose_label": choices}
            selected_label = selected_label or choices[0]
            if selected_label not in choices:
                raise ProtocolError("validation_failed", "選取的類別不在這份 LabelMe 標註中。")
            document = {**document, "shapes": [shape for shape in shapes if shape["label"] == selected_label]}
            labels = [selected_label]
        configured = self._labels_by_dataset.get(sess.dataset_id, ())
        allowed_labels = {sess.class_id, "Defect"}
        if preserve_label and selected_label is not None:
            allowed_labels.add(selected_label)
        allowed_labels.update(
            value
            for label in configured
            for value in (label.get("id"), label.get("labelme_name"))
            if value
        )
        mappings = {str(key): str(value) for key, value in (label_mapping or {}).items()}
        unknown = sorted({label for label in labels if label not in allowed_labels and label not in mappings})
        if unknown:
            raise ProtocolError("validation_failed", f"未知 LabelMe 類別需要明確對應：{', '.join(unknown)}")
        normalized_document = document
        if mappings:
            normalized_document = dict(document)
            normalized_shapes = []
            for shape in document.get("shapes", []):
                value = dict(shape)
                label = str(value.get("label") or "")
                if label in mappings:
                    if mappings[label] not in allowed_labels:
                        raise ProtocolError("validation_failed", f"LabelMe 對應目標不存在：{mappings[label]}")
                    value["label"] = mappings[label]
                normalized_shapes.append(value)
            normalized_document["shapes"] = normalized_shapes
        try:
            mask, meta = rasterize_labelme(
                normalized_document, image_width=sess.image.shape[1], image_height=sess.image.shape[0]
            )
        except (TypeError, ValueError) as exc:
            raise ProtocolError("validation_failed", str(exc)) from exc
        mask_labels = set(meta["labels"])
        if len(mask_labels) != 1 or not mask.any():
            raise ProtocolError("validation_failed", "請選取單一類別且範圍包含像素的標註。")
        imported_label = next(iter(mask_labels))
        if sess.core is not None:
            x0, y0, x1, y1 = sess.core.context.crop_rect_full
            if mask[y0:y1, x0:x1].sum() != mask.sum():
                raise ProtocolError("validation_failed", "標註超出目前工作區，請先擴大工作區。")
        # A valid import always becomes a new editable core candidate.  A
        # session opened before ROI selection uses the full image as its
        # initial work area; no encoder/decoder call is needed for this path.
        if sess.core is None:
            class_id = imported_label
            roi = [0, 0, sess.image.shape[1], sess.image.shape[0]]
            core = self.engine.start(
                sess.image, sess.item.image_id, class_id, roi, CVRecipe.disabled(class_id)
            )
            accepted, review = self._stores(sess)
            sess.core = core
            sess.controller = AnnotationController(
                core, accepted_store=accepted, review_store=review, actor=self.actor
            )
        assert sess.core is not None and sess.controller is not None
        imported_candidate = sess.core.import_mask(mask)
        self._clear_repair(sess)
        sess.core.class_id = sess.class_id = imported_label
        sess.controller.state = WorkflowState.LOCAL_EDITING
        sess.workflow_state = sess.controller.state
        if self._annotation_handoff and self._annotation_handoff.session_id == session_id:
            self._annotation_handoff.imported_candidate_id = imported_candidate.candidate_id
            self._annotation_handoff.awaiting_label_choice = False
        import hashlib

        imported: dict[str, Any] = {
            "session_id": session_id,
            "draft": {
                "state": "imported",
                "dirty": True,
                "source_json_sha256": hashlib.sha256(
                    __import__("json").dumps(document, sort_keys=True, ensure_ascii=False).encode("utf-8")
                ).hexdigest(),
                "mask_sha256": hashlib.sha256(np.ascontiguousarray(mask).tobytes()).hexdigest(),
                "label_mapping": mappings,
                **meta,
            },
        }
        import_metadata = dict(imported["draft"])
        self._autosave(sess, {})
        imported["draft"] = {**import_metadata, **dict(sess.persist.get("draft", {}))}
        imported["snapshot"] = self.snapshot(session_id)
        return imported

    def work_status(
        self, dataset_id: str, *, output_root: str | None = None
    ) -> dict[str, Any]:
        ds = self._datasets.get(dataset_id)
        if ds is None:
            raise ProtocolError("not_found", "dataset not found")
        if output_root:
            self._output_roots[dataset_id] = output_root
        accepted_ids: set[str] = set()
        review_ids: set[str] = set()
        corrupt_ids: set[str] = set()
        expected_names = {f"{_storage_key(item.image_id)}.json": item.image_id for item in ds.items}
        accepted_roots = [ds.root / "accepted"]
        configured_output = self._output_roots.get(dataset_id)
        if configured_output:
            accepted_roots.insert(0, Path(configured_output))
        for accepted_root in accepted_roots:
            if not accepted_root.is_dir():
                continue
            accepted_store = AcceptedStore(accepted_root, read_only=True)
            valid_pairs = accepted_store.load()
            valid_sidecars: set[str] = set()
            for pair in valid_pairs:
                accepted_id = str(pair.sidecar.get("image", {}).get("image_id", ""))
                if expected_names.get(pair.sidecar_path.name) == accepted_id:
                    accepted_ids.add(accepted_id)
                    valid_sidecars.add(pair.sidecar_path.name)
            # Keep corruption visible to the queue instead of silently
            # treating a broken accepted pair as unstarted work.
            for sidecar_path in accepted_root.glob("*.json"):
                image_id = expected_names.get(sidecar_path.name)
                if image_id and sidecar_path.name not in valid_sidecars:
                    corrupt_ids.add(image_id)
            review_store = ReviewStore(accepted_root, read_only=True)
            for sidecar in review_store.review_root.glob("*.json"):
                image_id = expected_names.get(sidecar.name)
                if image_id:
                    side = review_store.load_review(sidecar)
                    if side is not None and side.get("image_id") == image_id:
                        review_ids.add(image_id)
                    else:
                        corrupt_ids.add(image_id)
        records: list[dict[str, Any]] = []
        counts = {key: 0 for key in ("unstarted", "draft", "accepted", "needs-review", "save-failed", "conflict-or-corrupt")}
        for item in ds.items:
            draft_dir = ds.root / "drafts" / DraftStore._safe_key(dataset_id) / DraftStore._safe_key(item.item_id)
            drafts = (self._draft_store_for_dataset(ds).inspect(dataset_id=dataset_id, item_id=item.item_id)
                      if draft_dir.exists() or draft_dir.is_symlink() else [])
            valid_draft = any(bool(d.get("valid")) for d in drafts)
            has_invalid = any(not bool(d.get("valid")) for d in drafts)
            if has_invalid or item.image_id in corrupt_ids:
                status = "conflict-or-corrupt"
            elif item.image_id in accepted_ids:
                status = "accepted"
            elif item.image_id in review_ids:
                status = "needs-review"
            elif valid_draft:
                status = "draft"
            else:
                status = "unstarted"
            counts[status] += 1
            records.append(
                {
                    "item_id": item.item_id,
                    "image_id": item.image_id,
                    "display_name": item.path.name,
                    "status": status,
                    "accepted": item.image_id in accepted_ids,
                    "needs_review": item.image_id in review_ids,
                    "draft": valid_draft,
                    **({"revision_draft": True} if any(d.get("revision_draft") for d in drafts) else {}),
                }
            )
        return {"dataset_id": dataset_id, "items": records, "counts": counts, "total": len(records)}

    def labels(self, dataset_id: str | None = None) -> dict[str, Any]:
        from .config import DEFAULT_PROJECT_LABELS

        values = self._labels_by_dataset.get(dataset_id or "")
        return {
            "labels": [dict(label) for label in (values or DEFAULT_PROJECT_LABELS)],
            "source": "manifest" if values else "default",
            "dataset_id": dataset_id,
        }

    @_exclusive_session_mutation
    def reclassify(self, session_id: str, *, request_id: str, base_revision: int, class_id: str) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        if not class_id or len(class_id) > 64:
            raise ProtocolError("validation_failed", "class_id is invalid")
        sess = self.get_session(session_id)
        self._require_revision(sess, base_revision)
        old = sess.class_id
        sess.class_id = class_id
        if sess.core is not None:
            sess.core.class_id = class_id
            sess.core.revision += 1
            sess.core._operations.append({"sequence": len(sess.core._operations) + 1, "kind": "reclassify", "parameters": {"old": old, "new": class_id, "actor": self.actor, "timestamp": _now()}})
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    def diagnostics(self) -> dict[str, Any]:
        return {
            "protocol_version": PROTOCOL_VERSION,
            "backend": self.setup.get("name"),
            "setup_state": self.setup.get("setup_state", "ready"),
            "cpu_only": True,
            "sessions": [{"session_id": s.protocol_session_id, "revision": s.revision, "job_status": s.job_status, "last_error": s.last_error} for s in self._sessions.values()],
            "redaction": {"paths": True, "secrets": True, "images": True, "masks": True, "network_upload": False},
        }

    def update_info(self) -> dict[str, Any]:
        return {
            "app_version": "0.1.0",
            "build_identity": "segvision-engineering-local",
            "protocol_version": PROTOCOL_VERSION,
            "sidecar_version": "0.1.0",
            "model": {
                "name": self.setup.get("name"),
                "checkpoint_sha256": self.setup.get("checkpoint_sha256"),
                "verified": bool(self.setup.get("approved", False)),
            },
            "channel": "offline-manual",
            "update_channel": {"name": "offline-manual", "network_enabled": False},
            "release_authority": self.setup.get("release_authority"),
            "automatic_network_update": False,
            "telemetry": False,
            "crash_upload": False,
            "remote_inference": False,
        }

    def update_verify(self, package_path: str | None) -> dict[str, Any]:
        if not package_path:
            raise ProtocolError("validation_failed", "local update package is required")
        return {"verified": False, "reason": "signed release authority is not configured", "path_supplied": True}

    @_exclusive_session_mutation
    def begin_manual_empty(
        self,
        session_id: str,
        *,
        request_id: str,
        base_revision: int,
        roi_xyxy: list[int] | None = None,
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        handoff = self._annotation_handoff
        if handoff and handoff.session_id == session_id and handoff.awaiting_label_choice:
            raise ProtocolError("validation_failed", "請先選擇要編輯的標註類別，再開始編輯。")
        if sess.controller is None:
            if roi_xyxy is None:
                raise ProtocolError("validation_failed", "manual editing requires a work-area rectangle")
            self._require_revision(sess, base_revision)
            core = self.engine.start(
                sess.image,
                sess.item.image_id,
                sess.class_id,
                roi_xyxy,
                CVRecipe.disabled(sess.class_id),
            )
            accepted, review = self._stores(sess)
            controller = AnnotationController(
                core,
                accepted_store=accepted,
                review_store=review,
                actor=self.actor,
            )
            sess.core = core
            sess.controller = controller
            core.begin_manual_empty()
            controller.state = WorkflowState.MANUAL_EMPTY
            sess.workflow_state = controller.state
            snap = self.snapshot(session_id)
            self._remember(session_id, request_id, snap)
            return snap
        self._require_revision(sess, base_revision)
        sess.controller.manual_empty()
        sess.workflow_state = sess.controller.state
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def expand_roi(self, session_id: str, *, request_id: str, base_revision: int) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        if sess.controller is None:
            raise ProtocolError("validation_failed", "no core session")
        self._require_revision(sess, base_revision)
        self._run_sync(sess, request_id, "expand", sess.controller.expand_roi)
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def extend_edit_bottom(
        self, session_id: str, *, request_id: str, base_revision: int, bottom_y_exclusive: int,
    ) -> dict[str, Any]:
        return self._extend_edit_crop(session_id, request_id, base_revision, bottom_y_exclusive, edge=None)

    @_exclusive_session_mutation
    def extend_edit_edge(
        self, session_id: str, *, request_id: str, base_revision: int, edge: str, coordinate: int,
    ) -> dict[str, Any]:
        return self._extend_edit_crop(session_id, request_id, base_revision, coordinate, edge=edge)

    def _extend_edit_crop(
        self, session_id: str, request_id: str, base_revision: int, coordinate: int, *, edge: str | None,
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        if sess.controller is None:
            raise ProtocolError("validation_failed", "select an editable mask first")
        self._require_revision(sess, base_revision)
        if edge is None:
            sess.controller.extend_edit_bottom(coordinate)
        else:
            sess.controller.extend_edit_edge(edge, coordinate)
        sess.workflow_state = sess.controller.state
        sess.acknowledged.clear()
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def acknowledge_warning(
        self, session_id: str, *, request_id: str, base_revision: int, warning_code: str
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        self._require_revision(sess, base_revision)
        if warning_code and warning_code not in sess.acknowledged:
            sess.acknowledged.append(warning_code)
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    def _accepted_mask(self, sess: DesktopSession) -> np.ndarray:
        controller = sess.controller
        if controller is None:
            raise ProtocolError("validation_failed", "no core session")
        result = getattr(controller, "_accept_pending", None) or controller.last_result
        mask = getattr(result, "full_image_mask", None)
        if not isinstance(mask, np.ndarray):
            raise ProtocolError("validation_failed", "accepted mask is unavailable")
        return np.asarray(mask, dtype=bool)

    def _match_prototype_and_maybe_lock(self, sess: DesktopSession, request_id: str) -> dict[str, Any]:
        try:
            matched = self.prototype.match(sess.image)
        except Exception as exc:  # noqa: BLE001
            sess.prototype_status = {
                "matched": False,
                "abstained": True,
                "note": f"DINO match failed: {exc}",
                "roi": None,
            }
            return self.snapshot(sess.protocol_session_id)
        if matched.abstain or matched.roi is None:
            sess.prototype_status = {
                "matched": False,
                "abstained": True,
                "note": matched.reason,
                "roi": None,
            }
            return self.snapshot(sess.protocol_session_id)
        snap = self.lock_roi(
            sess.protocol_session_id,
            request_id=f"{request_id}:proto",
            base_revision=0,
            class_id=sess.item.class_id,
            roi=list(matched.roi),
            recipe_id=None,
            output_root=sess.output_root,
        )
        snap["prototype"] = {
            "matched": True,
            "abstained": False,
            "note": matched.reason,
            "roi": list(matched.roi),
        }
        sess.prototype_status = snap["prototype"]
        return snap

    @_exclusive_session_mutation
    def accept(
        self,
        session_id: str,
        *,
        request_id: str,
        base_revision: int,
        acknowledge_warnings: list[str],
        output_root: str | None,
        fit_prototype: bool = False,
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        if sess.controller is None:
            raise ProtocolError("validation_failed", "no core session")
        self._require_revision(sess, base_revision)
        require_new_destination(sess, output_root)
        if output_root:
            sess.output_root = output_root
            self._output_roots[sess.dataset_id] = output_root
            accepted, review = self._stores(sess)
            sess.controller.accepted_store = accepted
            sess.controller.review_store = review
        acks = list(dict.fromkeys([*sess.acknowledged, *acknowledge_warnings]))
        try:
            if sess.controller.state == WorkflowState.SAVE_FAILED:
                sess.controller.retry_save()
            else:
                sess.controller.accept(acknowledge_warnings=acks)
        except Exception as exc:
            sess.workflow_state = sess.controller.state
            sess.last_error = str(exc)
            raise
        sess.workflow_state = sess.controller.state
        sess.last_error = None
        if sess.controller.state == WorkflowState.ACCEPTED and sess.controller.last_result is not None:
            result = sess.controller.last_result
            from segvision.core.draft_checkpoint import restore_checkpoint

            assert sess.core is not None
            lineage = getattr(sess.core, "_draft_lineage_id", sess.core.session_id)
            verified: dict[tuple[str, str], bool] = {}

            def same_recoverable_lineage(record: dict[str, Any], mask: np.ndarray) -> bool:
                checkpoint = record.get("checkpoint")
                if (not isinstance(checkpoint, dict) or record.get("class_id") != sess.class_id
                    or record.get("image_id") != sess.item.image_id or record.get("protocol_version") != PROTOCOL_VERSION):
                    return False
                digest = checkpoint.get("sha256")
                if not isinstance(digest, str):
                    return False
                key = (digest, __import__("hashlib").sha256(mask.tobytes()).hexdigest())
                if key in verified:
                    return verified[key]
                restored = None
                try:
                    restored, _ = restore_checkpoint(self.engine, sess.image, sess.item.image_id, sess.class_id, checkpoint, mask)
                    verified[key] = getattr(restored, "_draft_lineage_id", None) == lineage
                except (PersistenceError, TypeError, ValueError, KeyError, OSError):  # Retain invalid drafts.
                    verified[key] = False
                finally:
                    if restored is not None:
                        restored.close()
                return verified[key]

            self._draft_store(sess).discard_resumable(
                dataset_id=sess.dataset_id,
                item_id=sess.item.item_id,
                checkpoint_validator=same_recoverable_lineage,
            )
            sess.persist = {
                "kind": "accepted",
                "path": str(getattr(result, "sidecar_path", "") or ""),
                "training_eligible": True,
            }
        snap = self.snapshot(session_id)
        if fit_prototype and sess.workflow_state == WorkflowState.ACCEPTED:
            try:
                mask = self._accepted_mask(sess)
                self.prototype.fit(sess.image, mask)
                snap["prototype"] = {
                    "teacher": True,
                    "matched": False,
                    "abstained": False,
                    "note": "DINO prototype fitted from Accept.",
                    "roi": None,
                }
                sess.prototype_status = snap["prototype"]
            except Exception as exc:  # noqa: BLE001
                snap["prototype"] = {
                    "teacher": False,
                    "matched": False,
                    "abstained": True,
                    "note": f"DINO fit failed: {exc}",
                    "roi": None,
                }
                sess.prototype_status = snap["prototype"]
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def needs_review(
        self,
        session_id: str,
        *,
        request_id: str,
        base_revision: int,
        reason: str,
        include_draft: bool,
        output_root: str | None,
    ) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        if sess.controller is None:
            raise ProtocolError("validation_failed", "no core session")
        self._require_revision(sess, base_revision)
        require_new_destination(sess, output_root)
        if output_root:
            sess.output_root = output_root
            self._output_roots[sess.dataset_id] = output_root
            accepted, review = self._stores(sess)
            sess.controller.accepted_store = accepted
            sess.controller.review_store = review
        sess.controller.needs_review(reason, include_draft=include_draft)
        sess.review_reason = reason
        sess.workflow_state = sess.controller.state
        sess.persist = {"kind": "needs_review", "training_eligible": False, "reason": reason}
        snap = self.snapshot(session_id)
        self._remember(session_id, request_id, snap)
        return snap

    @_exclusive_session_mutation
    def close(self, session_id: str, *, request_id: str, base_revision: int) -> dict[str, Any]:
        cached = self._replay(session_id, request_id)
        if cached is not None:
            return cached
        sess = self.get_session(session_id)
        self._require_revision(sess, base_revision, allow_pending_draft=True)
        if sess.core is not None:
            sess.core.close()
        sess.closed = True
        for token in sess.comparison_tokens:
            self.assets.discard(token)
        sess.comparison_tokens = ()
        snap: dict[str, Any] = {
            "protocol_session_id": session_id,
            "workflow_state": sess.workflow_state.value,
            "revision": sess.revision,
            "candidates": [],
            "prompt_points": [],
            "frozen_regions": [],
            "pass_index": 0,
            "warnings": [],
            "job": {"job_id": None, "kind": None, "status": None},
            "assets": {
                "source_image": None,
                "thumbnail": None,
                "mask": None,
                "locked_foreground": None,
                "locked_background": None,
                "disagreement_mask": None,
                "crop_edge_risk_mask": None,
            },
            "controls": {"next": sess.workflow_state in _TERMINAL},
            "closed": True,
        }
        self._remember(session_id, request_id, snap)
        self._sessions.pop(session_id, None)
        with self._lock:
            handoff = self._annotation_handoff
            if handoff and handoff.session_id == session_id:
                self._annotation_handoff = None
                self._remove_annotation_dataset(handoff.dataset_id)
                self._idempotency.pop(("create", handoff.task_id), None)
                handoff.directory.cleanup()
        return snap

    def cancel(self, session_id: str, job_id: str) -> dict[str, Any]:
        job = self._tokens.get(job_id)
        if job is None:
            raise ProtocolError("not_found", "job not found")
        if job.session_id != session_id:
            raise ProtocolError("not_found", "job does not belong to session")
        sess = self._sessions.get(session_id)
        if sess is None or sess.job_id != job_id or sess.job_status != "running":
            raise ProtocolError("validation_failed", "job is no longer active")
        if not self.jobs.cancel(job):
            raise ProtocolError("validation_failed", "running model work cannot be cancelled safely")
        if sess.job_id == job_id:
            sess.job_status = "cancelled"
        return {"job_id": job_id, "status": "cancelled"}
