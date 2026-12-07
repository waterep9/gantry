"""后台作业队列（单机版，带租约与死信）。

为什么工具调用需要队列：异步调用、审批通过后续跑、以及「熔断/限流导致的
整体不可用」需要延迟重排，都不能占着 HTTP 线程等。队列用 SQLite 表实现，
租约 + 心跳超时回收保证 worker 崩溃后作业能重新被领取；重排用
``visible_at`` 而不是进程内 sleep，重启不丢延迟。

死信（``dead``）只收「重试预算耗尽」的作业：上游持续不可用属于需要人看的
运维事件，而不是可以悄悄丢弃的失败。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

from .config import Settings
from .ids import new_id
from .store import Store

Handler = Callable[[Any], dict[str, Any]]


class JobQueue:
    def __init__(self, store: Store, settings: Settings, metrics=None):
        self.store = store
        self.settings = settings
        self.metrics = metrics
        self.handler: Handler | None = None
        self.sweeper = None  # 周期任务（审批超时清扫），由 app 装配
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.worker_id = new_id("wrk")
        self._sweep_counter = 0

    # ---------------- 入队 ----------------

    def enqueue(self, conn, step_id: str, run_id: str, delay: float = 0.0,
                max_attempts: int | None = None) -> str:
        job_id = new_id("job")
        now = time.time()
        conn.execute(
            "INSERT INTO jobs(id, step_id, run_id, kind, status, visible_at, attempts,"
            " max_attempts, created_at, updated_at) VALUES (?,?,?,'execute','queued',?,0,?,?,?)",
            (job_id, step_id, run_id, now + max(0.0, delay),
             max_attempts if max_attempts is not None else self.settings.job_max_attempts,
             now, now),
        )
        return job_id

    # ---------------- 领取与结算 ----------------

    def claim(self) -> Any | None:
        now = time.time()
        with self.store.write() as c:
            row = c.execute(
                "SELECT * FROM jobs WHERE status='queued' AND visible_at<=?"
                " ORDER BY visible_at, created_at LIMIT 1", (now,)
            ).fetchone()
            if row is None:
                return None
            cur = c.execute(
                "UPDATE jobs SET status='leased', lease_owner=?, lease_expires_at=?,"
                " attempts=attempts+1, updated_at=? WHERE id=? AND status='queued'",
                (self.worker_id, now + self.settings.job_lease_seconds, now, row["id"]),
            )
            if cur.rowcount == 0:
                return None
            claimed = c.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
        return claimed

    def requeue(self, job_id: str, delay: float, error: str | None = None) -> None:
        now = time.time()
        with self.store.write() as c:
            c.execute(
                "UPDATE jobs SET status='queued', visible_at=?, lease_owner=NULL,"
                " lease_expires_at=NULL, last_error=?, updated_at=? WHERE id=?",
                (now + max(0.0, delay), error, now, job_id),
            )

    def finish(self, job_id: str, status: str, error: str | None = None) -> None:
        now = time.time()
        with self.store.write() as c:
            c.execute(
                "UPDATE jobs SET status=?, last_error=?, lease_owner=NULL, lease_expires_at=NULL,"
                " updated_at=? WHERE id=?", (status, error, now, job_id),
            )
        if status == "dead" and self.metrics is not None:
            self.metrics.inc("gantry_jobs_dead_total")

    def reap_expired(self) -> int:
        now = time.time()
        with self.store.write() as c:
            cur = c.execute(
                "UPDATE jobs SET status='queued', lease_owner=NULL, lease_expires_at=NULL,"
                " visible_at=?, updated_at=? WHERE status='leased' AND lease_expires_at<?",
                (now, now, now),
            )
            return cur.rowcount

    # ---------------- 查询 ----------------

    def list(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if status:
            rows = self.store.all(
                "SELECT * FROM jobs WHERE status=? ORDER BY updated_at DESC LIMIT ?",
                (status, limit))
        else:
            rows = self.store.all("SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?", (limit,))
        return [
            {"id": r["id"], "step_id": r["step_id"], "run_id": r["run_id"],
             "status": r["status"], "attempts": r["attempts"],
             "max_attempts": r["max_attempts"], "visible_at": r["visible_at"],
             "lease_owner": r["lease_owner"], "last_error": r["last_error"],
             "created_at": r["created_at"], "updated_at": r["updated_at"]}
            for r in rows
        ]

    def depth(self) -> dict[str, int]:
        rows = self.store.all("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")
        return {r["status"]: r["n"] for r in rows}

    # ---------------- 工作线程 ----------------

    def start(self) -> None:
        if self._thread is not None:
            return
        # stop() 之后再次 start() 必须能真正跑起来：事件要显式复位，
        # 否则线程进来就退出，队列静默停摆（这个坑用「崩溃恢复」用例才暴露）。
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="gantry-jobs", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            worked = False
            try:
                job = self.claim()
                if job is not None:
                    worked = True
                    self._dispatch(job)
                if self._sweep_counter % 50 == 0:
                    self.reap_expired()
                    if self.sweeper is not None:
                        try:
                            self.sweeper()
                        except Exception:
                            pass
                self._sweep_counter += 1
                if self.metrics is not None:
                    depth = self.depth()
                    self.metrics.gauge("gantry_jobs_queued", depth.get("queued", 0))
                    self.metrics.gauge("gantry_jobs_dead", depth.get("dead", 0))
            except Exception as exc:  # worker 不能因为单条作业把线程打死
                if self.metrics is not None:
                    self.metrics.inc("gantry_jobs_worker_errors_total")
                self._last_error = str(exc)
            if not worked:
                self._stop_event.wait(self.settings.worker_poll_ms / 1000.0)

    def _dispatch(self, job: Any) -> None:
        if self.handler is None:
            self.finish(job["id"], "queued")  # 未接线：放回队列
            return
        try:
            outcome = self.handler(job)
        except Exception as exc:
            if job["attempts"] >= job["max_attempts"]:
                self.finish(job["id"], "dead", f"handler error: {exc}")
            else:
                self.requeue(job["id"], 1.0, f"handler error: {exc}")
            return
        action = (outcome or {}).get("action", "done")
        if action == "requeue":
            self.requeue(job["id"], float(outcome.get("delay") or 0.1), outcome.get("error"))
        elif action == "dead":
            self.finish(job["id"], "dead", outcome.get("error"))
        else:
            self.finish(job["id"], "done", outcome.get("error"))
