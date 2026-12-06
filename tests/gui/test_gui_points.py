import numpy as np
import pytest

from segvision import SegVisionEngine
from segvision.core.errors import AcceptValidationError
from segvision.gui.controller import AnnotationController, InvalidTransition, WorkflowState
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


def test_undo_restores_working_point_controls_without_reencoding():
    session, backend = make_session()
    controller = AnnotationController(session)
    controller.lock_roi()
    first = controller.point(15, 15, 1)
    controller.edit("brush", points=[(2, 2)])
    model_calls = list(backend.ledger)

    with pytest.raises(InvalidTransition, match="point input is not available"):
        controller.point(16, 15, 1)
    assert backend.ledger == model_calls
    assert controller.undo() is first
    assert controller.controls["refine"] and controller.controls["local_edit"]
    assert backend.ledger == model_calls

    second = controller.point(16, 15, 1)
    assert controller.state == WorkflowState.REFINED_READY
    assert [(p.x, p.y) for p in second.prompt_points] == [(15, 15), (16, 15)]
    assert backend.encode_calls == 1
    assert len(backend.ledger) == len(model_calls) + 1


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
