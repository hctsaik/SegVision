"""Isolated local SAM does not transfer state or implicitly edit the original."""

from threading import Event

import numpy as np
import pytest

from segvision.application.errors import ProtocolError
from segvision.application.local_edits import dispatch
from segvision.providers.fake import FakeDecode
from tests.integration.test_phase12_service import apply_plan, preview
from tests.unit.test_workbench_repair import _app, _fragments, _pixels

POINTS = [[0, 0], [12, 0], [12, 10], [0, 10]]


def start(app, sid, sess):
    return dispatch(
        app, sid, {**preview(sess, points=POINTS), "request_id": "sam", "op": "propose"}
    )


def check(app, sid, sess, result):
    sess.local_job.future.result(5)
    return dispatch(
        app, sid, {"op": "poll", "job_id": result["job_id"], "base_revision": sess.core.revision}
    )


@pytest.mark.parametrize("n", [0, 1, 2, 3])
def test_real_candidate_count_release_and_preview_isolation(tmp_path, n):
    app, sid, sess = _app(tmp_path, _fragments())
    original = sess.core
    old_mask = original.full_image_mask()
    original_state = set(app.backend._states)
    candidates = []
    for i in range(n):
        mask = _fragments()
        mask[7, 2 + i] = True
        candidates.append(mask)
    app.backend.initial = FakeDecode(tuple(candidates))
    result = start(app, sid, sess)
    assert result["status"] == "running"
    result = check(app, sid, sess, result)
    assert len(result["suggestions"]) == n
    assert app.backend.encode_calls == 2 and set(app.backend._states) == original_state
    assert sess.core is original and not original.operation_history
    if n == 0:
        assert result["status"] == "failed"
        return
    suggested = result["suggestions"][0]
    np.testing.assert_array_equal(_pixels(app, suggested["token"]), candidates[0])
    body = preview(
        sess, action="add", scope="lasso", points=POINTS, suggestion_id=suggested["suggestion_id"]
    )
    with pytest.raises(ProtocolError):
        dispatch(app, sid, {**body, "points": [[2, 2], [6, 6], [6, 8]]})
    p = dispatch(app, sid, body)
    assert p["added"] == 1 and p["removed"] == 0
    np.testing.assert_array_equal(sess.core.full_image_mask(), old_mask)
    dispatch(app, sid, apply_plan(p))
    np.testing.assert_array_equal(sess.core.full_image_mask(), candidates[0])
    assert app.backend.encode_calls == 2 and sess.core._encoded is original._encoded


def test_cancel_while_decode_in_flight(tmp_path, monkeypatch):
    app, sid, sess = _app(tmp_path, _fragments())
    running, release = Event(), Event()
    original = app.backend.decode

    def blocked(*a, **kw):
        running.set()
        assert release.wait(5)
        return original(*a, **kw)

    monkeypatch.setattr(app.backend, "decode", blocked)
    result = start(app, sid, sess)
    future = sess.local_job.future
    assert running.wait(5)
    try:
        assert (
            dispatch(app, sid, {"op": "cancel", "job_id": result["job_id"], "base_revision": 1})[
                "status"
            ]
            == "cancelled"
        )
    finally:
        release.set()
    future.result(5)
    assert len(app.backend._states) == 1 and not sess.core.operation_history
    with pytest.raises(ProtocolError):
        dispatch(app, sid, {"op": "poll", "job_id": result["job_id"], "base_revision": 1})


def test_no_unapproved_model_fallback(tmp_path):
    app, sid, sess = _app(tmp_path, _fragments())
    app.setup["approved"] = False
    with pytest.raises(ProtocolError):
        start(app, sid, sess)
    assert app.backend.encode_calls == 1


def test_ready_suggestion_expiration_caps_later_preview_and_releases_assets(tmp_path, monkeypatch):
    import time

    app, sid, sess = _app(tmp_path, _fragments())
    before = sess.core.full_image_mask()
    alternate = before.copy()
    alternate[7, 2] = True
    app.backend.initial = FakeDecode((alternate,))
    ready = check(app, sid, sess, start(app, sid, sess))
    suggestion = ready["suggestions"][0]
    now = time.monotonic()
    deadline = sess.local_job.expires = now + 5
    body = preview(
        sess, action="add", scope="lasso", points=POINTS, suggestion_id=suggestion["suggestion_id"]
    )
    plan = dispatch(app, sid, body)
    assert sess.local_plan.expires == deadline and plan["expires_in_s"] <= 5
    with monkeypatch.context() as patch:
        patch.setattr("segvision.application.local_edits.time.monotonic", lambda: deadline + 1)
        with pytest.raises(ProtocolError):
            dispatch(app, sid, apply_plan(plan))
    app._clear_repair(sess)
    for token in (suggestion["token"], plan["add_token"], plan["remove_token"]):
        with pytest.raises(ProtocolError):
            app.assets.get(token)
    np.testing.assert_array_equal(sess.core.full_image_mask(), before)


def test_suggestion_tokens_honor_revocation_and_old_selection(tmp_path):
    app, sid, sess = _app(tmp_path, _fragments())
    started = start(app, sid, sess)
    suggestion = check(app, sid, sess, started)["suggestions"][0]
    sess.core.edit("brush", points=[(2, 7)])
    with pytest.raises(ProtocolError):
        check(app, sid, sess, started)
    app._dataset_grants.clear()
    with pytest.raises(ProtocolError):
        app.assets.get(suggestion["token"])
    app._clear_repair(sess)
