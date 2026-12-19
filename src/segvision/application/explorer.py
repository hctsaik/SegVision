"""Read-only, paged data-set snapshots. No image sessions are created here."""

from __future__ import annotations

import hashlib
import io
import json
import threading
import uuid
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from segvision.adapters.drafts import DraftStore
from segvision.adapters.png_sidecar import AcceptedStore, ReviewStore, _storage_key
from segvision.core.errors import PersistenceError

from .assets import AssetStore
from .datasets import Dataset, DatasetItem, open_dataset_file
from .errors import ProtocolError
from .qa import analyze_mask

PAGE = 64
SOURCES = ("accepted", "draft", "review", "suggestion")
PROBLEMS = {
    "empty",
    "missing",
    "fragments",
    "holes",
    "boundary",
    "disagreement",
    "duplicate",
    "inconsistent",
    "low-iou",
    "error",
    "unknown",
}
STATUSES = ("unstarted", "draft", "accepted", "needs-review", "conflict-or-corrupt", "save-failed")
Row = dict[str, Any]


def require(condition: bool, message: str = "查詢參數無效。") -> None:
    if not condition:
        raise ProtocolError("validation_failed", message)


def offset_of(body: Row) -> int:
    value = body.get("offset", 0)
    require(type(value) is int and value >= 0)
    return value


def identity(path: Path) -> tuple[int, ...]:
    try:
        s = path.lstat()
        return s.st_dev, s.st_ino, s.st_mtime_ns, s.st_ctime_ns, s.st_size
    except OSError:
        return ()


def read_rgb(ds: Dataset, item: DatasetItem) -> np.ndarray:
    with open_dataset_file(ds.root, item.path) as stream, Image.open(stream) as image:
        return np.asarray(image.convert("RGB"))


def quality_row(
    rgb_key: str,
    mask: np.ndarray | None,
    *,
    crop: tuple[int, int, int, int] | None = None,
    references: dict[str, np.ndarray] | None = None,
) -> Row:
    row: Row = {
        "rgb_key": rgb_key,
        "issues": [],
        "problems": [],
        "area": None,
        "fragments": None,
        "iou": None,
        "has_candidates": bool(references),
        "has_crop": crop is not None,
    }
    if mask is None:
        row["problems"].append("missing")
        return row
    row["mask_key"] = hashlib.sha256(mask.tobytes()).hexdigest()
    row["area"] = float(mask.mean())
    issues = analyze_mask(mask, crop_rect=crop, references=references)["issues"]
    row["issues"] = issues
    codes = Counter(i["code"] for i in issues)
    row["fragments"] = codes["TINY_COMPONENT"]
    categories = {
        "EMPTY_MASK": "empty",
        "TINY_COMPONENT": "fragments",
        "ENCLOSED_HOLE": "holes",
        "IMAGE_BOUNDARY_CONTACT": "boundary",
        "CROP_BOUNDARY_CONTACT": "boundary",
        "CANDIDATE_ADD": "disagreement",
        "CANDIDATE_REMOVE": "disagreement",
    }
    row["problems"] = sorted({categories[c] for c in codes if c in categories})
    return row


def draft_path(ds: Dataset, item: DatasetItem) -> Path:
    return (
        ds.root
        / "drafts"
        / DraftStore._safe_key(ds.dataset_id)
        / DraftStore._safe_key(item.item_id)
    )


def work_flags(ds: Dataset, item: DatasetItem, output: Path) -> Row:
    key = _storage_key(item.image_id) + ".json"
    draft = draft_path(ds, item)
    entries = []
    corrupt = draft.resolve() != draft or (output / "review").is_symlink()
    if not corrupt and draft.is_dir() and any(draft.glob("*.json")):
        entries = DraftStore(ds.root).inspect(dataset_id=ds.dataset_id, item_id=item.item_id)
        corrupt = any(not d["valid"] for d in entries)
    accepted = review = False
    if identity(output / key):
        accepted = AcceptedStore(output, read_only=True).load_for_image(item.image_id) is not None
        corrupt |= not accepted
    if identity(output / "review" / key):
        review = ReviewStore(output, read_only=True).load_for_review(item.image_id) is not None
        corrupt |= not review
    has_draft = any(d["valid"] for d in entries)
    current = (
        "conflict-or-corrupt"
        if corrupt
        else "accepted"
        if accepted
        else "needs-review"
        if review
        else "draft"
        if has_draft
        else "unstarted"
    )
    return {"status": current, "draft": has_draft, "accepted": accepted, "needs_review": review}


