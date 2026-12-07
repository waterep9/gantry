"""审计哈希链。

每条记录把前一条的 hash 纳入自身摘要，形成单向链：改一条，后面全断。
校验时**对落库的 canonical 字符串重新哈希**，而不是把 JSON 反序列化再
序列化一次 —— 浮点表示和键序都可能在往返中漂移，那样会出现「数据没改
却校验不过」的假警报。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any

from .store import Store

GENESIS = "0" * 64


def _canonical(ts: float, actor: str, action: str, resource: str, detail: str) -> str:
    payload = {"ts": ts, "actor": actor, "action": action,
               "resource": resource, "detail": detail}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class AuditLog:
    def __init__(self, store: Store):
        self.store = store
        self._lock = threading.Lock()

    def append(self, actor: str, action: str, resource: str,
               detail: dict[str, Any] | None = None) -> str:
        detail_text = json.dumps(detail or {}, ensure_ascii=False,
                                 sort_keys=True, separators=(",", ":"))
        with self._lock, self.store.write() as c:
            row = c.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
            prev = row["hash"] if row else GENESIS
            ts = time.time()
            digest = _digest(_canonical(ts, actor, action, resource, detail_text) + prev)
            c.execute(
                "INSERT INTO audit(ts, actor, action, resource, detail, prev_hash, hash) "
                "VALUES (?,?,?,?,?,?,?)",
                (ts, actor, action, resource, detail_text, prev, digest),
            )
            return digest

    def verify(self, limit: int | None = None) -> dict[str, Any]:
        rows = self.store.all("SELECT * FROM audit ORDER BY id")
        if limit:
            rows = rows[-limit:]
        prev = GENESIS
        if limit and rows:
            # 只校验尾部时，以被截断前的最后一条 hash 为起点
            head = self.store.one(
                "SELECT hash FROM audit WHERE id < ? ORDER BY id DESC LIMIT 1",
                (rows[0]["id"],),
            )
            prev = head["hash"] if head else GENESIS
        for index, row in enumerate(rows):
            expected = _digest(
                _canonical(row["ts"], row["actor"], row["action"], row["resource"],
                           row["detail"]) + row["prev_hash"],
            )
            if row["prev_hash"] != prev:
                return {"valid": False, "entries": len(rows), "broken_at": row["id"],
                        "reason": "prev_hash 不连续", "detail_index": index}
            if expected != row["hash"]:
                return {"valid": False, "entries": len(rows), "broken_at": row["id"],
                        "reason": "记录内容与摘要不符", "detail_index": index}
            prev = row["hash"]
        return {"valid": True, "entries": len(rows), "head": prev}

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.store.all("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))
        out = []
        for row in rows:
            try:
                detail = json.loads(row["detail"])
            except ValueError:
                detail = row["detail"]
            out.append({"id": row["id"], "ts": row["ts"], "actor": row["actor"],
                        "action": row["action"], "resource": row["resource"],
                        "detail": detail, "hash": row["hash"][:16]})
        return out
