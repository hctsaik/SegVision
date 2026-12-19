"""Dataset workspace. Browser inputs identify granted resources, never paths."""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
import zlib
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
from PIL import Image

from segvision.adapters.batch_export import ExportEntry, export_pairs, validate_destination
from segvision.adapters.drafts import DraftStore
from segvision.adapters.mask_comparison import read_pair
from segvision.adapters.png_sidecar import AcceptedStore, ReviewStore
from segvision.core.errors import SegVisionError
from segvision.core.geometry import CropContext, reconstruct_full_mask, validate_roi
from segvision.core.recipe import CVRecipe
from segvision.gui.controller import AnnotationController, WorkflowState

from .batch_queue import BatchQueue, CapacityPause
from .datasets import Dataset, DatasetItem, open_dataset_file
from .errors import ProtocolError
from .explorer import (
    SOURCES,
    Row,
    draft_path,
    identity,
    offset_of,
    quality_row,
    read_rgb,
    require,
    status,
)
from .mask_comparison import compare_masks

if TYPE_CHECKING:
    from .service import DesktopApplication

_FIELDS = {
    "query": "query_id offset search status problems sort descending source min_area max_area",
    "thumbnail": "item_id",
    "plan": "plan_id query_id operation source item_ids exclude_ids roi source_item_id recipe offset",
    "start": "plan_id offset",
    "suggestions": "item_id",
    "adopt": "item_id session_id result_id",
    "discard": "item_id",
    "close": "",
    **dict.fromkeys(("progress", "pause", "resume", "retry", "cancel"), "job_id offset"),
}
_META = {"op", "request_id", "grant_id", "base_revision", "output_grant_id", "destination_grant_id"}


def _sha(rgb: np.ndarray) -> str:
    return hashlib.sha256(rgb.tobytes()).hexdigest()


def _size(ds: Dataset, item: DatasetItem) -> tuple[int, int]:
    with open_dataset_file(ds.root, item.path) as stream, Image.open(stream) as image:
        return image.height, image.width


def _stable(ok: bool) -> None:
    if not ok:
        raise ProtocolError("revision_conflict", "影像、授權或既有成果已變更，請重新檢查。")


@dataclass(frozen=True)
class Suggestions:
    source_hash: str
    shape: tuple[int, int]
    roi: tuple[int, int, int, int]
    recipe_hash: str
    model: str
    masks: dict[str, bytes]

    @property
    def size(self) -> int:
        return sum(map(len, self.masks.values()))

    def unpack(self, k: str) -> np.ndarray:
        if k not in self.masks:
            raise ProtocolError("not_found", "候選已失效。")
        return np.frombuffer(zlib.decompress(self.masks[k]), dtype=np.bool_).reshape(self.shape)


