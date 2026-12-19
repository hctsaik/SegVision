import math

import numpy as np
import pytest

from segvision.acceptance.quality import symmetric_boundary_f1
from segvision.application.mask_comparison import compare_masks


def test_exact_differences_and_overlap():
    p = np.zeros((10, 12), bool)
    g = p.copy()
    p[3, 3:6] = g[3, 4:7] = True
    m, fp, fn = compare_masks(p, g)
    assert m["fp"] == m["fn"] == 1
    assert m["fp_bbox"] == [3, 3, 4, 4] and m["fn_bbox"] == [6, 3, 7, 4]
    assert m["iou"] == 0.5 and m["dice"] == 2 / 3
    assert m["boundary_f1"] == 1 and m["tolerance_px"] == 2
    assert np.array_equal(fp, p & ~g) and np.array_equal(fn, g & ~p)


@pytest.mark.parametrize(
    "first,second,score", [(False, False, 1), (True, False, 0), (False, True, 0)]
)
def test_empty_similarity(first, second, score):
    m, _, _ = compare_masks(np.full((3, 8), first), np.full((3, 8), second))
    for key in ["iou", "dice", "boundary_f1"]:
        assert m[key] == score


def test_exact_euclidean_boundary_oracle_at_edges_and_fractional_radius():
    rng = np.random.default_rng(1)
    for dims in [(1, 11), (11, 1), (17, 29), (27, 1280)]:
        for _ in range(4):
            p, g = (rng.random(dims) < 0.015 for _ in range(2))
            m, _, _ = compare_masks(p, g)
            tol = max(2, 0.002 * math.hypot(*dims))
            assert m["tolerance_px"] == tol
            assert m["boundary_f1"] == pytest.approx(symmetric_boundary_f1(p, g, tol))


def test_dense_boundaries_and_validation():
    p = np.indices((512, 768)).sum(axis=0) % 2 == 0
    assert compare_masks(p, ~p)[0]["boundary_f1"] == 1
    for invalid in (p[:1], p.astype("uint8"), p[..., None]):
        with pytest.raises(ValueError):
            compare_masks(p, invalid)
