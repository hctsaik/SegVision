import threading

import pytest

from segvision.application.batch_queue import BatchQueue
from segvision.application.errors import ProtocolError
from segvision.runtime.jobs import Job, JobRunner


def test_foreground_first_pause_and_cancel():
    runner = JobRunner()
    entered, release = threading.Event(), threading.Event()
    order = []
    writes = []

    def work(key):
        order.append(key)
        entered.set()
        assert release.wait(3)
        return lambda: writes.append(key)

    q = BatchQueue(runner, {"A": "A", "B": "B"}, work)
    q.start()
    assert entered.wait(3)
    fg = runner.submit(Job("fg", 0, "proposal"), lambda _: order.append("F"))
    q.control("pause")
    release.set()
    fg.result(timeout=3)
    assert q.view()["state"] == "paused" and order == ["A", "F"]
    q.control("resume")
    assert q.finished.wait(3)
    assert order == ["A", "F", "B"] and writes == ["A", "B"]
    assert q.view()["counts"]["succeeded"] == 2
    entered.clear()
    release.clear()
    q = BatchQueue(runner, {"x": "x", "y": "y"}, work)
    q.start()
    assert entered.wait(3)
    q.control("cancel")
    release.set()
    assert q.finished.wait(3)
    assert q.view()["counts"]["cancelled"] == 2 and writes == ["A", "B"]
    runner.shutdown()


def test_retry_failed_only_and_capacity_pause():
    runner = JobRunner()
    attempts = []

    def work(key):
        attempts.append(key)
        if key == "a" and attempts.count(key) == 1:
            raise ProtocolError("validation_failed", "bad")
        return lambda: None

    q = BatchQueue(runner, {"a": "a", "b": "b", "c": "c"}, work)
    q.exclude("c", "skipped", "excluded")
    q.start()
    assert q.finished.wait(3)
    assert q.view()["counts"]["failed"] == 1
    q.control("retry")
    assert q.finished.wait(3)
    assert attempts == ["a", "b", "a"]
    view = q.view()
    assert sum(view["counts"].values()) == 3 and view["items"][0]["attempt"] == 2
    with pytest.raises(ProtocolError):
        q.control("retry")
    runner.shutdown()


def test_revoke_halts_new_work_and_retains_error():
    runner = JobRunner()
    visited = []

    def work(k):
        visited.append(k)
        raise ProtocolError("unauthorized", "revoked")

    q = BatchQueue(runner, {"1": "a", "2": "b"}, work)
    q.start()
    assert q.finished.wait(3)
    result = q.view()
    assert visited == ["1"]
    assert result["state"] == "cancelled" and result["counts"]["cancelled"] == 1
    assert result["items"][0]["reason"] == "revoked"
    runner.shutdown()
