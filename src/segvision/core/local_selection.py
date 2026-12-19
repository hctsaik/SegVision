"""Source-coordinate lasso rasterization and immutable edit differences."""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import Any

import numpy as np

from .errors import UnsupportedOperation
from .mask_ops import PixelRun, components4, enclosed_components4, grow, majority3, shrink

Rect = tuple[int, int, int, int]


def bounds(mask: np.ndarray) -> Rect:
    rows = np.flatnonzero(mask.any(axis=1))
    cols = np.flatnonzero(mask.any(axis=0))
    if not len(rows):
        raise UnsupportedOperation("沒有可修改的像素。")
    return int(cols[0]), int(rows[0]), int(cols[-1]) + 1, int(rows[-1]) + 1


def _validate_simple(vertices: np.ndarray) -> None:
    # Adjacent edges may share an endpoint but must not backtrack. Test only
    # non-adjacent segment pairs whose axis-aligned bounds overlap.
    ends = np.roll(vertices, -1, axis=0)
    edges = ends - vertices
    prior = np.roll(edges, 1, axis=0)

    def cross(a: np.ndarray, b: np.ndarray) -> np.ndarray:
        return a[..., 0] * b[..., 1] - a[..., 1] * b[..., 0]

    invalid = "套索不可自交或折返，請重新圈選。"
    if np.any((cross(prior, edges) == 0) & ((prior * edges).sum(axis=1) < 0)):
        raise UnsupportedOperation(invalid)
    lo, hi = np.minimum(vertices, ends), np.maximum(vertices, ends)
    for i in range(len(vertices) - 2):
        overlap = (
            (hi[:, 0] >= lo[i, 0])
            & (lo[:, 0] <= hi[i, 0])
            & (hi[:, 1] >= lo[i, 1])
            & (lo[:, 1] <= hi[i, 1])
        )
        overlap[: i + 2] = False
        if i == 0:
            overlap[-1] = False
        if overlap.any():
            a, b = vertices[overlap], ends[overlap]
            c, d = vertices[i], ends[i]
            if np.any(
                (cross(b - a, c - a) * cross(b - a, d - a) <= 0)
                & (cross(d - c, a - c) * cross(d - c, b - c) <= 0)
            ):
                raise UnsupportedOperation(invalid)


def lasso(shape: tuple[int, int], points: Any) -> np.ndarray:
    """Scan pixel centers, including lower coordinates and excluding upper ones."""
    h, w = shape
    if not isinstance(points, (tuple, list)) or not 3 <= len(points) <= 2049:
        raise UnsupportedOperation("套索需要 3 至 2048 個頂點。")
    path: list[tuple[float, float]] = []
    for pt in points:
        if (
            not isinstance(pt, (list, tuple))
            or len(pt) != 2
            or any(type(n) not in (float, int) for n in pt)
            or not (0 <= pt[0] <= w and 0 <= pt[1] <= h)
        ):
            raise UnsupportedOperation("套索頂點須在原圖範圍內。")
        pair = (float(pt[0]), float(pt[1]))
        if not path or path[-1] != pair:
            path.append(pair)
    if path and path[-1] == path[0]:
        path.pop()
    if not 3 <= len(path) <= 2048 or len(set(path)) != len(path):
        raise UnsupportedOperation("請以不同頂點圈出完整區域。")
    _validate_simple(np.asarray(path))
    rows: dict[int, list[float]] = {}
    for (x, y), (u, v) in zip(path, [*path[1:], path[0]], strict=True):
        if y > v:
            x, y, u, v = u, v, x, y
        for row in range(ceil(y - 0.5), ceil(v - 0.5)):
            rows.setdefault(row, []).append(x + (row + 0.5 - y) * (u - x) / (v - y))
    output = np.zeros(shape, dtype=bool)
    for row, hits in rows.items():
        hits.sort()
        for left, right in zip(hits[::2], hits[1::2], strict=True):
            output[row, ceil(left - 0.5) : ceil(right - 0.5)] = True
    if not output.any():
        raise UnsupportedOperation("套索內沒有像素中心，請擴大範圍。")
    return output


@dataclass(frozen=True)
class Difference:
    add: np.ndarray
    remove: np.ndarray
    bbox: Rect
    added: int
    removed: int

    def new_bounds(self, crop: Rect) -> Rect:
        x, y, u, v = self.bbox
        return min(x, crop[0]), min(y, crop[1]), max(u, crop[2]), max(v, crop[3])


