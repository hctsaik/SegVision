import numpy as np
import pytest

from segvision import SegVisionEngine
from segvision.core.errors import AcceptValidationError
from segvision.gui.controller import AnnotationController, WorkflowState
from segvision.providers.fake import FakeBackend, FakeDecode
from tests.e2e.helpers import make_session


def test_gui_point_refinement_transitions_state():
    controller = AnnotationController(make_session()[0])
    controller.lock_roi()
    refined = controller.point(15, 15, 1)
    assert refined.prompt_points and controller.state == WorkflowState.REFINED_READY


def test_rejected_point_refinement_preserves_previous_mask_and_prompt_history():
    mask = np.zeros((18, 18), dtype=bool)
    mask[3:8, 3:8] = True
    rejected = mask.copy()
    rejected[5, 4] = False
    backend = FakeBackend(initial=FakeDecode((mask,)), refine=FakeDecode((rejected,)))
    session = SegVisionEngine(backend).start(
        np.zeros((20, 30, 3), np.uint8), "image", "class", (8, 4, 22, 18)
    )
    controller = AnnotationController(session)
    controller.lock_roi()
    previous = session.selected_candidate

    with pytest.raises(AcceptValidationError, match="POINT_CONSTRAINT_VIOLATION"):
        controller.point(10, 7, 1)

    assert controller.state == WorkflowState.PROPOSAL_READY
    assert session.selected_candidate is previous
    assert np.array_equal(session.selected_candidate.mask, mask)

    backend.refine_result = FakeDecode((mask,))
    controller.point(10, 7, 1)
    last_decode = [entry for entry in backend.ledger if entry.get("kind") == "refine"][-1]
    assert len(last_decode["points"]) == 1


def test_opposite_points_on_the_same_pixel_are_rejected_before_inference():
    session, backend = make_session()
    controller = AnnotationController(session)
    controller.lock_roi()
    previous = controller.point(15, 15, 1)
    decode_calls = len(backend.ledger)

    with pytest.raises(AcceptValidationError, match="POINT_CONSTRAINT_CONFLICT"):
        controller.point(15, 15, 0)

    assert len(backend.ledger) == decode_calls
    assert session.selected_candidate is previous
    assert [(p.x, p.y, p.label) for p in session.prompt_points] == [(15, 15, 1)]
    assert controller.controls["refine"]


def test_point_refinement_remains_available_after_manual_edit_and_undo():
    session, backend = make_session()
    controller = AnnotationController(session)
    controller.lock_roi()
    first = controller.point(15, 15, 1)
    manual = controller.edit("brush", points=[(20, 20)])
    model_calls = list(backend.ledger)

    assert manual.can_refine and controller.controls["refine"]
    second = controller.point(16, 15, 1)
    assert second.can_refine
    assert controller.state == WorkflowState.REFINED_READY
    assert backend.encode_calls == 1
    assert len(backend.ledger) == len(model_calls) + 1
    refined_calls = list(backend.ledger)

    # Undo returns to the exact brush-edited checkpoint, including the ability
    # to continue with SAM without another encoder call.
    assert controller.undo() is manual
    assert controller.controls["refine"] and controller.controls["local_edit"]
    assert backend.ledger == refined_calls
    assert controller.undo() is first
    assert controller.controls["refine"] and controller.controls["local_edit"]
    assert backend.ledger == refined_calls


def test_brush_and_sam_prompts_can_be_alternated_without_losing_manual_pixels():
    initial = np.zeros((34, 34), dtype=bool)
    initial[5:14, 5:14] = True
    first_refine = initial.copy()
    second_refine = initial.copy()
    second_refine[11, 11] = False
    backend = FakeBackend(
        initial=FakeDecode((initial,)),
        refine=FakeDecode((first_refine,)),
    )
    session = SegVisionEngine(backend).start(
        np.zeros((40, 50, 3), np.uint8), "image", "class", (10, 8, 38, 36)
    )
    controller = AnnotationController(session)
    controller.lock_roi()
    x0, y0, _, _ = session.context.crop_rect_full

    added = controller.edit("brush", points=[(20, 20)])
    assert added.mask[20, 20]
    refined = controller.point(x0 + 7, y0 + 7, 1)
    assert refined.mask[20, 20]  # the SAM result omitted this manually added pixel
    assert controller.controls["refine"] and controller.controls["local_edit"]

    erased = controller.edit("erase", points=[(9, 9)])
    assert not erased.mask[9, 9]
    backend.refine_result = FakeDecode((second_refine,))
    latest = controller.point(x0 + 11, y0 + 11, 0)
    assert latest.mask[20, 20]
    assert not latest.mask[9, 9]  # the SAM result included this manually erased pixel
    assert backend.encode_calls == 1
    assert backend.decode_calls == 3  # proposal plus two decoder-only refinements
    assert controller.select(1) is latest
    assert latest.mask[20, 20] and not latest.mask[9, 9]

    restored = controller.undo()
    assert restored is erased
    assert restored.mask[20, 20] and not restored.mask[9, 9]
    assert controller.controls["refine"]


def test_failed_accept_preserves_refined_candidate_and_undo_history():
    mask = np.zeros((18, 18), dtype=bool)
    mask[:5, 3:10] = True
    backend = FakeBackend(initial=FakeDecode((mask,)), refine=FakeDecode((mask,)))
    session = SegVisionEngine(backend).start(
        np.zeros((20, 30, 3), np.uint8), "image", "class", (8, 4, 22, 18)
    )
    controller = AnnotationController(session)
    controller.lock_roi()
    refined = controller.point(10, 4, 1)
    assert [warning.code for warning in refined.warnings] == ["TOUCHES_WORK_CROP_EDGE"]
    events_before = len(session.events)

    with pytest.raises(AcceptValidationError, match="requires explicit acknowledgement"):
        controller.accept()

    assert controller.state == WorkflowState.REFINED_READY
    assert session.selected_candidate is refined
    assert session.can_undo
    assert not controller.next_enabled
    assert [event["event"] for event in session.events[events_before:]] == [
        "accept_attempted",
        "accept_validation_failed",
    ]
    controller.accept(acknowledge_warnings=["TOUCHES_WORK_CROP_EDGE"])
    assert controller.state == WorkflowState.ACCEPTED
