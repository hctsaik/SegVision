"""All-or-none repair, including expanding a crop on multiple edges."""

import numpy as np
import pytest

from segvision.core.errors import UnsupportedOperation
from segvision.core.geometry import reconstruct_full_mask
from segvision.core.local_selection import difference, local_difference
from tests.e2e.helpers import make_session
from tests.unit.test_workbench_repair import _roundtrip


@pytest.mark.parametrize("xy", [(0, 0), (49, 0), (0, 39), (49, 39)])
def test_resize_and_both_edits_are_one_reversible_transaction(xy):
    core, backend = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    core.edit("brush", points=[(17, 17)])
    core.edit("erase", points=[(6, 6)])
    before = core.full_image_mask()
    ctx = core.context
    original = core.selected_candidate
    started = core.first_roi_locked_at
    rev = core.revision
    guard = reconstruct_full_mask(core._manual_override_mask, ctx)
    old_n = len(core.operation_history)
    ledger = list(backend.ledger)
    new = before.copy()
    x, y = xy
    new[y, x] = True
    new[10, 12] = False
    assert before[10, 12]
    change = difference(before, new)
    updated = core.apply_local_difference(change, action="smooth")
    assert core.revision == rev + 1 and core.context.crop_rect_full == change.new_bounds(
        ctx.crop_rect_full
    )
    assert core.context.user_roi_full == ctx.user_roi_full
    assert len(core.operation_history) == old_n + 1
    assert not updated.can_refine and core._encoded is None
    np.testing.assert_array_equal(core.full_image_mask(), new)
    np.testing.assert_array_equal(
        reconstruct_full_mask(core._manual_override_mask, core.context), guard | (before ^ new)
    )
    assert core.undo() is original and core.context == ctx
    np.testing.assert_array_equal(core.full_image_mask(), before)
    assert core.redo() is updated
    assert started == core.first_roi_locked_at and ledger == backend.ledger
    restored = _roundtrip(core)
    np.testing.assert_array_equal(restored.full_image_mask(), new)
    assert restored.context == core.context
    assert restored.undo().can_refine
    np.testing.assert_array_equal(restored.full_image_mask(), before)


@pytest.mark.parametrize("reason", ["clip", "manual", "lock", "prompt"])
def test_conflicts_leave_geometry_and_all_pixels_alone(reason):
    core, backend = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    if reason == "manual":
        core.edit("brush", points=[(5, 5)])
    if reason == "lock":
        core.lock_component((12, 10))
    if reason == "prompt":
        core.refine(core.selected_candidate.candidate_id, (12, 10), 1)
    before = core.full_image_mask()
    new = before.copy()
    new[10, 12] = False
    new[0, 0] = True
    change = difference(before, new)
    old = core.context, core.revision, len(core._undo), len(backend.ledger)
    with pytest.raises(UnsupportedOperation, match="像素"):
        core.apply_local_difference(
            change, action="smooth", clip_rect=[1, 1, 49, 39] if reason == "clip" else None
        )
    assert old == (core.context, core.revision, len(core._undo), len(backend.ledger))
    np.testing.assert_array_equal(core.full_image_mask(), before)


def test_in_crop_keeps_sam_and_prompt_after_edit_preserves_worker_pixels():
    core, backend = make_session(count=1)
    core.select(core.propose().candidates[0].candidate_id)
    before = core.full_image_mask()
    selection = np.zeros_like(before)
    selection[20, 20] = True
    change = local_difference(before, selection, "add")
    initial = list(backend.ledger)
    candidate = core.apply_local_difference(change, action="add")
    assert candidate.can_refine and backend.ledger == initial
    core.refine(candidate.candidate_id, (12, 10), 1)
    assert core.full_image_mask()[20, 20]
