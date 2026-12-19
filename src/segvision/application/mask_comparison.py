"""Read-only comparison of two verified, same-image binary masks."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

import numpy as np

from segvision.acceptance.quality import boundary_pixels


def _coverage(
    query: np.ndarray, target: np.ndarray, tolerance: float, check: Callable[[], None]
) -> float:
    """Count exact disk-neighbour hits in strips, without pairwise distances."""
    height, width = query.shape
    radius = int(tolerance)
    hits = 0
    for top in range(0, height, 256):
        check()
        bottom = min(height, top + 256)
        # One prefix sum per row allows an entire disk chord to be tested
        # in one subtraction, even for fractional Euclidean tolerances.
        start = max(top - radius, 0)
        rows = target[start : bottom + radius]
        prefix = np.zeros((len(rows), width + 1), np.int32)
        np.cumsum(rows, axis=1, dtype=np.int32, out=prefix[:, 1:])
        y, x = np.nonzero(query[top:bottom])
        y += top - start
        for dy in range(-radius, radius + 1):
            if not x.size:
                break
            dx = int(math.sqrt(max(0, tolerance**2 - dy**2)))
            row = y + dy
            inside = (row >= 0) & (row < len(rows))
            row = row.clip(0, len(rows) - 1)
            hit = inside & (
                prefix[row, np.minimum(width, x + dx + 1)] > prefix[row, np.maximum(0, x - dx)]
            )
            hits += int(hit.sum())
            x, y = x[~hit], y[~hit]
    return hits / int(query.sum())


def _bbox(mask: np.ndarray) -> list[int] | None:
    xs, ys = np.flatnonzero(mask.any(axis=0)), np.flatnonzero(mask.any(axis=1))
    return [int(xs[0]), int(ys[0]), int(xs[-1]) + 1, int(ys[-1]) + 1] if xs.size else None


def compare_masks(
    prediction: np.ndarray, reference: np.ndarray, *, check: Callable[[], None] = lambda: None
) -> tuple[dict[str, Any], np.ndarray, np.ndarray]:
    if (
        prediction.ndim != 2
        or prediction.shape != reference.shape
        or prediction.dtype != np.bool_
        or reference.dtype != np.bool_
        or not prediction.size
    ):
        raise ValueError("two boolean masks of the same image are required")
    check()
    tolerance = max(2.0, 0.002 * math.hypot(*prediction.shape))
    fp, fn = prediction & ~reference, reference & ~prediction
    tp = int(np.count_nonzero(prediction & reference))
    excess, missed = int(fp.sum()), int(fn.sum())
    union = tp + excess + missed
    if not prediction.any() or not reference.any():
        boundary_f1 = 1.0 if union == 0 else 0.0
    else:
        pb, gb = boundary_pixels(prediction), boundary_pixels(reference)
        precision = _coverage(pb, gb, tolerance, check)
        recall = _coverage(gb, pb, tolerance, check)
        boundary_f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return (
        {
            "fp": excess,
            "fn": missed,
            "fp_bbox": _bbox(fp),
            "fn_bbox": _bbox(fn),
            "iou": tp / union if union else 1.0,
            "dice": 2 * tp / (tp + union) if union else 1.0,
            "boundary_f1": boundary_f1,
            "tolerance_px": tolerance,
        },
        fp,
        fn,
    )
