"""Local edit plans stay server-side until the operator confirms an exact preview."""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from copy import copy
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import numpy as np

from segvision.core.errors import SegVisionError
from segvision.core.local_selection import Difference, command_difference, lasso, local_difference
from segvision.gui.controller import WorkflowState

from .errors import ProtocolError
from .local_proposals import current_job, launch, poll
from .workbench import _check_source, _checked_dataset

if TYPE_CHECKING:
    from .service import DesktopApplication, DesktopSession

_TTL = 120.0
_FIELDS = {
    "preview": {
        "candidate_id",
        "action",
        "scope",
        "amount",
        "points",
        "clip_rect",
        "keep_index",
        "suggestion_id",
    },
    "apply": {"preview_id"},
    "cancel": {"job_id", "preview_id"},
    "propose": {"candidate_id", "points"},
    "poll": {"job_id"},
}
_EDITABLE = {
    WorkflowState.PROPOSAL_READY,
    WorkflowState.REFINED_READY,
    WorkflowState.LOCAL_EDITING,
    WorkflowState.MANUAL_EMPTY,
}


@dataclass(frozen=True)
class LocalPlan:
    preview_id: str
    candidate_id: str
    expires: float
    action: str
    clip_rect: tuple[int, ...] | None
    change: Difference
    source_digest: bytes
    tokens: tuple[str, str]


def _discard_plan(app: DesktopApplication, sess: DesktopSession) -> None:
    if sess.local_plan:
        for token in sess.local_plan.tokens:
            app.assets.discard(token)
        sess.local_plan = None


def clear_local(app: DesktopApplication, sess: DesktopSession) -> None:
    _discard_plan(app, sess)
    if sess.local_job:
        sess.local_job.discard(app)
        sess.local_job = None
    if sess.local_timer:
        sess.local_timer.cancel()
        sess.local_timer = None


def _sweep(app: DesktopApplication, sess: DesktopSession) -> None:
    if sess.local_timer:
        sess.local_timer.cancel()
        sess.local_timer = None
    now = time.monotonic()
    if sess.local_plan and sess.local_plan.expires <= now:
        _discard_plan(app, sess)
    if sess.local_job and sess.local_job.expires <= now:
        sess.local_job.discard(app)
        sess.local_job = None
    remaining = [v.expires for v in (sess.local_plan, sess.local_job) if v]
    if remaining:

        def expire() -> None:
            with sess.mutation_lock:
                if sess.local_timer is timer:
                    _sweep(app, sess)

        timer = threading.Timer(max(0, min(remaining) - now), expire)
        timer.daemon = True
        sess.local_timer = timer
        timer.start()


def _require(ok: bool, message: str = "不支援的動作或參數。") -> None:
    if not ok:
        raise ProtocolError("validation_failed", message)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 256


def _validate(body: dict[str, Any]) -> str:
    op = body.get("op")
    _require(isinstance(op, str) and op in _FIELDS)
    assert isinstance(op, str)
    _require(set(body) <= _FIELDS[op] | {"op", "base_revision", "request_id"})
    _require(type(body.get("base_revision")) is int and body["base_revision"] >= 0)
    for field in (
        "request_id",
        "preview_id",
        "job_id",
        "suggestion_id",
        "candidate_id",
        "action",
        "scope",
    ):
        if field in body:
            _require(_text(body[field]))
    if op in ("apply", "propose"):
        _require("request_id" in body)
    if op in ("preview", "propose"):
        _require("candidate_id" in body)
    if op == "preview":
        _require("action" in body)
        if "clip_rect" in body:
            rect = body["clip_rect"]
            _require(
                isinstance(rect, list) and len(rect) == 4 and all(type(x) is int for x in rect)
            )
        for key in ("amount", "keep_index"):
            if key in body:
                _require(type(body[key]) is int)
    if op == "cancel":
        _require(("job_id" in body) != ("preview_id" in body))
    if op == "apply":
        _require("preview_id" in body)
    if op == "poll":
        _require("job_id" in body)
    if op == "propose":
        _require("points" in body)
    return op