def status(ds: Dataset, item: DatasetItem, output: Path) -> str:
    return str(work_flags(ds, item, output)["status"])


class Explorer:
    def __init__(
        self,
        ds: Dataset,
        assets: AssetStore,
        output: Path | None = None,
        check: Callable[[], None] = lambda: None,
    ):
        self.ds, self.assets, self.output, self.check = (
            ds,
            assets,
            output or ds.root / "accepted",
            check,
        )
        self.by_id = {i.item_id: i for i in ds.items}
        self.lock = threading.RLock()
        self._slots = threading.BoundedSemaphore(2)
        self._thumbs: OrderedDict[str, tuple[tuple[int, ...], str, int]] = OrderedDict()
        self._quality: dict[tuple[str, str], tuple[Any, Row]] = {}
        self._queries: OrderedDict[str, tuple[str, list[str]]] = OrderedDict()
        self._statuses: dict[str, tuple[Any, Row]] = {}
        self._links: dict[Path, tuple[Any, dict[str, tuple[Path, ...]]]] = {}
        self.suggestions: set[str] = set()
        self._generation = 0

    def clear(self) -> None:
        with self.lock:
            self._generation += 1
            for _, token, _ in self._thumbs.values():
                self.assets.discard(token)
            self._thumbs.clear()
            self._quality.clear()
            self._queries.clear()
            self._statuses.clear()
            self._links.clear()
            self.suggestions.clear()

    def thumbnail(self, item: DatasetItem) -> str:
        with self._slots:
            self.check()
            sig = identity(item.path)
            with self.lock:
                generation = self._generation
                cached = self._thumbs.get(item.item_id)
                if cached and cached[0] == sig:
                    try:
                        self.assets.get(cached[1])
                        self._thumbs.move_to_end(item.item_id)
                        return cached[1]
                    except ProtocolError:
                        pass
            try:
                with open_dataset_file(self.ds.root, item.path) as f, Image.open(f) as image:
                    image.thumbnail((192, 192))
                    buf = io.BytesIO()
                    image.convert("RGB").save(buf, format="PNG")
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                raise ProtocolError("validation_failed", "縮圖無法讀取，請重試。") from exc
            self.check()
            with self.lock:
                require(
                    generation == self._generation and sig == identity(item.path), "縮圖已過期。"
                )
                cached = self._thumbs.pop(item.item_id, None)
                if cached:
                    if cached[0] == sig:
                        try:
                            self.assets.get(cached[1])
                            self._thumbs[item.item_id] = cached
                            return cached[1]
                        except ProtocolError:
                            pass
                    self.assets.discard(cached[1])
                data = buf.getvalue()

                def recheck() -> None:
                    self.check()
                    require(
                        generation == self._generation and sig == identity(item.path),
                        "縮圖來源已變更。",
                    )

                token = self.assets.put(
                    kind="thumbnail",
                    body=data,
                    media_type="image/png",
                    session_id="dataset:" + self.ds.dataset_id,
                    revision=0,
                    check=recheck,
                )
                self._thumbs[item.item_id] = (sig, token, len(data))
                while (
                    len(self._thumbs) > 256
                    or sum(v[2] for v in self._thumbs.values()) > 32 * 1024**2
                ):
                    self.assets.discard(self._thumbs.popitem(last=False)[1][1])
                return token

    def _linked_version(self, path: Path, item: DatasetItem, field: str) -> tuple[Any, ...]:
        """A changed PNG invalidates QA even if its commit marker has not changed."""
        stamp = identity(path)
        if not stamp:
            return ()
        cached = self._links.get(path)
        if cached is None or cached[0] != stamp:
            links: dict[str, tuple[Path, ...]] = {}
            try:
                with open_dataset_file(path.parent, path) as stream:
                    doc = json.loads(stream.read(16 * 1024**2 + 1))
                for record in doc["items"] if field == "comparison" else [doc]:
                    names = []
                    for key in ("prediction", "reference") if field == "comparison" else (field,):
                        name = (record.get(key) or {}).get(
                            "file" if field == "comparison" else "filename"
                        )
                        if (
                            isinstance(name, str)
                            and name.lower().endswith(".png")
                            and Path(name).name == name
                            and ":" not in name
                            and "\x00" not in name
                        ):
                            names.append(path.parent / name)
                    links[record["image_id"] if field == "comparison" else item.image_id] = tuple(
                        names
                    )
            except (
                OSError,
                ValueError,
                KeyError,
                AttributeError,
                TypeError,
                RecursionError,
                ProtocolError,
            ):
                pass
            cached = (stamp, links)
            self._links[path] = cached
        return (stamp, *(identity(p) for p in cached[1].get(item.image_id, ())))

    def version(self, item: DatasetItem) -> tuple[Any, ...]:
        key = _storage_key(item.image_id) + ".json"
        draft = draft_path(self.ds, item)
        incoming = identity(draft)
        draft_sig: tuple[Any, ...] = ()
        if incoming:
            try:
                if draft.resolve() == draft:
                    draft_sig = tuple(
                        sorted(
                            (p.name, identity(p))
                            for p in draft.iterdir()
                            if p.suffix in (".json", ".png")
                        )
                    )
                else:
                    draft_sig = (incoming,)
            except OSError:
                draft_sig = (incoming,)
        return (
            identity(item.path),
            self._linked_version(self.output / key, item, "mask"),
            self._linked_version(self.output / "review" / key, item, "draft"),
            draft_sig,
            self._linked_version(self.ds.root / "mask-pairs.json", item, "comparison"),
        )

    def update(self, item: DatasetItem, source: str, data: Row) -> None:
        with self.lock:
            self._quality[(source, item.item_id)] = (self.version(item), data)

    def current_status(self, item: DatasetItem, version: tuple[Any, ...]) -> Row:
        cached = self._statuses.get(item.item_id)
        if cached is None or cached[0] != version:
            try:
                value = (
                    work_flags(self.ds, item, self.output)
                    if any(version[1:4])
                    else {
                        "status": "unstarted",
                        "accepted": False,
                        "needs_review": False,
                        "draft": False,
                    }
                )
            except (OSError, PersistenceError, ValueError):
                value = {
                    "status": "conflict-or-corrupt",
                    "accepted": False,
                    "needs_review": False,
                    "draft": False,
                }
            self._statuses[item.item_id] = (version, value)
            return value
        return cached[1]

    def _rows(self, source: str) -> list[Row]:
        rows: list[Row] = []
        duplicates: dict[str, list[Row]] = defaultdict(list)
        with self.lock:
            saved = dict(self._quality)
            proposals = self.suggestions.copy()
        for index, item in enumerate(self.by_id.values()):
            if index % PAGE == 0:
                self.check()
            version = self.version(item)
            item_id = item.item_id
            record = saved.get((source, item_id))
            data = record[1] if record and record[0] == version else None
            row: Row = {
                "item_id": item_id,
                "image_id": item.image_id,
                "class_id": item.class_id,
                "display_name": item.path.relative_to(self.ds.root).as_posix(),
                "suggestion": item_id in proposals,
                "scanned": data is not None,
                "source_version": hashlib.sha256(
                    repr((version, source, (data or {}).get("mask_key"))).encode()
                ).hexdigest(),
                **self.current_status(item, version),
                "area": None,
                "fragments": None,
                "iou": None,
                "issues": [],
                "source": source,
                **(data or {}),
            }
            row["problems"] = list(data.get("problems", [])) if data else ["unknown"]
            if (
                row.get("error")
                or row.get("comparison_error")
                or row["status"] == "conflict-or-corrupt"
            ):
                row["problems"].append("error")
            if row.get("rgb_key"):
                duplicates[row["rgb_key"]].append(row)
            rows.append(row)
        for group in duplicates.values():
            if len(group) < 2:
                continue
            group_id = hashlib.sha256(group[0]["rgb_key"].encode()).hexdigest()[:12]
            variants: dict[str, set[str]] = defaultdict(set)
            for row in group:
                row["duplicate_group"] = group_id
                row["problems"].append("duplicate")
                if row.get("mask_key"):
                    variants[row["class_id"]].add(row["mask_key"])
            for row in group:
                if row.get("mask_key") and len(variants[row["class_id"]]) > 1:
                    row["problems"].append("inconsistent")
        return rows

    def query(self, body: Row) -> Row:
        self.check()
        offset = offset_of(body)
        query_id = body.get("query_id")
        with self.lock:
            old = self._queries.get(query_id) if isinstance(query_id, str) else None
        if query_id and not old:
            raise ProtocolError("stale_job", "清單已過期，請重新查詢。")
        source = old[0] if old else body.get("source", "accepted")
        require(source in SOURCES)
        rows = self._rows(source)
        counts = Counter(row["status"] for row in rows)
        scanned = sum(row["scanned"] for row in rows)
        eligible = sum(row["accepted"] for row in rows)
        if old:
            index = {r["item_id"]: r for r in rows}
            rows = [index[k] for k in old[1]]
        else:
            search = body.get("search", "")
            filt = body.get("status", "all")
            problems = body.get("problems", [])
            order = body.get("sort", "name")
            desc = body.get("descending", False)
            require(
                isinstance(search, str)
                and filt in (*STATUSES, "all", "")
                and isinstance(problems, list)
                and all(isinstance(p, str) and p in PROBLEMS for p in problems)
            )
            require(order in ("name", "area", "fragments", "iou", "issues") and type(desc) is bool)
            lo, hi = body.get("min_area"), body.get("max_area")
            require(
                all(n is None or (type(n) in (int, float) and 0 <= n <= 1) for n in (lo, hi))
                and (lo is None or hi is None or lo <= hi)
            )
            rows = [
                r
                for r in rows
                if search.strip().casefold() in r["display_name"].casefold()
                and (not filt or filt == "all" or r["status"] == filt)
                and (not problems or set(problems).intersection(r["problems"]))
                and (lo is None or r["area"] is not None and r["area"] >= lo)
                and (hi is None or r["area"] is not None and r["area"] <= hi)
            ]
            rows.sort(key=lambda r: (r["display_name"], r["item_id"]))
            if order == "name":
                if desc:
                    rows.reverse()
            else:

                def score(row: Row) -> tuple[int, float]:
                    value = (
                        (len(row["issues"]) if row["area"] is not None else None)
                        if order == "issues"
                        else row[order]
                    )
                    if row.get("error") or (order == "iou" and row.get("comparison_error")):
                        return 2, 0
                    if value is None:
                        return 1, 0
                    return 0, -value if desc else value

                rows.sort(key=score)
            query_id = uuid.uuid4().hex
            with self.lock:
                self._queries[query_id] = (source, [r["item_id"] for r in rows])
                while len(self._queries) > 32:
                    self._queries.popitem(last=False)
        self.check()
        page = rows[offset : offset + PAGE]
        for r in page:
            r.pop("rgb_key", None)
            r.pop("mask_key", None)
        return {
            "query_id": query_id,
            "source": source,
            "total": len(self.by_id),
            "matched": len(rows),
            "training_eligible": eligible,
            "scanned": scanned,
            "offset": offset,
            "counts": {s: counts[s] for s in STATUSES},
            "items": page,
        }

    def selection(self, body: Row) -> tuple[str, list[DatasetItem]]:
        key = body.get("query_id")
        with self.lock:
            snapshot = self._queries.get(key) if isinstance(key, str) else None
        if not snapshot:
            raise ProtocolError("stale_job", "請重新整理清單。")
        source, all_ids = snapshot
        included = body.get("item_ids", all_ids)
        excluded = body.get("exclude_ids", [])
        for group in (included, excluded):
            require(
                isinstance(group, list)
                and all(isinstance(i, str) for i in group)
                and set(group) <= set(all_ids),
                "選取項目不屬於此查詢。",
            )
        selected = set(included) - set(excluded)
        require(bool(selected), "請先選取影像。")
        return source, [self.by_id[k] for k in all_ids if k in selected]

    def selected(self, body: Row) -> list[DatasetItem]:
        return self.selection(body)[1]