class Workspace:
    max_bytes = 128 * 1024**2

    def __init__(
        self,
        app: DesktopApplication,
        ds: Dataset,
        grant: str,
        output: Path,
        output_grant: str | None,
    ):
        self.app, self.ds, self.grant, self.output, self.output_grant = (
            app,
            ds,
            grant,
            output,
            output_grant,
        )
        self.dataset_identity = identity(ds.root)[:2]
        self.output_identity = identity(output)[:2]
        self.closed = False
        self.ex = app.dataset_explorer(ds)
        self.ex.output = output
        self.ex.check = self.check
        self.job: BatchQueue | None = None
        self.planned: BatchQueue | None = None
        self.destination: tuple[str | None, Path | None] = (None, None)
        self.proposals: dict[str, Suggestions] = {}
        self.tokens: dict[str, list[str]] = {}
        self.commands = threading.RLock()
        self.replays: OrderedDict[str, tuple[str, Row]] = OrderedDict()

    def check(self) -> None:
        ds = self.ds
        if (
            self.closed
            or self.app._datasets.get(ds.dataset_id) is not ds
            or self.app._dataset_grants.get(ds.dataset_id) != self.grant
            or identity(ds.root)[:2] != self.dataset_identity
            or self.output_identity
            and identity(self.output)[:2] != self.output_identity
            or not ds.root.is_dir()
            or ds.root.resolve() != ds.root
            or self.output.resolve() != self.output
            or self.app._annotation_handoff
            and self.app._annotation_handoff.dataset_id == ds.dataset_id
        ):
            raise ProtocolError("unauthorized", "圖片或輸出授權已失效。")

    def close(self) -> None:
        self.closed = True
        if self.job:
            with self.job.lock:
                if self.job.state in ("paused", "running"):
                    self.job.control("cancel")
        with self.ex.lock:
            for k in tuple(self.proposals):
                self._drop(k)
            self.ex.clear()
            if self.app._dataset_explorers.get(self.ds.dataset_id) is self.ex:
                self.app._dataset_explorers.pop(self.ds.dataset_id, None)
        self.replays.clear()

    def _item(self, key: Any) -> DatasetItem:
        if not isinstance(key, str) or key not in self.ex.by_id:
            raise ProtocolError("not_found", "影像不屬於目前的資料集。")
        return self.ex.by_id[key]

    def _drop(self, k: str) -> None:
        with self.ex.lock:
            self.proposals.pop(k, None)
            self.ex.suggestions.discard(k)
            self.ex._quality.pop(("suggestion", k), None)
            for t in self.tokens.pop(k, []):
                self.app.assets.discard(t)

    def _can_propose(self, item: DatasetItem) -> bool:
        default = self.ds.root / "accepted"
        if status(self.ds, item, self.output) != "unstarted" or (
            default != self.output
            and default.exists()
            and (default.resolve() != default or status(self.ds, item, default) != "unstarted")
        ):
            return False
        return not any(
            s.item.item_id == item.item_id
            and s.dataset_id == self.ds.dataset_id
            and not s.closed
            and (
                s.core is not None
                or s.saved_annotation is not None
                or s.job_status == "running"
                or s.persist.get("draft")
            )
            for s in tuple(self.app._sessions.values())
        )

    def _proposal(
        self, item: DatasetItem, rgb: np.ndarray, roi: tuple[int, int, int, int], recipe: CVRecipe
    ) -> Suggestions:
        app = self.app
        _stable(self._can_propose(item))
        if (
            not app._real_ready.is_set()
            or not app.setup.get("approved")
            or app.setup.get("setup_state") != "ready"
        ):
            raise ProtocolError("engine_unavailable", "模型未就緒，請檢查本機引擎。")
        session = app.engine.start(rgb, item.image_id, item.class_id, roi, recipe)
        try:
            candidates = session.propose().candidates
            masks = {
                uuid.uuid4().hex: zlib.compress(
                    reconstruct_full_mask(c.mask, session.context).tobytes()
                )
                for c in candidates
                if c.mask.any()
            }
            require(1 <= len(masks) <= 3, "沒有可用候選，請手動框選。")
            return Suggestions(
                _sha(rgb),
                rgb.shape[:2],
                roi,
                recipe.recipe_hash,
                str(getattr(app.backend, "model_version", app.setup["name"])),
                masks,
            )
        finally:
            session.close()

    def _put(self, item: DatasetItem, value: Suggestions) -> None:
        with self.ex.lock:
            self.check()
            _stable(self._can_propose(item) and item.item_id not in self.proposals)
            require(value.size <= self.max_bytes, "單張候選超出暫存上限。")
            if value.size + sum(x.size for x in self.proposals.values()) > self.max_bytes:
                raise CapacityPause()
            self.proposals[item.item_id] = value
            self.ex.suggestions.add(item.item_id)

    def _get(self, item: DatasetItem) -> Suggestions:
        with self.ex.lock:
            result = self.proposals.get(item.item_id)
        if result is None:
            raise ProtocolError("not_found", "候選已釋放，請重新計算。")
        rgb = read_rgb(self.ds, item)
        if (
            not self._can_propose(item)
            or result.shape != rgb.shape[:2]
            or result.source_hash != _sha(rgb)
        ):
            self._drop(item.item_id)
            raise ProtocolError("revision_conflict", "已有草稿或來源已變更，請重新開圖。")
        return result

    def _show(self, item: DatasetItem) -> Row:
        value = self._get(item)
        with self.ex.lock:
            self.check()
            _stable(self.proposals.get(item.item_id) is value)
            rows = []
            for t in self.tokens.pop(item.item_id, []):
                self.app.assets.discard(t)
            sig = identity(item.path)

            def recheck() -> None:
                self.check()
                _stable(identity(item.path) == sig and self.proposals.get(item.item_id) is value)

            tokens = self.tokens[item.item_id] = []
            for key in value.masks:
                token = self.app.assets.put_mask(
                    value.unpack(key),
                    session_id="dataset:" + self.ds.dataset_id,
                    revision=0,
                    ttl_s=120,
                    check=recheck,
                )
                tokens.append(token)
                rows.append({"result_id": key, "token": token})
            return {
                "results": rows,
                "roi": value.roi,
                "recipe_hash": value.recipe_hash,
                "model": value.model,
            }

    def _adopt(self, item: DatasetItem, body: Row) -> Row:
        app = self.app
        sid = body.get("session_id")
        require(
            isinstance(sid, str)
            and type(body.get("base_revision")) is int
            and isinstance(body.get("result_id"), str)
        )
        sess = app.get_session(body["session_id"])
        if (
            sess.item is not item
            or sess.dataset_grant != self.grant
            or sess.dataset_id != self.ds.dataset_id
        ):
            raise ProtocolError("unauthorized", "候選不屬於目前影像。")
        with sess.mutation_lock:
            app._require_revision(sess, body["base_revision"])
            result = self._get(item)
            _stable(result.source_hash == _sha(sess.image))
            mask = result.unpack(body["result_id"])
            digest = _sha(mask)
            source = {
                "kind": "prediction",
                "version": "batch-" + result.model,
                "sha256": digest,
                "identity": hashlib.sha256(
                    (result.source_hash + digest + result.recipe_hash + str(result.roi)).encode()
                ).hexdigest(),
            }
            core = app.engine.start(
                sess.image,
                item.image_id,
                item.class_id,
                result.roi,
                CVRecipe.disabled(item.class_id),
            )
            try:
                core.import_mask(mask, revision_source=source)
                controller = AnnotationController(core, actor=app.actor)
                controller.state = WorkflowState.LOCAL_EDITING
                staged = replace(
                    sess,
                    core=core,
                    controller=controller,
                    workflow_state=controller.state,
                    persist={},
                    revision_source=source,
                    comparison=None,
                    acknowledged=[],
                )
                snap = app._snapshot_for(staged)
                with app._lock:
                    self.check()
                    _stable(not sess.closed and self._get(item) is result)
                    app._autosave(staged, snap)
                    require(snap["draft"]["state"] == "saved", "候選草稿儲存失敗，請重試。")
                    sess.core, sess.controller, sess.workflow_state = (
                        core,
                        controller,
                        controller.state,
                    )
                    sess.revision, sess.persist, sess.revision_source = (
                        core.revision,
                        staged.persist,
                        source,
                    )
                    sess.comparison = None
                    sess.acknowledged = []
                    self._drop(item.item_id)
                return snap
            finally:
                if sess.core is not core:
                    core.close()

    def _scan(self, item: DatasetItem, rgb: np.ndarray, source: str) -> Row:
        key = _sha(rgb)
        crop = None
        mask = None
        refs = None
        if source == "accepted":
            store = AcceptedStore(self.output, read_only=True)
            pair = store.load_for_image(item.image_id)
            require(pair is not None or not self.ex.version(item)[1], "已接受的配對損壞。")
            if pair:
                _stable(
                    pair.sidecar["image"]["source_sha256"] == key
                    and pair.sidecar["class_id"] == item.class_id
                )
                mask = store.load_mask(pair)
                crop = validate_roi(pair.sidecar["geometry"]["crop_rect_full"], rgb.shape[:2])
        elif source == "review":
            review = ReviewStore(self.output, read_only=True)
            record = review.load_for_review(item.image_id)
            require(record is not None or not self.ex.version(item)[2], "待複核的配對損壞。")
            if record:
                # v1 and v2 review records carry the image ID and RGB identity,
                # but no class field. Use the dataset class for those records.
                _stable(
                    record["source_sha256"] == key
                    and record.get("class_id", item.class_id) == item.class_id
                )
                draft = review.load_review_mask(record)
                if draft is not None:
                    h, w = rgb.shape[:2]
                    crop = validate_roi(record["crop_rect_full"], (h, w))
                    mask = reconstruct_full_mask(
                        draft,
                        CropContext(h, w, validate_roi(record["user_roi_full"], (h, w)), crop),
                    )
        elif source == "draft":
            path = draft_path(self.ds, item)
            if path.is_dir() and path.resolve() == path and any(path.glob("*.json")):
                metadata, mask = DraftStore(self.ds.root).load_with_mask(
                    dataset_id=self.ds.dataset_id, item_id=item.item_id, source_sha256=key
                )
                _stable(metadata["class_id"] == item.class_id)
                if metadata.get("crop_rect_xyxy"):
                    crop = validate_roi(metadata["crop_rect_xyxy"], rgb.shape[:2])
        elif source == "suggestion" and item.item_id in self.proposals:
            suggestion = self._get(item)
            values = {k: suggestion.unpack(k) for k in suggestion.masks}
            mask = values.pop(next(iter(values)))
            refs = values
        if mask is not None:
            _stable(mask.shape == rgb.shape[:2])
        data = quality_row(f"{rgb.shape}:{key}", mask, crop=crop, references=refs)
        if (self.ds.root / "mask-pairs.json").exists():
            try:
                match = read_pair(
                    self.ds.root,
                    image_id=item.image_id,
                    class_id=item.class_id,
                    source=rgb,
                    check=self.check,
                )
                if match.reference is not None:
                    data["iou"] = compare_masks(
                        match.prediction.mask, match.reference.mask, check=self.check
                    )[0]["iou"]
                    if data["iou"] < 0.9:
                        data["problems"].append("low-iou")
            except ProtocolError as exc:
                if exc.code == "unauthorized":
                    raise
                if "找不到符合影像" not in exc.message:
                    data["comparison_error"] = exc.message
        return data

    def plan(self, body: Row, destination: Path | None) -> Row:
        require(
            self.job is None or self.job.state in ("completed", "cancelled"),
            "請先完成或取消目前批次。",
        )
        if "plan_id" in body:
            if not self.planned or self.planned.id != body["plan_id"]:
                raise ProtocolError("stale_job", "批次計畫已變動。")
            require(not (set(body) - _META - {"plan_id", "offset"}), "不可在分頁時變更計畫。")
            return {**self.planned.view(offset_of(body)), "plan_id": self.planned.id}
        source, items = self.ex.selection(body)
        operation = body.get("operation")
        source = body.get("source", source)
        require(operation in ("scan", "propose", "export") and source in SOURCES)
        roi = (0, 0, 0, 0)
        recipe = CVRecipe.disabled(self.ds.class_id)
        size = None
        source_image = None
        if operation == "propose":
            base = self._item(body.get("source_item_id"))
            source_image = (base.path, identity(base.path))
            try:
                size = _size(self.ds, base)
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                raise ProtocolError("validation_failed", "來源影像已變更或無法開啟。") from exc
            require(isinstance(body.get("roi"), list), "請指定來源黃框。")
            try:
                roi = validate_roi(body["roi"], size)
                if body.get("recipe") is not None:
                    require(isinstance(body["recipe"], dict))
                    recipe = CVRecipe.from_dict(body["recipe"], expected_class_id=base.class_id)
                    require(
                        recipe.enabled
                        and recipe.working_long_side <= 4096
                        and max(
                            recipe.open_radius_px, recipe.close_radius_px, recipe.median_blur_px
                        )
                        <= 127,
                        "配方未啟用或超出運算範圍。",
                    )
            except (SegVisionError, TypeError, ValueError) as exc:
                raise ProtocolError(
                    "validation_failed", "請確認黃框、固定配方參數及類別。"
                ) from exc
        if operation == "export":
            if not destination or not body.get("destination_grant_id"):
                raise ProtocolError("unauthorized", "請另選空白匯出資料夾。")
            try:
                validate_destination(self.output, destination)
                validate_destination(self.ds.root, destination)
            except (ValueError, OSError) as exc:
                raise ProtocolError(
                    "validation_failed", "匯出目的地必須是獨立的空白資料夾。"
                ) from exc
        dest_identity = identity(destination)[:2] if destination else None
        frozen = {k.item_id: self.ex.version(k) for k in items}
        entries: dict[str, ExportEntry] = {}

        def work(k: str) -> Callable[[], None]:
            self.check()
            item = self._item(k)
            _stable(frozen[k] == self.ex.version(item))
            if source_image:
                _stable(identity(source_image[0]) == source_image[1])
            try:
                rgb = read_rgb(self.ds, item)
                if operation == "propose":
                    suggestions = self._proposal(item, rgb, roi, recipe)
                elif operation == "scan":
                    metrics = self._scan(item, rgb, source)
                else:
                    pair = AcceptedStore(self.output, read_only=True).load_for_image(item.image_id)
                    if pair is None:
                        raise ProtocolError("revision_conflict", "配對失效。")
                    _stable(
                        pair.sidecar["image"]["source_sha256"] == _sha(rgb)
                        and pair.sidecar["class_id"] == item.class_id
                        and rgb.shape[:2]
                        == (pair.sidecar["mask"]["height"], pair.sidecar["mask"]["width"])
                    )
                    entry = ExportEntry.read(k, pair)
            except Exception:
                with queue.lock:
                    if (
                        operation == "scan"
                        and queue.state != "cancelling"
                        and not self.closed
                        and frozen[k] == self.ex.version(item)
                    ):
                        self.check()
                        self.ex.update(item, source, {"error": "來源讀取失敗，請檢查影像及遮罩。"})
                raise

            def publish() -> None:
                self.check()
                _stable(frozen[k] == self.ex.version(item))
                if operation == "propose":
                    _stable(
                        source_image is not None and identity(source_image[0]) == source_image[1]
                    )
                    self._put(item, suggestions)
                elif operation == "scan":
                    self.ex.update(item, source, metrics)
                else:
                    entries[k] = entry

            return publish

        def finish() -> Row:
            assert destination is not None

            def check(stage: str) -> None:
                if (
                    destination.resolve() != destination
                    or identity(destination)[:2] != dest_identity
                ):
                    raise ProtocolError("unauthorized", "匯出目的地已變更。")
                if stage == "cleanup":
                    return
                with queue.condition:
                    queue.condition.wait_for(lambda: queue.state != "paused")
                self.check()
                _stable(queue.state != "cancelling")
                if stage == "publish":
                    _stable(all(frozen[k] == self.ex.version(self._item(k)) for k in entries))

            excluded = [
                {"item_id": k, "reason": row["reason"]}
                for k, row in queue.rows.items()
                if k not in entries
            ]
            return export_pairs(
                self.output,
                destination,
                queue.id,
                list(entries.values()),
                excluded,
                check=check,
                guard=queue.lock,
            )

        queue = BatchQueue(
            self.app.jobs,
            {i.item_id: i.path.relative_to(self.ds.root).as_posix() for i in items},
            work,
            finish=finish if operation == "export" else None,
        )
        for item in items:
            self.check()
            k = item.item_id
            try:
                if operation == "propose":
                    if _size(self.ds, item) != size or item.class_id != recipe.class_id:
                        queue.exclude(k, "skipped", "影像尺寸或類別與來源不同。")
                    elif not self._can_propose(item) or k in self.proposals:
                        queue.exclude(k, "conflict", "已有成果、候選或未完成操作。")
                elif operation == "export" and status(self.ds, item, self.output) != "accepted":
                    queue.exclude(k, "skipped", "沒有已驗證可訓練配對。")
            except (
                OSError,
                ValueError,
                SegVisionError,
                ProtocolError,
                Image.DecompressionBombError,
            ):
                queue.exclude(k, "conflict", "影像或配對無法讀取。")
        self.destination = (body.get("destination_grant_id"), destination)
        self.planned = queue
        queue.metadata = {
            "operation": operation,
            "source": source,
            "roi": roi if operation == "propose" else None,
            "recipe_hash": recipe.recipe_hash if recipe.enabled else None,
        }
        return {**queue.view(offset_of(body)), "plan_id": queue.id}

    def execute(self, body: Row, destination: Path | None) -> Row:
        self.check()
        op = body["op"]
        if op == "plan":
            return self.plan(body, destination)
        if op == "suggestions":
            return self._show(self._item(body.get("item_id")))
        if op == "discard":
            self._drop(self._item(body.get("item_id")).item_id)
            return {"discarded": True}
        if op == "adopt":
            return self._adopt(self._item(body.get("item_id")), body)
        if op == "start":
            if not self.planned or self.planned.id != body.get("plan_id"):
                raise ProtocolError("stale_job", "請重新預檢。")
            _stable(self.destination == (body.get("destination_grant_id"), destination))
            self.job, self.planned = self.planned, None
            self.job.start()
        else:
            if not self.job or self.job.id != body.get("job_id"):
                raise ProtocolError("not_found", "批次不存在。")
            if op != "progress":
                if op == "retry":
                    require(self.planned is None, "請先處理新計畫。")
                    _stable(self.destination == (body.get("destination_grant_id"), destination))
                self.job.control(op)
        return self.job.view(offset_of(body))


