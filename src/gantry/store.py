"""SQLite 持久化层。

设计取舍
--------
- 单文件 SQLite + WAL，零外部依赖即可跑通；写事务在进程内串行化
  （``BEGIN IMMEDIATE`` 之外再加互斥量），因为 SQLite 的 busy handler
  指数退避会把写 p99 拉到秒级，显式串行化实测更稳。
- 连接按线程复用：Windows 上每次建连 + PRAGMA 约 1ms，在工具调用这种
  「一次请求多张表」的路径上是主要开销。
- 不用 ORM：本项目的核心不变量（预算是原子扣减、审计是哈希链、位点是
  单调序号）都靠 SQL 条件更新的 rowcount 来保证，ORM 的隐式 flush 反而
  让这些路径难以推理。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator

SCHEMA_VERSION = 1

_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    digest TEXT NOT NULL UNIQUE,
    scopes TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'user',   -- user / agent / service
    created_at REAL NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    last_used_at REAL
);

CREATE TABLE IF NOT EXISTS tools (
    name TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'general',
    owner TEXT NOT NULL DEFAULT '',
    head_version INTEGER,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_versions (
    tool TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL,                -- draft / published / deprecated
    spec TEXT NOT NULL,
    digest TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    published_at REAL,
    published_by TEXT,
    PRIMARY KEY (tool, version)
);
CREATE INDEX IF NOT EXISTS ix_tool_versions_status ON tool_versions(status, tool);

CREATE TABLE IF NOT EXISTS policy_rules (
    id TEXT PRIMARY KEY,
    priority INTEGER NOT NULL,
    name TEXT NOT NULL,
    effect TEXT NOT NULL,                -- allow / deny / require_approval
    tool_pattern TEXT NOT NULL,
    side_effects TEXT NOT NULL DEFAULT '[]',
    principal_scopes TEXT NOT NULL DEFAULT '[]',
    unless_scope TEXT,
    approver_scope TEXT,
    note TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_policy_order ON policy_rules(enabled, priority);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    owner TEXT NOT NULL,                 -- 发起方主体名（agent / 人）
    owner_key TEXT NOT NULL,             -- 发起方 key id
    status TEXT NOT NULL,                -- open / closed / cancelled
    budget INTEGER NOT NULL,
    reserved INTEGER NOT NULL DEFAULT 0,
    settled INTEGER NOT NULL DEFAULT 0,
    metadata TEXT NOT NULL DEFAULT '{}',
    idempotency_key TEXT,
    created_at REAL NOT NULL,
    closed_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_runs_idem ON runs(idempotency_key)
    WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_runs_status ON runs(status, created_at);

CREATE TABLE IF NOT EXISTS run_steps (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    tool TEXT NOT NULL,
    tool_version INTEGER NOT NULL,
    status TEXT NOT NULL,                -- queued/running/awaiting_approval/succeeded/failed/denied/rejected/cancelled
    side_effect TEXT NOT NULL DEFAULT 'read',
    input TEXT NOT NULL,
    output TEXT,
    error_code TEXT,
    error TEXT,
    http_status INTEGER,
    attempt INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 1,
    cost INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT,
    approval_id TEXT,
    job_id TEXT,
    trace_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    UNIQUE (run_id, seq)
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_steps_idem ON run_steps(run_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_steps_run ON run_steps(run_id, seq);
CREATE INDEX IF NOT EXISTS ix_steps_status ON run_steps(status, created_at);

CREATE TABLE IF NOT EXISTS step_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    step_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    status TEXT NOT NULL,                -- ok / error
    http_status INTEGER,
    latency_ms REAL NOT NULL DEFAULT 0,
    error_code TEXT,
    error TEXT,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_attempts_step ON step_attempts(step_id, attempt);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    step_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    side_effect TEXT NOT NULL,
    status TEXT NOT NULL,                -- pending / approved / denied / expired / cancelled
    reason TEXT NOT NULL DEFAULT '',
    approver_scope TEXT NOT NULL DEFAULT 'approvals:decide',
    requested_by TEXT NOT NULL,
    requested_key TEXT NOT NULL,
    decided_by TEXT,
    decided_key TEXT,
    note TEXT NOT NULL DEFAULT '',
    expires_at REAL NOT NULL,
    created_at REAL NOT NULL,
    decided_at REAL
);
CREATE INDEX IF NOT EXISTS ix_approvals_status ON approvals(status, created_at);

CREATE TABLE IF NOT EXISTS budget_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    step_id TEXT,
    kind TEXT NOT NULL,                  -- reserve / settle / release
    amount INTEGER NOT NULL,
    reserved_after INTEGER NOT NULL,
    settled_after INTEGER NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_budget_run ON budget_entries(run_id, id);

CREATE TABLE IF NOT EXISTS run_events (
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    type TEXT NOT NULL,
    payload TEXT NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (run_id, seq)
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    step_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'execute',
    status TEXT NOT NULL,                -- queued / leased / done / dead
    visible_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 4,
    lease_owner TEXT,
    lease_expires_at REAL,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_jobs_poll ON jobs(status, visible_at);
CREATE INDEX IF NOT EXISTS ix_jobs_lease ON jobs(status, lease_expires_at);
CREATE INDEX IF NOT EXISTS ix_jobs_step ON jobs(step_id);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    resource TEXT NOT NULL,
    detail TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_ts ON audit(ts);
"""


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=False)


def loads(raw: str | None, default: Any = None) -> Any:
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


class Store:
    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        self._write_lock = threading.RLock()
        if path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._init_schema()

    # ---------------- 连接 ----------------

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=15.0, isolation_level=None,
                                check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = c
        return c

    def _init_schema(self) -> None:
        c = self.conn()
        c.execute("PRAGMA journal_mode=WAL")  # 只设一次，避免每次连接都写元数据
        with self._write_lock:
            c.executescript(_DDL)
            if c.execute("SELECT 1 FROM meta WHERE key='schema_version'").fetchone() is None:
                c.execute("INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                          (str(SCHEMA_VERSION),))

    def close(self) -> None:
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None

    # ---------------- 事务 ----------------

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            c = self.conn()
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
            except BaseException:
                try:
                    c.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            else:
                c.execute("COMMIT")

    # ---------------- 便捷查询 ----------------

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        return self.conn().execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return list(self.conn().execute(sql, params).fetchall())

    def scalar(self, sql: str, params: tuple = (), default: Any = None) -> Any:
        row = self.conn().execute(sql, params).fetchone()
        return default if row is None else row[0]

    def insert(self, table: str, values: dict[str, Any]) -> None:
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        self.conn().execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})",
                            tuple(values.values()))
