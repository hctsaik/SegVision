"""A single in-flight unit at a time, sharing the desktop foreground executor."""

from __future__ import annotations

import threading
import uuid
from collections import Counter
from collections.abc import Callable
from functools import partial
from typing import Any

from segvision.runtime.jobs import Job, JobRunner

from .errors import ProtocolError
from .explorer import PAGE, require

STATES = ("pending", "running", "succeeded", "skipped", "conflict", "failed", "cancelled")


class CapacityPause(Exception):
    """Retry this item only after the operator has freed suggestion storage."""


class BatchQueue:
    def __init__(
        self,
        runner: JobRunner,
        names: dict[str, str],
        work: Callable[[str], Callable[[], None]],
        *,
        finish: Callable[[], dict[str, Any]] | None = None,
    ):
        self.id = uuid.uuid4().hex
        self.lock = threading.RLock()
        self.condition = threading.Condition(self.lock)
        self.finished = threading.Event()
        self.state = "planned"
        self.rows: dict[str, dict[str, Any]] = {
            k: {"item_id": k, "display_name": name, "status": "pending", "reason": "", "attempt": 0}
            for k, name in names.items()
        }
        self.runner = runner
        self.work = work
        self.finish = finish
        self.receipt: dict[str, Any] | None = None
        self.history: list[dict[str, Any]] = []
        self.metadata: dict[str, Any] = {}

    def exclude(self, k: str, state: str, reason: str) -> None:
        self.rows[k].update(status=state, reason=reason)

    def view(self, offset: int = 0) -> dict[str, Any]:
        with self.lock:
            counts = Counter(i["status"] for i in self.rows.values())
            return {
                **self.metadata,
                "job_id": self.id,
                "state": self.state,
                "counts": {k: counts[k] for k in STATES},
                "total": len(self.rows),
                "offset": offset,
                "items": [row.copy() for row in list(self.rows.values())[offset : offset + PAGE]],
                "receipt": self.receipt,
            }

    def start(self) -> None:
        with self.lock:
            require(self.state == "planned", "此計畫已啟動。")
            self.state = "running"
            self.finished.clear()
            threading.Thread(target=self._run, name="segvision-batch", daemon=True).start()

    def control(self, op: str) -> None:
        with self.condition:
            if op == "pause" and self.state == "running":
                self.state = "paused"
            elif op == "resume" and self.state == "paused":
                self.state = "running"
            elif op == "cancel" and self.state in ("paused", "running", "cancelling"):
                self.state = "cancelling"
                for row in self.rows.values():
                    if row["status"] == "pending":
                        row.update(status="cancelled", reason="已取消")
            elif (
                op == "retry"
                and self.state == "completed"
                and any(r["status"] == "failed" for r in self.rows.values())
            ):
                for row in self.rows.values():
                    if row["status"] == "failed":
                        self.history.append(row.copy())
                        row.update(status="pending", reason="")
                self.state = "planned"
                self.start()
            else:
                raise ProtocolError("validation_failed", "目前狀態無法執行此操作。")
            self.condition.notify_all()

    def _compute(self, key: str, _token: Any) -> Callable[[], None]:
        if self.state == "cancelling":
            return lambda: None
        return self.work(key)

    def _run(self) -> None:
        try:
            for key, row in self.rows.items():
                while row["status"] == "pending":
                    with self.condition:
                        self.condition.wait_for(lambda: self.state != "paused")
                        if self.state == "cancelling":
                            break
                        row.update(status="running", attempt=row["attempt"] + 1, reason="")
                    job = Job(self.id, 0, "batch")
                    result = self.runner.submit(job, partial(self._compute, key)).result()
                    with self.lock:
                        if self.state == "cancelling":
                            row.update(status="cancelled", reason="已取消")
                            break
                        try:
                            if result.error is not None:
                                raise result.error
                            result.value()
                            row.update(status="succeeded")
                        except CapacityPause:
                            self.state = "paused"
                            self.condition.notify_all()
                            row.update(
                                status="pending", reason="暫存已滿，請採用或丟棄候選後繼續。"
                            )
                        except ProtocolError as exc:
                            row.update(
                                status="conflict" if exc.code == "revision_conflict" else "failed",
                                reason=exc.message,
                            )
                            if exc.code == "unauthorized":
                                self.control("cancel")
                        except Exception as exc:  # noqa: BLE001 — isolate arbitrary worker failures
                            row.update(
                                status="failed", reason=f"項目處理失敗（{type(exc).__name__}）"
                            )
                        finally:
                            # A capacity pause must not keep the uncommitted
                            # candidate bytes alive in the worker result.
                            del result
            with self.condition:
                self.condition.wait_for(lambda: self.state != "paused")
                publish = (
                    self.state != "cancelling"
                    and any(r["status"] == "succeeded" for r in self.rows.values())
                    and not any(r["status"] == "failed" for r in self.rows.values())
                )
            if self.finish and publish:
                self.receipt = self.finish()
        except Exception as exc:  # noqa: BLE001 — isolate arbitrary worker failures
            with self.lock:
                for row in self.rows.values():
                    if (
                        row["status"] in ("running", "pending")
                        or self.finish
                        and row["status"] == "succeeded"
                    ):
                        row.update(
                            status="failed",
                            reason=exc.message
                            if isinstance(exc, ProtocolError)
                            else f"批次未發布（{type(exc).__name__}）",
                        )
        finally:
            with self.lock:
                self.runner.cancel_session(self.id)
                if self.state == "cancelling" and self.finish and not self.receipt:
                    for row in self.rows.values():
                        if row["status"] in ("succeeded", "failed"):
                            row.update(status="cancelled", reason="已取消，沒有發布。")
                self.state = (
                    "cancelled" if self.state == "cancelling" and not self.receipt else "completed"
                )
                self.finished.set()