def dispatch(
    app: DesktopApplication,
    dataset_id: str,
    body: Row,
    *,
    dataset_root: str | None = None,
    output_root: str | None = None,
    destination_root: str | None = None,
) -> Row:
    op = body.get("op")
    if not isinstance(op, str) or op not in _FIELDS:
        raise ProtocolError("validation_failed", "資料集操作不支援。")
    offset_of(body)
    require(not (set(body) - _META - set(_FIELDS[op].split())), "資料集欄位不符。")
    ds = app._datasets.get(dataset_id)
    grant = body.get("grant_id")
    if (
        not ds
        or not grant
        or grant != app._dataset_grants.get(dataset_id)
        or (app._annotation_handoff and app._annotation_handoff.dataset_id == dataset_id)
        or (dataset_root and Path(dataset_root).resolve() != ds.root)
    ):
        raise ProtocolError("unauthorized", "資料集授權不符。")
    output = Path(output_root) if output_root else ds.root / "accepted"
    output_grant = body.get("output_grant_id")
    if (
        output_grant and (not isinstance(output_grant, str) or not output_root)
    ) or output.resolve() != output:
        raise ProtocolError("unauthorized", "輸出授權不符。")
    destination = Path(destination_root) if destination_root else None
    if destination and (
        not body.get("destination_grant_id") or destination.resolve() != destination
    ):
        raise ProtocolError("unauthorized", "目的地授權不符。")
    with app._lock:
        ws = app._batch_workspaces.get(dataset_id)
        if ws and (
            ws.ds is not ds
            or ws.grant != grant
            or ws.output != output
            or ws.output_grant != output_grant
        ):
            ws.close()
            del app._batch_workspaces[dataset_id]
            ws = None
        if op == "close":
            if ws:
                ws.close()
                del app._batch_workspaces[dataset_id]
            else:
                explorer = app._dataset_explorers.pop(dataset_id, None)
                if explorer is not None:
                    explorer.clear()
            return {"closed": True}
        if not ws:
            ws = Workspace(app, ds, grant, output, output_grant)
            app._batch_workspaces[dataset_id] = ws
    if op == "query":
        return ws.ex.query(body)
    if op == "thumbnail":
        return {"token": ws.ex.thumbnail(ws._item(body.get("item_id")))}
    if op in ("progress", "suggestions"):
        return ws.execute(body, destination)
    rid = body.get("request_id")
    if not isinstance(rid, str) or not 0 < len(rid) <= 256:
        raise ProtocolError("validation_failed", "需要有效的請求編號。")
    fingerprint = hashlib.sha256(
        json.dumps([body, destination_root], sort_keys=True).encode()
    ).hexdigest()
    with ws.commands:
        ws.check()
        previous = ws.replays.get(rid)
        if previous:
            require(previous[0] == fingerprint, "請求編號已被其他操作使用。")
            return previous[1]
        result = ws.execute(body, destination)
        ws.replays[rid] = (fingerprint, result)
        while len(ws.replays) > 128:
            ws.replays.popitem(last=False)
        return result