def _plan(app: DesktopApplication, sess: DesktopSession, body: dict[str, Any]) -> dict[str, Any]:
    core = sess.core
    assert core is not None and core.selected_candidate
    _discard_plan(app, sess)
    before = core.full_image_mask()
    assert before is not None
    action = body["action"]
    area = body.get("scope", "crop")
    _require(area in ("crop", "full", "lasso") and ("points" in body) == (area == "lasso"))
    old = core.context.crop_rect_full
    if area == "lasso":
        scope = lasso(before.shape, body["points"])
    else:
        scope = np.ones_like(before)
        if area == "crop":
            x, y, u, v = old
            scope[:] = False
            scope[y:v, x:u] = True
    model = None
    expires = time.monotonic() + _TTL
    if "suggestion_id" in body:
        _require(action in ("add", "remove") and area == "lasso")
        job = current_job(sess)
        suggestion = job.results.get(body["suggestion_id"])
        if suggestion is None or not np.array_equal(scope, job.selection):
            raise ProtocolError("stale_job", "選取範圍或建議已變更。")
        token, model = suggestion
        app.assets.get(token)
        expires = min(expires, job.expires)
    if action in ("add", "remove", "smooth"):
        _require(area == "lasso" and "amount" not in body and "keep_index" not in body)
        change = local_difference(before, scope, action, model)
        items = [{"bbox": list(change.bbox), "pixels": change.added + change.removed}]
    else:
        _require(action != "keep_largest" or area == "full")
        command, items = command_difference(
            before, scope, action, body.get("amount"), body.get("keep_index")
        )
        if command is None:
            return {"choices": items, "base_revision": core.revision}
        change = command
    clip = tuple(body["clip_rect"]) if "clip_rect" in body else None
    new = core.validate_local_difference(change, clip_rect=clip).crop_rect_full
    sid = sess.protocol_session_id
    app.require_dataset_grant(sid, sess.dataset_grant, None)

    def validate_grant() -> None:
        app.require_dataset_grant(sid, sess.dataset_grant, None)

    def token_for(mask: np.ndarray) -> str:
        return app.assets.put_mask(
            mask,
            session_id=sid,
            revision=core.revision,
            kind="difference_preview",
            ttl_s=expires - time.monotonic(),
            check=validate_grant,
        )

    add_token = token_for(change.add)
    try:
        remove_token = token_for(change.remove)
    except Exception:
        app.assets.discard(add_token)
        raise
    plan = LocalPlan(
        uuid.uuid4().hex,
        body["candidate_id"],
        expires,
        action,
        clip,
        change,
        hashlib.sha256(before.tobytes()).digest(),
        (add_token, remove_token),
    )
    sess.local_plan = plan
    _sweep(app, sess)
    return {
        "preview_id": plan.preview_id,
        "base_revision": core.revision,
        "add_token": add_token,
        "remove_token": remove_token,
        "added": change.added,
        "removed": change.removed,
        "bbox": list(change.bbox),
        "old_crop": list(old),
        "new_crop": list(new),
        "expires_in_s": max(0.0, expires - time.monotonic()),
        "changes": items,
        "can_refine": bool(new == old and core.selected_candidate.can_refine),
    }


