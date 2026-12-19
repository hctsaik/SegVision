"""Pixel-center, half-open local selection and partial repairs."""

import numpy as np
import pytest

from segvision.core.errors import UnsupportedOperation
from segvision.core.local_selection import lasso, local_difference


def test_concave_polygon_mirrored_order_and_exact_half_open_edges():
    points = [[1.5, 1.5], [6.5, 1.5], [6.5, 3.5], [3.5, 3.5], [3.5, 6.5], [1.5, 6.5]]
    expected = np.zeros((8, 9), bool)
    expected[1:3, 1:6] = expected[3:6, 1:3] = True
    for path in (points, points[::-1], [*points, points[-1], points[0]]):
        np.testing.assert_array_equal(lasso(expected.shape, path), expected)


@pytest.mark.parametrize(
    "points",
    [
        [],
        [[1, 1], [2, 2]],
        [[0, 0], [1, 1], [2, 2]],
        [[-1, 0], [0, 1], [1, 0]],
        [[0, 0], [1, 1], [17, 0]],
        [[0, 0], [True, 1], [1, 0]],
        [[float("nan"), 0], [1, 2], [4, 6]],
        [[1, 1], [9, 9], [1, 9], [9, 1]],
        [[1, 1], [9, 1], [3, 1], [5, 8]],
        [[1, 1], [5, 1], [5, 4], [3, 1], [1, 5]],
        [[1, 1], [2, 1], [1, 3]] * 690,
    ],
)
def test_invalid_lasso_rejected(points):
    with pytest.raises(UnsupportedOperation):
        lasso((12, 16), points)


def test_sleeve_four_overlapping_pixels_and_empty_changes():
    mask = np.zeros((12, 16), bool)
    mask[3:9, 5:10] = True
    scope = lasso(mask.shape, [[8, 7], [14, 7], [14, 11], [8, 11]])
    add = local_difference(mask, scope, "add")
    remove = local_difference(mask, scope, "remove")
    assert add.added == 20 and add.removed == 0
    assert remove.removed == 4 and remove.added == 0
    assert add.bbox == (8, 7, 14, 11)
    np.testing.assert_array_equal(add.add, scope & ~mask)
    np.testing.assert_array_equal(remove.remove, scope & mask)
    model = np.indices(mask.shape)[0] % 2 == 0
    np.testing.assert_array_equal(
        local_difference(mask, scope, "add", model).add, scope & model & ~mask
    )
    np.testing.assert_array_equal(
        local_difference(mask, scope, "remove", model).remove, scope & ~model & mask
    )
    with pytest.raises(UnsupportedOperation):
        local_difference(mask, mask, "add")


def test_smoothing_uses_original_neighbors_with_both_signs_and_never_touches_outside():
    mask = np.zeros((12, 16), bool)
    mask[2:7, 3:10] = True
    mask[4, 5] = False
    mask[4, 10] = mask[9, 10] = True
    scope = np.zeros_like(mask)
    scope[3:6, 4:12] = True
    diff = local_difference(mask, scope, "smooth")
    assert np.argwhere(diff.add).tolist() == [[4, 5]]
    assert np.argwhere(diff.remove).tolist() == [[4, 10]]
    assert mask[9, 10] and mask[4, 10] and not mask[4, 5]
