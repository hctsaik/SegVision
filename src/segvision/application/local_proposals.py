"""Explicit local inference using one isolated, short-lived annotation session."""

from __future__ import annotations

import time
import uuid
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import numpy as np

from segvision.core.geometry import reconstruct_full_mask
from segvision.core.local_selection import bounds, lasso
from segvision.runtime.jobs import CancellationToken, Job, JobResult

from .errors import ProtocolError

if TYPE_CHECKING:
    from .service import DesktopApplication, DesktopSession


@dataclass
class LocalJob:
    job_id: str
    job: Job
    future: Future[JobResult]
    candidate_id: str
    expires: float
    selection: np.ndarray
    # Separate identifiers prevent clients from supplying arbitrary mask tokens.
    results: dict[str, tuple[str, np.ndarray]] = field(default_factory=dict)

    def discard(self, app: DesktopApplication) -> None:
        self.job.token.cancel()
        for token, _ in self.results.values():
            app.assets.discard(token)
        self.results.clear()
        app.jobs.cancel_session(self.job.session_id)


def launch(app: DesktopApplication, sess: DesktopSession, points: Any, ttl: float) -> LocalJob:
    if (
        not app._real_ready.is_set()
        or not app.setup.get("approved")
        or app.setup.get("setup_state") != "ready"
    ):
        raise ProtocolError("engine_unavailable", "模型尚未就緒，請稍後重試或使用手修。")
    core = sess.core
    assert core is not None and core.selected_candidate is not None
    scope = lasso((core.image_height, core.image_width), points)
    box = bounds(scope)
    engine = app.engine
    image, image_id, class_id = sess.image, sess.item.image_id, sess.class_id
    job_id = uuid.uuid4().hex
    job = Job("local-" + job_id, core.revision, "local_propose")

    def work(token: CancellationToken) -> list[np.ndarray]:
        token.raise_if_cancelled()
        scratch = engine.start(image, image_id, class_id, box)
        try:
            proposals = scratch.propose()
            token.raise_if_cancelled()
            return [
                reconstruct_full_mask(c.mask, scratch.context) for c in proposals.candidates[:3]
            ]
        finally:
            scratch.close()

    return LocalJob(
        job_id,
        job,
        app.jobs.submit(job, work),
        core.selected_candidate.candidate_id,
        time.monotonic() + ttl,
        scope,
    )


def current_job(sess: DesktopSession, job_id: str | None = None) -> LocalJob:
    local = sess.local_job
    if (
        not local
        or local.expires <= time.monotonic()
        or (job_id is not None and job_id != local.job_id)
        or not sess.core
        or local.job.revision != sess.core.revision
        or not sess.core.selected_candidate
        or local.candidate_id != sess.core.selected_candidate.candidate_id
    ):
        raise ProtocolError("stale_job", "局部建議已失效，請重新執行。")
    return local


def poll(app: DesktopApplication, sess: DesktopSession, job_id: str) -> dict[str, Any]:
    local = current_job(sess, job_id)
    if not local.future.done():
        return {"job_id": job_id, "status": "running", "suggestions": []}
    result = local.future.result()
    if result.stale or local.job.token.cancelled:
        return {"job_id": job_id, "status": "cancelled", "suggestions": []}
    if result.error or not result.value:
        return {
            "job_id": job_id,
            "status": "failed",
            "suggestions": [],
            "message": "局部 SAM 沒有可用結果，請重新圈選或改用手修。",
        }
    if not local.results:

        def validate_grant() -> None:
            app.require_dataset_grant(sess.protocol_session_id, sess.dataset_grant, None)

        try:
            for mask in result.value:
                token = app.assets.put_mask(
                    mask,
                    session_id=sess.protocol_session_id,
                    revision=local.job.revision,
                    ttl_s=local.expires - time.monotonic(),
                    check=validate_grant,
                )
                local.results[uuid.uuid4().hex] = token, mask
        except Exception:
            local.discard(app)
            sess.local_job = None
            raise
    return {
        "job_id": job_id,
        "status": "ready",
        "suggestions": [
            {"suggestion_id": key, "token": token} for key, (token, _) in local.results.items()
        ],
    }