def _commit(app: DesktopApplication, sess: DesktopSession, body: dict[str, Any]) -> dict[str, Any]:
    plan = sess.local_plan
    assert sess.core is not None and sess.controller is not None
    before = sess.core.full_image_mask()
    if (
        not plan
        or plan.preview_id != body["preview_id"]
        or plan.expires <= time.monotonic()
        or not sess.core.selected_candidate
        or sess.core.selected_candidate.candidate_id != plan.candidate_id
        or before is None
        or hashlib.sha256(before.tobytes()).digest() != plan.source_digest
    ):
        raise ProtocolError("revision_conflict", "預覽已過期，請重新預覽。")
    for token in plan.tokens:
        app.assets.get(token)
    core = sess.core.stage_local_edit()
    controller = copy(sess.controller)
    controller.session = core
    controller.apply_local_difference(
        change=plan.change, action=plan.action, clip_rect=plan.clip_rect
    )
    staged = replace(
        sess,
        core=core,
        controller=controller,
        workflow_state=controller.state,
        acknowledged=[],
        persist=dict(sess.persist),
        pending_repair=None,
        local_plan=None,
        local_job=None,
        local_timer=None,
    )
    snap = app._snapshot_for(staged)
    sid = sess.protocol_session_id
    app.require_dataset_grant(sid, sess.dataset_grant, None)
    app._autosave(staged, snap)
    if snap.get("draft", {}).get("state") != "saved":
        sess.persist["draft"] = dict(staged.persist["draft"])
        raise ProtocolError("validation_failed", "草稿未能寫入，原遮罩與工作框不變，請重試。")
    sess.core, sess.controller, sess.workflow_state = core, controller, controller.state
    sess.revision, sess.persist, sess.acknowledged = core.revision, staged.persist, []
    app._clear_repair(sess)
    app._idempotency[(sid, body["request_id"])] = snap
    return snap


def dispatch(app: DesktopApplication, session_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """One command is admitted at a time. Slow inference runs on the existing CPU worker."""
    _require(isinstance(body, dict))
    op = _validate(body)
    sess = app.get_session(session_id)
    if not sess.mutation_lock.acquire(blocking=False):
        raise ProtocolError("validation_failed", "標註操作仍在執行，請稍候。")
    try:
        app.require_dataset_grant(session_id, sess.dataset_grant, None)
        if app.get_session(session_id) is not sess:
            raise ProtocolError("not_found", "找不到此工作階段。")
        request = body.get("request_id")
        if request and op in ("apply", "propose"):
            fingerprint = hashlib.sha256(
                json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
            ).digest()
            cached = app._replay(session_id, request)
            if cached is not None:
                _require(
                    sess.local_requests.get(request) == fingerprint, "請求編號已用於其他操作。"
                )
                if op == "propose":
                    current_job(sess, cached["job_id"])
                return cached
        app._require_revision(sess, body["base_revision"])
        if sess.job_status == "running":
            raise ProtocolError("validation_failed", "標註計算仍在執行，請稍後再試。")
        core = sess.core
        if (
            not core
            or not sess.controller
            or sess.workflow_state not in _EDITABLE
            or not core.selected_candidate
            or not core.selected_candidate.can_local_edit
        ):
            raise ProtocolError("validation_failed", "請先選取可編輯的遮罩。")
        if "candidate_id" in body and core.selected_candidate.candidate_id != body["candidate_id"]:
            raise ProtocolError("revision_conflict", "選項已變更，請重新預覽。")
        if op == "cancel":
            if "job_id" in body:
                current_job(sess, body["job_id"])
                clear_local(app, sess)
            elif sess.local_plan and sess.local_plan.preview_id == body["preview_id"]:
                _discard_plan(app, sess)
                _sweep(app, sess)
            return {"status": "cancelled"}
        if op != "poll" or (
            sess.local_job and sess.local_job.future.done() and not sess.local_job.results
        ):
            _check_source(_checked_dataset(app, sess, local_edit=True), sess)
        if op == "preview":
            return _plan(app, sess, body)
        if op == "poll":
            return poll(app, sess, body["job_id"])
        if op == "propose":
            clear_local(app, sess)
            local = launch(app, sess, body["points"], _TTL)
            sess.local_job = local
            _sweep(app, sess)
            result = {"job_id": local.job_id, "status": "running"}
            assert request
            app._idempotency[(session_id, request)] = result
        else:
            result = _commit(app, sess, body)
        assert request
        sess.local_requests[request] = fingerprint
        return result
    except SegVisionError as exc:
        raise ProtocolError("validation_failed", str(exc)) from exc
    except ProtocolError as exc:
        if exc.code == "unauthorized":
            clear_local(app, sess)
        raise
    finally:
        sess.mutation_lock.release()
