"""Deterministic copy-on-write mask operations."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator, Sequence

import numpy as np

from .errors import InvalidMask


def _mask(mask: np.ndarray) -> np.ndarray:
    arr = np.asarray(mask)
    if arr.ndim != 2 or arr.dtype != np.bool_:
        raise InvalidMask("mask operations require a 2-D bool array")
    return arr


def brush(
    mask: np.ndarray,
    points: Sequence[tuple[int, int]],
    radius: int = 0,
    value: bool = True,
    clip_rect: Sequence[int] | None = None,
) -> np.ndarray:
    arr = _mask(mask).copy()
    if radius < 0:
        raise ValueError("radius must be non-negative")
    clip: tuple[int, int, int, int] | None = None
    if clip_rect is not None:
        if len(clip_rect) != 4:
            raise ValueError("clip_rect must contain four coordinates")
        try:
            x0 = int(clip_rect[0])
            y0 = int(clip_rect[1])
            x1 = int(clip_rect[2])
            y1 = int(clip_rect[3])
        except (TypeError, ValueError) as exc:
            raise ValueError("clip_rect must contain integer coordinates") from exc
        clip = (x0, y0, x1, y1)
        if tuple(float(value) for value in clip_rect) != clip:
            raise ValueError("clip_rect must contain integer coordinates")
        h, w = arr.shape
        if x0 < 0 or y0 < 0 or x1 > w or y1 > h or x1 <= x0 or y1 <= y0:
            raise ValueError("clip_rect must be a positive rectangle inside the mask")
    for x, y in points:
        for yy in range(max(0, y - radius), min(arr.shape[0], y + radius + 1)):
            for xx in range(max(0, x - radius), min(arr.shape[1], x + radius + 1)):
                if (xx - x) ** 2 + (yy - y) ** 2 <= radius * radius:
                    if clip is not None and not (clip[0] <= xx < clip[2] and clip[1] <= yy < clip[3]):
                        continue
                    arr[yy, xx] = value
    return arr


def erase(
    mask: np.ndarray,
    points: Sequence[tuple[int, int]],
    radius: int = 0,
    clip_rect: Sequence[int] | None = None,
) -> np.ndarray:
    return brush(mask, points, radius, False, clip_rect)


def grow(mask: np.ndarray) -> np.ndarray:
    arr = _mask(mask)
    padded = np.pad(arr, 1, mode="constant")
    out = np.zeros_like(arr)
    for dy in range(3):
        for dx in range(3):
            out |= padded[dy : dy + arr.shape[0], dx : dx + arr.shape[1]]
    return out


def shrink(mask: np.ndarray) -> np.ndarray:
    arr = _mask(mask)
    padded = np.pad(arr, 1, mode="constant", constant_values=True)
    out = np.ones_like(arr)
    for dy in range(3):
        for dx in range(3):
            out &= padded[dy : dy + arr.shape[0], dx : dx + arr.shape[1]]
    return out


def fill_holes(mask: np.ndarray) -> np.ndarray:
    """Fill all enclosed background only for the existing explicit/global operation."""
    out = _mask(mask).copy()
    for runs in enclosed_components4(out):
        for y, left, right in runs:
            out[y, left:right] = True
    return out


def connected_component(mask: np.ndarray, point: tuple[int, int]) -> np.ndarray:
    """Return the 8-connected component containing ``point``."""
    arr = _mask(mask)
    x, y = point
    h, w = arr.shape
    if x < 0 or y < 0 or x >= w or y >= h or not arr[y, x]:
        raise InvalidMask("point is not inside the requested component")
    out = np.zeros_like(arr)
    out[y, x] = True
    q: deque[tuple[int, int]] = deque([(x, y)])
    while q:
        cx, cy = q.popleft()
        for yy in range(max(0, cy - 1), min(h, cy + 2)):
            for xx in range(max(0, cx - 1), min(w, cx + 2)):
                if not out[yy, xx] and arr[yy, xx]:
                    out[yy, xx] = True
                    q.append((xx, yy))
    return out


def binary_iou(a: np.ndarray, b: np.ndarray) -> float:
    aa, bb = _mask(a), _mask(b)
    if aa.shape != bb.shape:
        raise InvalidMask("IoU shapes differ")
    union = np.logical_or(aa, bb).sum()
    return 1.0 if union == 0 else float(np.logical_and(aa, bb).sum() / union)


# (row, inclusive start column, exclusive end column) in source coordinates.
PixelRun = tuple[int, int, int]


def components4(mask: np.ndarray) -> list[list[PixelRun]]:
    """Group horizontal runs by vertical overlap, never by diagonal contact.

    A component is kept as its exact runs rather than a full-size mask. Only
    the one selected for preview needs to be expanded to a dense array.
    """
    arr = _mask(mask)
    parents: list[int] = []
    runs: list[PixelRun] = []

    def root(i: int) -> int:
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    previous = range(0)
    for y, row in enumerate(arr):
        boundaries = np.flatnonzero(np.diff(row, prepend=False, append=False)).tolist()
        start = len(runs)
        above = previous.start
        for left, right in zip(boundaries[::2], boundaries[1::2], strict=True):
            index = len(runs)
            runs.append((y, left, right))
            parents.append(index)
            while above < previous.stop and runs[above][2] <= left:
                above += 1
            j = above
            while j < previous.stop and runs[j][1] < right:
                a, b = root(index), root(j)
                parents[max(a, b)] = min(a, b)
                j += 1
        previous = range(start, len(runs))
    groups: dict[int, list[PixelRun]] = {}
    for index, run in enumerate(runs):
        groups.setdefault(root(index), []).append(run)
    return list(groups.values())


def enclosed_components4(mask: np.ndarray) -> Iterator[list[PixelRun]]:
    """Return holes disconnected from every image edge by 4-connectivity."""
    arr = _mask(mask)
    h, w = arr.shape
    for runs in components4(~arr):
        if not any(y in (0, h - 1) or a == 0 or b == w for y, a, b in runs):
            yield runs


def majority3(mask: np.ndarray) -> np.ndarray:
    """One synchronous 3x3 majority step, with a false image exterior."""
    source = _mask(mask)
    h, w = source.shape
    padded = np.pad(source, 1)
    count = np.zeros(source.shape, dtype=np.uint8)
    for dy in range(3):
        for dx in range(3):
            count += padded[dy:dy+h,dx:dx+w]
    return count >= 5
