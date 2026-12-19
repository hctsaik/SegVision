"""Reference masks for typed operations; no natural language reaches the engine."""

import numpy as np
import pytest

from segvision.core.errors import UnsupportedOperation
from segvision.core.local_selection import command_difference


@pytest.mark.parametrize("op", ["fill_hole", "remove_fragment"])
def test_strict_area_and_open_border(op):
    holes = op == "fill_hole"
    n = 50 if holes else 30
    mask = np.full((12, 80), holes, dtype=bool)
    for i, area in enumerate([n - 1, n, n + 1, 65]):
        mask[1 + i * 3, 3 : 3 + area] = not holes
    if holes:
        mask[2:4, 0] = False
    diff, items = command_difference(mask, np.ones_like(mask), op, n)
    expected = np.zeros_like(mask)
    expected[1, 3 : 3 + n - 1] = True
    np.testing.assert_array_equal(diff.add | diff.remove, expected)
    assert len(items) == 1 and items[0]["pixels"] == n - 1
    selection = np.ones_like(mask)
    selection[1, 4] = False
    with pytest.raises(UnsupportedOperation, match="完整"):
        command_difference(mask, selection, op, n)


def test_largest_choice_does_not_guess_and_keeps_ties_for_fragment_action():
    mask = np.zeros((9, 10), bool)
    mask[1:3, 1:3] = mask[3:5, 3:5] = mask[6, 6] = True
    scope = np.ones_like(mask)
    diff, choices = command_difference(mask, scope, "keep_largest")
    assert diff is None and len(choices) == 2
    assert [c["bbox"] for c in choices] == [[1, 1, 3, 3], [3, 3, 5, 5]]
    diff, _ = command_difference(mask, scope, "keep_largest", keep_index=1)
    assert diff.removed == 5 and not diff.remove[3, 3]
    diff, _ = command_difference(mask, scope, "remove_fragment", 10)
    assert diff.removed == 1
    with pytest.raises(UnsupportedOperation):
        command_difference(mask, scope, "keep_largest", keep_index=4)


@pytest.mark.parametrize("invalid", [True, 0, -1, 33, 2.5, "1", None])
def test_invalid_amount_is_not_silently_coerced(invalid):
    mask = np.eye(9, dtype=bool)
    with pytest.raises(UnsupportedOperation):
        command_difference(mask, np.ones_like(mask), "grow", invalid)


def test_morphology_with_exact_scope_and_empty_rejection():
    mask = np.zeros((9, 9), bool)
    mask[3:6, 3:6] = True
    scope = np.ones_like(mask)
    scope[:, :3] = False
    diff, _ = command_difference(mask, scope, "grow", 2)
    expected = mask.copy()
    expected[1:8, 3:8] = True
    np.testing.assert_array_equal(diff.add, expected ^ mask)
    diff, _ = command_difference(mask, scope, "shrink", 1)
    assert diff.removed == 8 and not diff.remove[4, 4]
    with pytest.raises(UnsupportedOperation, match="清空"):
        command_difference(mask, scope, "shrink", 2)
