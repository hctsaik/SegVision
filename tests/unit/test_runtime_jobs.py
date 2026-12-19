from segvision.runtime.jobs import CancellationToken, Job, JobRunner
from threading import Event


def test_runtime_jobs():
    t = CancellationToken()
    t.cancel()
    assert t.cancelled


def test_stale_revision_never_reaches_callback():
    runner = JobRunner(max_workers=1)
    seen = []
    try:
        old = Job("session", 1, "proposal")
        runner.advance_revision("session", 2)
        result = runner.submit(old, lambda token: "old", seen.append).result(timeout=2)
        assert result.stale and seen == []
    finally:
        runner.shutdown()


def test_cancelled_token_is_reported_without_callback():
    runner = JobRunner(max_workers=1)
    seen = []
    token = CancellationToken()
    token.cancel()
    try:
        result = runner.submit(Job("session", 1, "proposal", token), lambda _: "bad", seen.append).result(timeout=2)
        assert result.error is not None and seen == []
    finally:
        runner.shutdown()


def test_cancel_only_queued_job_and_reject_running_or_finished():
    runner = JobRunner(max_workers=1)
    started, release = Event(), Event()
    running = Job('running', 0, 'proposal')
    # Identical session, revision and kind must not conflate two submissions.
    queued = Job('running', 0, 'proposal')
    invoked = []
    def blocked(_token):
        started.set()
        assert release.wait(5)
        return 'completed'
    try:
        active_future = runner.submit(running, blocked)
        assert started.wait(5)
        queued_future = runner.submit(queued, lambda _: invoked.append(True))
        assert runner.cancel(running) is False
        assert not running.token.cancelled
        assert runner.cancel(queued) is True
        release.set()
        assert active_future.result(timeout=5).value == 'completed'
        assert queued_future.result(timeout=5).error is not None
        assert invoked == []
        assert runner.cancel(running) is False
        assert runner.cancel(queued) is False
    finally:
        release.set()
        runner.shutdown()
