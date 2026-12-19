"""Deterministic, local mask quality checks for pre-save review."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

import numpy as np

from segvision.core.mask_ops import PixelRun, components4, enclosed_components4

from .config import QA_THRESHOLDS


def _digest(value: np.ndarray) -> str:
    digest = hashlib.sha256(str(value.shape).encode())
    digest.update(value.tobytes())
    return digest.hexdigest()


def _issue_id(*parts: object) -> str:
    return hashlib.sha256(repr(parts).encode()).hexdigest()


@dataclass(frozen=True)
class RepairRegion:
    code: str
    action: str
    issue_id: str
    reference_id: str | None
    runs: list[PixelRun]

    @property
    def bbox(self) -> list[int]:
        return [
            min(r[1] for r in self.runs),
            self.runs[0][0],
            max(r[2] for r in self.runs),
            self.runs[-1][0] + 1,
        ]

    @property
    def pixels(self) -> int:
        return sum(end - start for _, start, end in self.runs)

    @property
    def target(self) -> bool:
        return self.code in {"ENCLOSED_HOLE", "CANDIDATE_ADD"}

    def selection(self, shape: tuple[int, int]) -> np.ndarray:
        selected = np.zeros(shape, dtype=np.bool_)
        for y, start, end in self.runs:
            selected[y, start:end] = True
        return selected


def repair_regions(
    mask: np.ndarray,
    references: dict[str, np.ndarray] | None = None,
) -> tuple[int, list[RepairRegion]]:
    """Resolve repairable QA observations from the exact current mask."""
    value = np.asarray(mask, dtype=np.bool_)
    identity = _digest(value)
    regions: list[RepairRegion] = []

    def add(
        code: str,
        action: str,
        runs: list[PixelRun],
        reference_id: str | None = None,
        reference_hash: str | None = None,
    ) -> None:
        uid = _issue_id(identity, code, runs, reference_id, reference_hash)
        regions.append(RepairRegion(code, action, uid, reference_id, runs))

    foreground = components4(value)
    for runs in foreground:
        if sum(b - a for _, a, b in runs) < QA_THRESHOLDS["tiny_component_pixels"]:
            add("TINY_COMPONENT", "remove_fragment", runs)
    for runs in enclosed_components4(value):
        add("ENCLOSED_HOLE", "fill_hole", runs)
    for reference_id, ref in (references or {}).items():
        if ref.shape != value.shape or ref.dtype != np.bool_:
            raise ValueError("reference mask must be binary and match the current image")
        ref_hash = _digest(ref)
        for code, difference in (
            ("CANDIDATE_ADD", ref & ~value),
            ("CANDIDATE_REMOVE", value & ~ref),
        ):
            for runs in components4(difference):
                add(code, "use_reference", runs, reference_id, ref_hash)
    return len(foreground), regions


def _one_pixel_bridges(mask: np.ndarray) -> list[tuple[int, int]]:
    center = mask[1:-1, 1:-1]
    left, right = mask[1:-1, :-2], mask[1:-1, 2:]
    up, down = mask[:-2, 1:-1], mask[2:, 1:-1]
    bridge = center & ((left & right & ~up & ~down) | (up & down & ~left & ~right))
    return [(int(y) + 1, int(x) + 1) for y, x in np.argwhere(bridge)]


def analyze_mask(
    mask: np.ndarray,
    *,
    crop_rect: tuple[int, int, int, int] | None = None,
    polygon_mask: np.ndarray | None = None,
    references: dict[str, np.ndarray] | None = None,
) -> dict[str, Any]:
    value = np.asarray(mask, dtype=np.bool_)
    if value.ndim != 2:
        raise ValueError("QA requires a 2-D binary mask")
    h, w = value.shape
    identity = _digest(value)
    issues: list[dict[str, Any]] = []

    def issue(
        code: str,
        severity: str,
        bbox: list[int],
        measured: dict[str, Any],
        message: str,
        region: RepairRegion | None = None,
    ) -> None:
        row: dict[str, Any] = {
            "code": code,
            "severity": severity,
            "bbox": bbox,
            "measured": measured,
            "threshold_id": "segvision-qa-v1",
            "message": message,
            "issue_id": region.issue_id if region else _issue_id(identity, code, bbox),
        }
        if region:
            row["action"] = region.action
            if region.reference_id is not None:
                row["reference_id"] = region.reference_id
        issues.append(row)

    foreground = int(value.sum())
    if foreground == 0:
        issue(
            "EMPTY_MASK", "blocking", [0, 0, w, h], {"pixels": 0}, "遮罩是空的，無法儲存為 Accept。"
        )
    if foreground and foreground / (h * w) >= QA_THRESHOLDS["near_full_fraction"]:
        issue(
            "NEAR_FULL_MASK",
            "advisory",
            [0, 0, w, h],
            {"fraction": foreground / (h * w)},
            "前景幾乎覆蓋整張影像，請確認範圍。",
        )
    def boundary_contacts(code: str, rect: tuple[int, int, int, int], name: str) -> None:
        x0, y0, x1, y1 = rect
        crop = value[y0:y1, x0:x1]
        if not crop.size:
            return
        # One target per touched side, in full-image half-open coordinates.
        # Avoid duplicate targets when contact is limited to a corner.
        seen: set[tuple[int, ...]] = set()
        for side, line, horizontal, fixed in (
            ("上", crop[0], True, y0), ("下", crop[-1], True, y1 - 1),
            ("左", crop[:, 0], False, x0), ("右", crop[:, -1], False, x1 - 1),
        ):
            indices = np.flatnonzero(line)
            if not len(indices):
                continue
            start, end = int(indices[0]), int(indices[-1]) + 1
            bounds = ((x0 + start, fixed, x0 + end, fixed + 1) if horizontal
                      else (fixed, y0 + start, fixed + 1, y0 + end))
            if bounds in seen:
                continue
            seen.add(bounds)
            measured: dict[str, Any] = {"pixels": len(indices), "side": side}
            if code == "CROP_BOUNDARY_CONTACT":
                measured["crop_rect"] = list(rect)
            issue(code, "advisory", list(bounds), measured, f"前景接觸{name}{side}緣，請檢查是否漏切。")

    if foreground:
        boundary_contacts("IMAGE_BOUNDARY_CONTACT", (0, 0, w, h), "影像")
        if crop_rect is not None:
            boundary_contacts("CROP_BOUNDARY_CONTACT", crop_rect, "工作框")
    messages = {
        "TINY_COMPONENT": "發現非常小的孤立區塊。",
        "ENCLOSED_HOLE": "遮罩內含封閉孔洞，請確認是否為刻意保留。",
        "CANDIDATE_ADD": "參照選項多出這一處前景。",
        "CANDIDATE_REMOVE": "參照選項少了這一處前景。",
    }
    count, regions = repair_regions(value, references)
    for region in regions:
        issue(
            region.code,
            "advisory",
            region.bbox,
            {"pixels": region.pixels},
            messages[region.code],
            region,
        )
    if count > QA_THRESHOLDS["max_components"]:
        issue(
            "COMPONENT_COUNT", "advisory", [0, 0, w, h], {"count": count}, "區塊數量超過建議上限。"
        )
    for y, x in _one_pixel_bridges(value):
        issue(
            "ONE_PIXEL_BRIDGE",
            "advisory",
            [x, y, x + 1, y + 1],
            {"pixels": 1},
            "偵測到單像素橋接，請確認輪廓是否需要修整。",
        )
    if polygon_mask is not None:
        poly = np.asarray(polygon_mask, dtype=np.bool_)
        if poly.shape != value.shape:
            raise ValueError("polygon preview shape mismatch")
        delta = abs(int(poly.sum()) - foreground) / float(max(1, foreground))
        if delta > QA_THRESHOLDS["labelme_area_delta_fraction"]:
            issue(
                "LABELME_AREA_DELTA",
                "blocking",
                [0, 0, w, h],
                {"fraction": delta},
                "LabelMe 多邊形與遮罩面積差異超過允許值。",
            )
    issues.sort(
        key=lambda i: (i["severity"] != "blocking", i["bbox"][1], i["bbox"][0], i["issue_id"])
    )
    return {
        "schema_version": 1,
        "thresholds": dict(QA_THRESHOLDS),
        "has_mask": True,
        "issues": issues,
        "blocking": any(item["severity"] == "blocking" for item in issues),
    }