def difference(mask: np.ndarray, result: np.ndarray) -> Difference:
    if mask.dtype != bool or result.dtype != bool or mask.shape != result.shape or mask.ndim != 2:
        raise UnsupportedOperation("遮罩尺寸或格式不符。")
    add, remove = result & ~mask, mask & ~result
    box = bounds(add | remove)
    if not result.any():
        raise UnsupportedOperation("此修改會清空整個前景，請改用手修。")
    add.setflags(write=False)
    remove.setflags(write=False)
    return Difference(add, remove, box, int(add.sum()), int(remove.sum()))


def local_difference(
    mask: np.ndarray, scope: np.ndarray, action: str, model: np.ndarray | None = None
) -> Difference:
    if any(a.shape != mask.shape or a.dtype != bool for a in (scope, model) if a is not None):
        raise UnsupportedOperation("局部修補範圍無效。")
    if action == "add":
        result = mask | (scope if model is None else scope & model)
    elif action == "remove":
        result = mask & ~(scope if model is None else scope & ~model)
    elif action == "smooth" and model is None:
        result = np.where(scope, majority3(mask), mask)
    else:
        raise UnsupportedOperation("不支援的局部修補動作。")
    return difference(mask, result)


def _component_info(runs: list[PixelRun]) -> dict[str, Any]:
    return {
        "bbox": [min(r[1] for r in runs), runs[0][0], max(r[2] for r in runs), runs[-1][0] + 1],
        "pixels": sum(b - a for _, a, b in runs),
    }


def command_difference(
    mask: np.ndarray,
    scope: np.ndarray,
    action: str,
    amount: int | None = None,
    keep_index: int | None = None,
) -> tuple[Difference | None, list[dict[str, Any]]]:
    """Return either a signed plan or the largest equal-area choices."""
    if scope.dtype != bool or mask.dtype != bool or mask.shape != scope.shape:
        raise UnsupportedOperation("範圍與原圖尺寸不符。")
    if action == "keep_largest":
        if (
            not scope.all()
            or amount is not None
            or keep_index is not None
            and type(keep_index) is not int
        ):
            raise UnsupportedOperation("保留最大區塊僅支援全圖選取。")
    elif action in ("grow", "shrink", "remove_fragment", "fill_hole"):
        limit = 32 if action in ("grow", "shrink") else 99999999
        if type(amount) is not int or not 1 <= amount <= limit or keep_index is not None:
            raise UnsupportedOperation("數值或動作參數不符。")
    else:
        raise UnsupportedOperation("無法辨識的操作。")
    if action in ("grow", "shrink"):
        assert amount is not None
        op = grow if action == "grow" else shrink
        target = mask
        for _ in range(amount):
            target = op(target)
        change = difference(mask, np.where(scope, target, mask))
        return change, [{"bbox": list(change.bbox), "pixels": change.added + change.removed}]
    groups = list(enclosed_components4(mask)) if action == "fill_hole" else components4(mask)
    meta = [_component_info(runs) for runs in groups]
    largest = max((item["pixels"] for item in meta), default=0)
    selected = None
    if action == "keep_largest":
        indices = [i for i, item in enumerate(meta) if item["pixels"] == largest]
        if len(indices) > 1 and keep_index is None:
            return None, [dict(meta[i], index=j) for j, i in enumerate(indices)]
        which = 0 if keep_index is None else keep_index
        if not 0 <= which < len(indices):
            raise UnsupportedOperation("請選擇要保留的最大區塊。")
        selected = indices[which]
    edits = []
    result = mask.copy()
    for i, (runs, item) in enumerate(zip(groups, meta, strict=True)):
        if action == "keep_largest":
            if i == selected:
                continue
        elif item["pixels"] >= amount or action == "remove_fragment" and item["pixels"] == largest:
            continue
        count = sum(int(scope[y, a:b].sum()) for y, a, b in runs)
        if count == 0:
            continue
        if count != item["pixels"]:
            raise UnsupportedOperation("選取範圍只涵蓋部分區塊，請圈選完整區塊。")
        for y, a, b in runs:
            result[y, a:b] = action == "fill_hole"
        edits.append(item)
    return difference(mask, result), edits
