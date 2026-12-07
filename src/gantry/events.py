"""运行事件流。

每次状态迁移都落一条事件，seq 在**同一写事务内**取 ``MAX(seq)+1``，
所以事件顺序与数据变更严格一致（不会出现「先看到 succeeded，再看到
running」的错序）。SSE 接口按 seq 增量推送，断线重连用 Last-Event-ID 续传。
"""

from __future__ import annotations

import time
from typing import Any

from .store import Store, dumps, loads


class RunEvents:
    def __init__(self, store: Store):
        self.store = store

    def append(self, conn, run_id: str, type_: str, payload: dict[str, Any] | None = None) -> int:
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq),0)+1 FROM run_events WHERE run_id=?", (run_id,)
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO run_events(run_id, seq, type, payload, ts) VALUES (?,?,?,?,?)",
            (run_id, seq, type_, dumps(payload or {}), time.time()),
        )
        return seq

    def list(self, run_id: str, after: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.store.all(
            "SELECT * FROM run_events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
            (run_id, after, limit),
        )
        return [{"seq": r["seq"], "type": r["type"], "payload": loads(r["payload"], {}),
                 "ts": r["ts"]} for r in rows]
