"""鉴权、作用域、令牌桶。

凭证模型
--------
- API Key 只在创建时返回明文，库里只存 sha256 摘要；库被读走不等于凭证泄漏。
- 作用域按「代理能做什么」而不是「能访问哪张表」切：``tools:publish`` 与
  ``runs:invoke`` 互不蕴含，工具作者与调用方是两种角色。
- 另有一条隐性边界：**审批人不能是申请人**（见 approvals 层），令牌桶则
  只解决「某个 agent 疯狂重试把控制面打满」。
"""

from __future__ import annotations

import hashlib
import math
import re
import secrets
import threading
import time
from typing import Any, Iterable

from fastapi import Request

from .errors import Forbidden, RateLimited, Unauthorized
from .ids import new_id
from .store import Store, dumps, loads

SCOPE_RE = re.compile(r"^[a-z][a-z0-9:_-]{1,63}$")

ALL_SCOPES = {
    "tools:read": "读取工具目录与契约",
    "tools:write": "创建/编辑工具草稿",
    "tools:publish": "发布工具版本（对外生效）",
    "runs:read": "查看运行与步骤",
    "runs:invoke": "发起工具调用",
    "approvals:decide": "审批高风险调用",
    "policy:write": "修改策略规则",
    "audit:read": "读取审计链",
    "metrics:read": "读取指标",
    "admin": "管理密钥与死信",
}


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def mask(key_id: str) -> str:
    return f"{key_id}…"


class KeyStore:
    def __init__(self, store: Store):
        self.store = store

    def create(self, name: str, scopes: Iterable[str], kind: str = "user") -> dict[str, Any]:
        scopes = sorted(set(scopes))
        # 平台作用域是固定集合；业务能力作用域（orders:read 等）由工具自己声明，
        # 所以这里只校验**格式**，不校验是否在预置清单里。
        invalid = [s for s in scopes if not SCOPE_RE.match(s)]
        if invalid:
            raise ValueError(f"作用域格式非法：{invalid}")
        key_id = new_id("key")
        raw = f"gk_{secrets.token_urlsafe(24)}"
        with self.store.write() as c:
            c.execute(
                "INSERT INTO api_keys(id, name, digest, scopes, kind, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (key_id, name, hash_key(raw), dumps(scopes), kind, time.time()),
            )
        return {"id": key_id, "name": name, "scopes": scopes, "kind": kind,
                "key": raw, "masked": mask(key_id)}

    def lookup(self, raw: str) -> dict[str, Any] | None:
        row = self.store.one(
            "SELECT * FROM api_keys WHERE digest=? AND revoked=0", (hash_key(raw),)
        )
        if row is None:
            return None
        self.store.conn().execute(
            "UPDATE api_keys SET last_used_at=? WHERE id=?", (time.time(), row["id"])
        )
        return {"id": row["id"], "name": row["name"], "kind": row["kind"],
                "scopes": loads(row["scopes"], [])}

    def list(self) -> list[dict[str, Any]]:
        rows = self.store.all("SELECT * FROM api_keys ORDER BY created_at")
        return [
            {"id": r["id"], "name": r["name"], "kind": r["kind"],
             "scopes": loads(r["scopes"], []), "revoked": bool(r["revoked"]),
             "created_at": r["created_at"], "last_used_at": r["last_used_at"]}
            for r in rows
        ]

    def revoke(self, key_id: str) -> bool:
        with self.store.write() as c:
            cur = c.execute("UPDATE api_keys SET revoked=1 WHERE id=? AND revoked=0", (key_id,))
            return cur.rowcount > 0


class TokenBucket:
    """按主体计数的双桶：容量 + 每秒补充。"""

    def __init__(self, capacity: float, refill_per_sec: float):
        self.capacity = max(1.0, capacity)
        self.refill = max(0.0, refill_per_sec)
        self._lock = threading.Lock()
        self._state: dict[str, tuple[float, float]] = {}

    def allow(self, key: str, cost: float = 1.0, now: float | None = None) -> tuple[bool, float]:
        if self.refill <= 0:
            return True, 0.0
        now = now if now is not None else time.time()
        with self._lock:
            tokens, last = self._state.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.refill)
            if tokens >= cost:
                self._state[key] = (tokens - cost, now)
                return True, 0.0
            need = (cost - tokens) / self.refill
            self._state[key] = (tokens, now)
            return False, need


class Guard:
    def __init__(self, keys: KeyStore, limiter: TokenBucket | None = None):
        self.keys = keys
        self.limiter = limiter
        self.metrics = None

    @staticmethod
    def extract(request: Request) -> str:
        raw = request.headers.get("authorization") or ""
        if raw.lower().startswith("bearer "):
            return raw[7:].strip()
        return (request.headers.get("x-api-key") or "").strip()

    def principal(self, request: Request) -> dict[str, Any]:
        return self.principal_from(self.extract(request))

    def principal_from(self, raw: str) -> dict[str, Any]:
        if not raw:
            raise Unauthorized("缺少 API Key（Authorization: Bearer <key>）")
        found = self.keys.lookup(raw)
        if found is None:
            raise Unauthorized("API Key 无效或已吊销")
        if self.limiter is not None:
            ok, retry_after = self.limiter.allow(found["id"])
            if not ok:
                if self.metrics is not None:
                    self.metrics.inc("gantry_rate_limited_total")
                raise RateLimited(
                    f"请求过于频繁，请在 {math.ceil(retry_after * 1000)}ms 后重试",
                    retry_after=retry_after,
                )
        return found

    @staticmethod
    def require(principal: dict[str, Any], *scopes: str) -> None:
        if not scopes:
            return
        have = set(principal.get("scopes") or [])
        if "admin" in have:
            return
        if any(s in have for s in scopes):
            return
        raise Forbidden(f"缺少作用域：{' / '.join(scopes)}（任选其一）")

    @staticmethod
    def has(principal: dict[str, Any], scope: str) -> bool:
        scopes = set(principal.get("scopes") or [])
        return "admin" in scopes or scope in scopes
