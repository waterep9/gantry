"""运行（run）与步骤（step）的编排核心。

一次 run = 一个 agent 会话的预算与责任边界；一个 step = 一次工具调用。
把「预算」「策略」「审批」「重试」「幂等」都挂在 step 上，是因为这些都是
**一次具体调用**的属性，而不是会话的：同一个会话里读天气可以随意重试，
退款就必须人工确认。

状态机（step）
--------------
queued ──> running ──> succeeded
   │           ├────> failed
   │           └────> queued（熔断/限流导致的作业级重排）
   ├────> awaiting_approval ──> queued（批准）/ denied（拒绝或超时）
   └────> rejected / cancelled（终态，不占预算）

预算不变量
----------
``reserved + settled <= budget`` 由单条条件 UPDATE 的 rowcount 保证：
扣不到就说明超预算，绝不会出现两个并发请求都通过检查再各自扣钱的情况。
预留在执行前扣、成功时转入 settled、失败时释放；重排期间**保持预留**，
否则同一笔调用在重试窗口里会被重复计入可用预算。
"""

from __future__ import annotations

import os
import time
from typing import Any

from . import jsonschema
from .audit import AuditLog
from .config import Settings
from .errors import (BudgetExceeded, Conflict, Forbidden, NotFound, RunClosed,
                     Unprocessable)
from .events import RunEvents
from .executor import HttpExecutor
from .ids import new_id
from .jobs import JobQueue
from .policy import PolicyEngine
from .registry import Registry
from .security import Guard
from .store import Store, dumps, loads

TERMINAL_STEP = {"succeeded", "failed", "denied", "rejected", "cancelled"}
ACTIVE_STEP = {"queued", "running", "awaiting_approval"}


def _step_dict(row, with_attempts: bool = False,
               attempts: list[dict] | None = None) -> dict[str, Any]:
    item = {
        "id": row["id"], "run_id": row["run_id"], "seq": row["seq"],
        "tool": row["tool"], "tool_version": row["tool_version"],
        "status": row["status"], "side_effect": row["side_effect"],
        "input": loads(row["input"], {}), "output": loads(row["output"], None),
        "error_code": row["error_code"], "error": row["error"],
        "http_status": row["http_status"],
        "attempt": row["attempt"], "max_attempts": row["max_attempts"],
        "cost": row["cost"], "idempotency_key": row["idempotency_key"],
        "approval_id": row["approval_id"], "job_id": row["job_id"],
        "trace_id": row["trace_id"], "created_at": row["created_at"],
        "started_at": row["started_at"], "finished_at": row["finished_at"],
    }
    if with_attempts:
        item["attempts"] = attempts or []
    return item


def _run_dict(row) -> dict[str, Any]:
    reserved, settled = row["reserved"], row["settled"]
    return {
        "id": row["id"], "title": row["title"], "owner": row["owner"],
        "owner_key": row["owner_key"], "status": row["status"],
        "budget": row["budget"], "reserved": reserved, "settled": settled,
        "remaining": max(0, row["budget"] - reserved - settled),
        "metadata": loads(row["metadata"], {}),
        "created_at": row["created_at"], "closed_at": row["closed_at"],
    }


def _approval_dict(row) -> dict[str, Any]:
    return {
        "id": row["id"], "step_id": row["step_id"], "run_id": row["run_id"],
        "tool": row["tool"], "side_effect": row["side_effect"],
        "status": row["status"], "reason": row["reason"],
        "approver_scope": row["approver_scope"],
        "requested_by": row["requested_by"], "decided_by": row["decided_by"],
        "note": row["note"], "expires_at": row["expires_at"],
        "created_at": row["created_at"], "decided_at": row["decided_at"],
    }


class RunService:
    def __init__(self, store: Store, settings: Settings, registry: Registry,
                 policy: PolicyEngine, executor: HttpExecutor, jobs: JobQueue,
                 audit: AuditLog, events: RunEvents, metrics=None,
                 breakers=None):
        self.store = store
        self.settings = settings
        self.registry = registry
        self.policy = policy
        self.executor = executor
        self.jobs = jobs
        self.audit = audit
        self.events = events
        self.metrics = metrics
        self.breakers = breakers
        self.jobs.handler = self.handle_job

    # ================= run =================

    def create_run(self, principal: dict, title: str, budget: int | None = None,
                   metadata: dict | None = None,
                   idempotency_key: str | None = None) -> dict[str, Any]:
        budget = int(budget if budget is not None else self.settings.default_budget)
        if budget <= 0 or budget > self.settings.max_budget:
            raise Unprocessable(f"预算必须在 1..{self.settings.max_budget} 之间")
        if idempotency_key:
            existing = self.store.one(
                "SELECT * FROM runs WHERE idempotency_key=?", (idempotency_key,))
            if existing is not None:
                return {**self.get_run(existing["id"]), "replayed": True}
        run_id = new_id("run")
        now = time.time()
        with self.store.write() as c:
            c.execute(
                "INSERT INTO runs(id, title, owner, owner_key, status, budget, reserved,"
                " settled, metadata, idempotency_key, created_at) VALUES (?,?,?,?,?,?,0,0,?,?,?)",
                (run_id, title or "未命名运行", principal["name"], principal["id"], "open",
                 budget, dumps(metadata or {}), idempotency_key, now),
            )
            self.events.append(c, run_id, "run.opened",
                               {"title": title, "budget": budget, "owner": principal["name"]})
        self.audit.append(principal["name"], "run.opened", f"run:{run_id}",
                          {"budget": budget, "title": title})
        if self.metrics is not None:
            self.metrics.inc("gantry_runs_opened_total")
        return {**self.get_run(run_id), "replayed": False}

    def get_run(self, run_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM runs WHERE id=?", (run_id,))
        if row is None:
            raise NotFound(f"运行不存在：{run_id}")
        steps = self.store.all(
            "SELECT * FROM run_steps WHERE run_id=? ORDER BY seq", (run_id,))
        counts: dict[str, int] = {}
        for s in steps:
            counts[s["status"]] = counts.get(s["status"], 0) + 1
        approvals = self.store.all(
            "SELECT * FROM approvals WHERE run_id=? ORDER BY created_at", (run_id,))
        data = _run_dict(row)
        data["steps"] = [_step_dict(s) for s in steps]
        data["step_counts"] = counts
        data["approvals"] = [_approval_dict(a) for a in approvals]
        return data

    def get_run_summary(self, run_id: str) -> dict[str, Any]:
        """轻量运行视图：不带步骤明细。

        调用接口不能返回整条时间线：一个运行跑到上千步后，每次 invoke 都把
        全量步骤序列化一遍，响应体会随历史线性膨胀（压测时 p99 从 24ms 涨到
        1.4s 就是这个问题）。需要明细就走 ``GET /api/runs/{id}``。
        """
        row = self.store.one("SELECT * FROM runs WHERE id=?", (run_id,))
        if row is None:
            raise NotFound(f"运行不存在：{run_id}")
        counts = {r["status"]: r["n"] for r in self.store.all(
            "SELECT status, COUNT(*) AS n FROM run_steps WHERE run_id=? GROUP BY status",
            (run_id,))}
        data = _run_dict(row)
        data["step_counts"] = counts
        return data

    def list_runs(self, status: str | None = None, owner: str | None = None,
                  limit: int = 50) -> list[dict[str, Any]]:
        sql = "SELECT * FROM runs"
        clauses, params = [], []
        if status:
            clauses.append("status=?")
            params.append(status)
        if owner:
            clauses.append("owner=?")
            params.append(owner)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        rows = self.store.all(sql, tuple(params))
        out = []
        for row in rows:
            data = _run_dict(row)
            data["step_counts"] = {
                r["status"]: r["n"] for r in self.store.all(
                    "SELECT status, COUNT(*) AS n FROM run_steps WHERE run_id=? GROUP BY status",
                    (row["id"],))
            }
            out.append(data)
        return out

    def close_run(self, principal: dict, run_id: str, force: bool = False,
                  reason: str = "") -> dict[str, Any]:
        run = self.store.one("SELECT * FROM runs WHERE id=?", (run_id,))
        if run is None:
            raise NotFound(f"运行不存在：{run_id}")
        if run["status"] != "open":
            raise Conflict(f"运行已处于 {run['status']} 状态")
        active = self.store.all(
            "SELECT id, tool, cost, status FROM run_steps WHERE run_id=? AND status IN"
            " ('queued','running','awaiting_approval')", (run_id,))
        if active and not force:
            raise Conflict(
                f"仍有 {len(active)} 个未完成步骤，需先 cancel 或 force=true",
                details={"active_steps": [dict(a) for a in active]},
            )
        now = time.time()
        released = 0
        with self.store.write() as c:
            for step in active:
                c.execute(
                    "UPDATE run_steps SET status='cancelled', finished_at=?,"
                    " error_code='run_closed', error=? WHERE id=?",
                    (now, reason or "运行被关闭", step["id"]),
                )
                c.execute(
                    "UPDATE approvals SET status='cancelled', decided_at=?"
                    " WHERE step_id=? AND status='pending'", (now, step["id"]))
                # awaiting_approval 尚未占用预算（审批通过才扣），只有已派发的
                # queued/running 步骤才有未结预留需要释放
                if step["status"] in {"queued", "running"} and step["cost"]:
                    c.execute("UPDATE runs SET reserved=reserved-? WHERE id=?",
                              (step["cost"], run_id))
                    released += step["cost"]
                    balances = c.execute("SELECT reserved, settled FROM runs WHERE id=?",
                                         (run_id,)).fetchone()
                    c.execute(
                        "INSERT INTO budget_entries(run_id, step_id, kind, amount,"
                        " reserved_after, settled_after, ts) VALUES (?,?,'release',?,?,?,?)",
                        (run_id, step["id"], step["cost"], balances["reserved"],
                         balances["settled"], now),
                    )
                self.events.append(c, run_id, "step.cancelled",
                                   {"step_id": step["id"], "tool": step["tool"]})
            # force 只影响「是否连在途步骤一起取消」，run 的终态仍是 closed：
            # 正常收尾与外部撤销的区别由 reason / 事件表达，不需要再分一个状态。
            status = "closed"
            c.execute("UPDATE runs SET status=?, closed_at=? WHERE id=?",
                      (status, now, run_id))
            self.events.append(c, run_id, "run.closed",
                               {"status": status, "reason": reason, "released": released})
        self.audit.append(principal["name"], "run.closed", f"run:{run_id}",
                          {"status": status, "released": released, "reason": reason})
        return self.get_run(run_id)

    # ================= 调用 =================

    def invoke(self, principal: dict, run_id: str, tool: str, input_: Any,
               version: int | None = None, idempotency_key: str | None = None,
               async_: bool = False) -> dict[str, Any]:
        Guard.require(principal, "runs:invoke")
        if not isinstance(input_, dict):
            raise Unprocessable("工具入参必须是对象")
        if len(dumps(input_)) > self.settings.max_request_bytes:
            raise Unprocessable(f"入参超过 {self.settings.max_request_bytes} 字节上限")

        run = self.store.one("SELECT * FROM runs WHERE id=?", (run_id,))
        if run is None:
            raise NotFound(f"运行不存在：{run_id}")
        if run["status"] != "open":
            raise RunClosed(f"运行已 {run['status']}，不能再发起调用")

        ref = self.registry.resolve(tool, version, for_invoke=True)

        if idempotency_key:
            existing = self.store.one(
                "SELECT * FROM run_steps WHERE run_id=? AND idempotency_key=?",
                (run_id, idempotency_key),
            )
            if existing is not None:
                data = _step_dict(existing)
                if existing["approval_id"]:
                    approval = self.store.one(
                        "SELECT * FROM approvals WHERE id=?", (existing["approval_id"],))
                    data["approval"] = _approval_dict(approval) if approval else None
                return {"step": data, "run": self.get_run_summary(run_id), "replayed": True,
                        "pending": existing["status"] == "awaiting_approval"}

        # ---- 能力作用域 ----
        have = set(principal.get("scopes") or [])
        if "admin" in have:
            have.add("ops:breakglass")
        missing = set(ref.spec["scopes"]) - have
        if missing:
            step = self._record_rejected(run, ref, input_, "tool_scope_missing",
                                         f"缺少工具能力作用域：{sorted(missing)}",
                                         principal)
            raise Forbidden(f"缺少工具能力作用域：{sorted(missing)}",
                            details={"step_id": step["id"], "run_id": run_id,
                                     "missing_scopes": sorted(missing)})

        # ---- 策略 ----
        decision = self.policy.evaluate(ref.name, ref.side_effect, principal)
        if decision["effect"] == "deny":
            step = self._record_rejected(
                run, ref, input_, "policy_denied",
                f"策略拒绝：{decision['rule_name']}", principal)
            raise Forbidden(f"策略拒绝：{decision['rule_name']}",
                            details={"step_id": step["id"], "run_id": run_id,
                                     "rule_id": decision["rule_id"]})

        # ---- 入参契约 ----
        errors = jsonschema.validate(input_, ref.spec["input_schema"])
        if errors:
            step = self._record_rejected(
                run, ref, input_, "input_schema_invalid",
                "入参不符合工具契约", principal, detail={"errors": errors})
            raise Unprocessable("入参不符合工具契约",
                                details={"step_id": step["id"], "errors": errors})

        # ---- 审批 ----
        if decision["effect"] == "require_approval":
            return self._open_approval(run, ref, input_, decision, principal)

        return self._dispatch(run, ref, input_, principal, idempotency_key, async_)

    def _dispatch(self, run, ref, input_, principal, idempotency_key,
                  async_) -> dict[str, Any]:
        try:
            return self._dispatch_locked(run, ref, input_, principal, idempotency_key, async_)
        except BudgetExceeded as exc:
            # 预算不足也要留痕：运维需要看到「agent 想调但没钱了」的趋势，
            # 否则只会看到 agent 侧莫名失败。事务已回滚，这里再单独落一条拒绝记录。
            step = self._record_rejected(run, ref, input_, "budget_exceeded",
                                         exc.message, principal)
            exc.details["step_id"] = step["id"]
            raise

    def _dispatch_locked(self, run, ref, input_, principal, idempotency_key,
                         async_) -> dict[str, Any]:
        cost = ref.cost
        now = time.time()
        with self.store.write() as c:
            # 幂等键在写事务内再查一次：两个并发调用可能都通过了入口的预检，
            # 唯一索引会拦下第二个，但那时已经扣过预算了，体验和账目都脏。
            if idempotency_key:
                existing = c.execute(
                    "SELECT * FROM run_steps WHERE run_id=? AND idempotency_key=?",
                    (run["id"], idempotency_key),
                ).fetchone()
                if existing is not None:
                    return {"step": self.get_step(existing["id"]),
                            "run": self.get_run_summary(run["id"]), "replayed": True,
                            "pending": existing["status"] == "awaiting_approval"}
            cur = c.execute(
                "UPDATE runs SET reserved=reserved+? WHERE id=? AND status='open'"
                " AND reserved+settled+?<=budget", (cost, run["id"], cost),
            )
            if cur.rowcount == 0:
                state = c.execute("SELECT status, budget, reserved, settled FROM runs WHERE id=?",
                                  (run["id"],)).fetchone()
                if state["status"] != "open":
                    raise RunClosed(f"运行已 {state['status']}，不能再发起调用")
                raise BudgetExceeded(
                    f"预算不足：需要 {cost}，可用 {state['budget'] - state['reserved'] - state['settled']}",
                    details={"budget": state["budget"], "reserved": state["reserved"],
                             "settled": state["settled"], "cost": cost},
                )
            seq = c.execute(
                "SELECT COALESCE(MAX(seq),0)+1 FROM run_steps WHERE run_id=?", (run["id"],)
            ).fetchone()[0]
            step_id = new_id("stp")
            job_id = None
            if async_:
                job_id = self.jobs.enqueue(c, step_id, run["id"],
                                          max_attempts=self.settings.job_max_attempts)
            c.execute(
                "INSERT INTO run_steps(id, run_id, seq, tool, tool_version, status, side_effect,"
                " input, attempt, max_attempts, cost, idempotency_key, job_id, trace_id,"
                " created_at) VALUES (?,?,?,?,?,'queued',?,?,0,?,?,?,?,?,?)",
                (step_id, run["id"], seq, ref.name, ref.version, ref.side_effect,
                 dumps(input_), ref.spec["max_attempts"], cost, idempotency_key,
                 job_id, new_id("trc"), now),
            )
            balances = c.execute("SELECT reserved, settled FROM runs WHERE id=?",
                                 (run["id"],)).fetchone()
            c.execute(
                "INSERT INTO budget_entries(run_id, step_id, kind, amount, reserved_after,"
                " settled_after, ts) VALUES (?,?,'reserve',?,?,?,?)",
                (run["id"], step_id, cost, balances["reserved"], balances["settled"], now),
            )
            self.events.append(c, run["id"], "step.queued",
                               {"step_id": step_id, "tool": ref.name,
                                "version": ref.version, "cost": cost, "async": async_})
        self.audit.append(principal["name"], "step.queued", f"step:{step_id}",
                          {"tool": ref.name, "version": ref.version, "cost": cost})

        if async_:
            if self.metrics is not None:
                self.metrics.inc("gantry_steps_enqueued_total", {"tool": ref.name})
            return {"step": self.get_step(step_id), "run": self.get_run_summary(run["id"]),
                    "pending": True, "replayed": False}

        outcome = self._execute_step(step_id, job_attempts_left=0)
        step = self.get_step(step_id, with_attempts=True)
        if outcome["status"] == "failed":
            # 同步路径的失败是「调用结果」而不是「请求错误」，仍返回 200 +
            # 失败步骤，让 agent 自己决定重试还是换方案；只有契约/预算/权限
            # 这类请求级问题才用 4xx。
            pass
        return {"step": step, "run": self.get_run_summary(run["id"]), "pending": False,
                "replayed": False, "outcome": outcome}

    def get_step(self, step_id: str, with_attempts: bool = False) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM run_steps WHERE id=?", (step_id,))
        if row is None:
            raise NotFound(f"步骤不存在：{step_id}")
        attempts = None
        if with_attempts:
            attempts = [
                {"attempt": a["attempt"], "status": a["status"], "http_status": a["http_status"],
                 "latency_ms": a["latency_ms"], "error_code": a["error_code"],
                 "error": a["error"], "ts": a["ts"]}
                for a in self.store.all(
                    "SELECT * FROM step_attempts WHERE step_id=? ORDER BY id", (step_id,))
            ]
        return _step_dict(row, with_attempts, attempts)

    def _record_rejected(self, run, ref, input_, code: str, message: str,
                         principal: dict, detail: dict | None = None) -> dict[str, Any]:
        now = time.time()
        with self.store.write() as c:
            seq = c.execute(
                "SELECT COALESCE(MAX(seq),0)+1 FROM run_steps WHERE run_id=?", (run["id"],)
            ).fetchone()[0]
            step_id = new_id("stp")
            c.execute(
                "INSERT INTO run_steps(id, run_id, seq, tool, tool_version, status, side_effect,"
                " input, error_code, error, attempt, max_attempts, cost, trace_id, created_at,"
                " finished_at) VALUES (?,?,?,?,?,'rejected',?,?,?,?,0,?,0,?,?,?)",
                (step_id, run["id"], seq, ref.name, ref.version, ref.side_effect, dumps(input_),
                 code, message, ref.spec["max_attempts"], new_id("trc"), now, now),
            )
            self.events.append(c, run["id"], "step.rejected",
                               {"step_id": step_id, "tool": ref.name, "code": code,
                                "message": message})
        self.audit.append(principal["name"], "step.rejected", f"step:{step_id}",
                          {"tool": ref.name, "code": code, "detail": detail or {}})
        if self.metrics is not None:
            self.metrics.inc("gantry_steps_rejected_total", {"code": code})
        return self.get_step(step_id)

    # ================= 审批 =================

    def _open_approval(self, run, ref, input_, decision, principal) -> dict[str, Any]:
        now = time.time()
        step_id = new_id("stp")
        approval_id = new_id("apr")
        with self.store.write() as c:
            seq = c.execute(
                "SELECT COALESCE(MAX(seq),0)+1 FROM run_steps WHERE run_id=?", (run["id"],)
            ).fetchone()[0]
            c.execute(
                "INSERT INTO run_steps(id, run_id, seq, tool, tool_version, status, side_effect,"
                " input, attempt, max_attempts, cost, approval_id, trace_id, created_at)"
                " VALUES (?,?,?,?,?,'awaiting_approval',?,?,0,?,?,?,?,?)",
                (step_id, run["id"], seq, ref.name, ref.version, ref.side_effect, dumps(input_),
                 ref.spec["max_attempts"], ref.cost, approval_id, new_id("trc"), now),
            )
            c.execute(
                "INSERT INTO approvals(id, step_id, run_id, tool, side_effect, status, reason,"
                " approver_scope, requested_by, requested_key, expires_at, created_at)"
                " VALUES (?,?,?,?,?,'pending',?,?,?,?,?,?)",
                (approval_id, step_id, run["id"], ref.name, ref.side_effect,
                 f"策略要求审批：{decision['rule_name']}",
                 decision["approver_scope"] or "approvals:decide",
                 principal["name"], principal["id"],
                 now + self.settings.approval_ttl_seconds, now),
            )
            self.events.append(c, run["id"], "step.awaiting_approval",
                               {"step_id": step_id, "approval_id": approval_id,
                                "tool": ref.name, "reason": decision["rule_name"]})
        self.audit.append(principal["name"], "approval.requested", f"approval:{approval_id}",
                          {"tool": ref.name, "step_id": step_id,
                           "rule": decision["rule_name"]})
        if self.metrics is not None:
            self.metrics.inc("gantry_approvals_requested_total", {"tool": ref.name})
        approval = self.store.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
        return {"step": self.get_step(step_id), "approval": _approval_dict(approval),
                "run": self.get_run_summary(run["id"]), "pending": True, "replayed": False}

    def list_approvals(self, status: str | None = "pending", limit: int = 100) -> list[dict]:
        if status:
            rows = self.store.all(
                "SELECT * FROM approvals WHERE status=? ORDER BY created_at DESC LIMIT ?",
                (status, limit))
        else:
            rows = self.store.all(
                "SELECT * FROM approvals ORDER BY created_at DESC LIMIT ?", (limit,))
        return [_approval_dict(r) for r in rows]

    def decide_approval(self, principal: dict, approval_id: str, decision: str,
                        note: str = "") -> dict[str, Any]:
        Guard.require(principal, "approvals:decide")
        if decision not in {"approve", "deny"}:
            raise Unprocessable("decision 必须是 approve 或 deny")
        row = self.store.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
        if row is None:
            raise NotFound(f"审批不存在：{approval_id}")
        if row["status"] != "pending":
            raise Conflict(f"审批已处于 {row['status']} 状态")
        if time.time() > row["expires_at"]:
            raise Conflict("审批已过期，需重新发起调用")
        required = row["approver_scope"] or "approvals:decide"
        if not Guard.has(principal, required):
            raise Forbidden(f"缺少审批作用域：{required}")
        if principal["id"] == row["requested_key"] and not Guard.has(principal, "admin"):
            raise Forbidden("申请人不能审批自己的调用（职责分离）")

        now = time.time()
        insufficient = None
        with self.store.write() as c:
            if decision == "approve":
                # 先抢占审批状态：并发的多个 approve 只有一个能把 pending 改掉，
                # 后面的必须失败，否则会重复占用预算、重复入队。
                claimed = c.execute(
                    "UPDATE approvals SET status='approved', decided_by=?, decided_key=?,"
                    " note=?, decided_at=? WHERE id=? AND status='pending'",
                    (principal["name"], principal["id"], note, now, approval_id))
                if claimed.rowcount == 0:
                    raise Conflict("审批已被处理")
                step_row = c.execute("SELECT cost, run_id FROM run_steps WHERE id=?",
                                     (row["step_id"],)).fetchone()
                cost = step_row["cost"]
                # 审批通过才真正占预算（审批期间不冻结 agent 的余额），
                # 但必须原子扣不到就不放行 —— 否则批完才发现没钱。
                cur = c.execute(
                    "UPDATE runs SET reserved=reserved+? WHERE id=? AND status='open'"
                    " AND reserved+settled+?<=budget", (cost, row["run_id"], cost))
                if cur.rowcount == 0:
                    state = c.execute(
                        "SELECT status, budget, reserved, settled FROM runs WHERE id=?",
                        (row["run_id"],)).fetchone()
                    insufficient = {
                        "status": state["status"], "budget": state["budget"],
                        "reserved": state["reserved"], "settled": state["settled"],
                        "cost": cost,
                    }
                    c.execute(
                        "UPDATE approvals SET status='denied', decided_by=?, decided_key=?,"
                        " note=?, decided_at=? WHERE id=?",
                        (principal["name"], principal["id"], "审批通过但预算不足",
                         now, approval_id))
                    c.execute(
                        "UPDATE run_steps SET status='failed', error_code='budget_exceeded',"
                        " error=?, finished_at=? WHERE id=?",
                        ("审批通过但运行预算不足", now, row["step_id"]))
                    self.events.append(c, row["run_id"], "approval.budget_rejected",
                                       {"approval_id": approval_id, "step_id": row["step_id"],
                                        "cost": cost})
                else:
                    c.execute(
                        "UPDATE run_steps SET status='queued' WHERE id=?"
                        " AND status='awaiting_approval'", (row["step_id"],))
                    balances = c.execute("SELECT reserved, settled FROM runs WHERE id=?",
                                         (row["run_id"],)).fetchone()
                    c.execute(
                        "INSERT INTO budget_entries(run_id, step_id, kind, amount,"
                        " reserved_after, settled_after, ts) VALUES (?,?,'reserve',?,?,?,?)",
                        (row["run_id"], row["step_id"], cost, balances["reserved"],
                         balances["settled"], now))
                    job_id = self.jobs.enqueue(c, row["step_id"], row["run_id"],
                                               max_attempts=self.settings.job_max_attempts)
                    c.execute("UPDATE run_steps SET job_id=? WHERE id=?",
                              (job_id, row["step_id"]))
                    self.events.append(c, row["run_id"], "approval.approved",
                                       {"approval_id": approval_id, "step_id": row["step_id"],
                                        "by": principal["name"], "note": note,
                                        "cost": cost})
                event_type = "approval.approved" if insufficient is None else "approval.denied"
            else:
                claimed = c.execute(
                    "UPDATE approvals SET status='denied', decided_by=?, decided_key=?,"
                    " note=?, decided_at=? WHERE id=? AND status='pending'",
                    (principal["name"], principal["id"], note, now, approval_id))
                if claimed.rowcount == 0:
                    raise Conflict("审批已被处理")
                c.execute(
                    "UPDATE run_steps SET status='denied', error_code='approval_denied',"
                    " error=?, finished_at=? WHERE id=?", (note or "审批被拒绝", now,
                                                         row["step_id"]))
                self.events.append(c, row["run_id"], "approval.denied",
                                   {"approval_id": approval_id, "step_id": row["step_id"],
                                    "by": principal["name"], "note": note})
                event_type = "approval.denied"
        self.audit.append(principal["name"], event_type, f"approval:{approval_id}",
                          {"decision": decision, "note": note, "tool": row["tool"]})
        if insufficient is not None:
            raise BudgetExceeded(
                f"运行 {row['run_id']} 预算不足（需要 {insufficient['cost']}）",
                details=insufficient)
        if self.metrics is not None:
            self.metrics.inc("gantry_approvals_decided_total", {"decision": decision})
        updated = self.store.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
        return {"approval": _approval_dict(updated),
                "step": self.get_step(row["step_id"]),
                "run": self.get_run_summary(row["run_id"])}

    def expire_approvals(self) -> int:
        now = time.time()
        expired = self.store.all(
            "SELECT * FROM approvals WHERE status='pending' AND expires_at<=?", (now,))
        count = 0
        for row in expired:
            with self.store.write() as c:
                cur = c.execute(
                    "UPDATE approvals SET status='expired', decided_at=?, note='超时未审批'"
                    " WHERE id=? AND status='pending'", (now, row["id"]))
                if cur.rowcount == 0:
                    continue
                c.execute(
                    "UPDATE run_steps SET status='denied', error_code='approval_expired',"
                    " error='审批超时未处理', finished_at=? WHERE id=?",
                    (now, row["step_id"]))
                self.events.append(c, row["run_id"], "approval.expired",
                                   {"approval_id": row["id"], "step_id": row["step_id"]})
            count += 1
            if self.metrics is not None:
                self.metrics.inc("gantry_approvals_expired_total")
        return count

    # ================= 执行 =================

    def _execute_step(self, step_id: str, job_attempts_left: int = 0) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM run_steps WHERE id=?", (step_id,))
        if row is None:
            return {"status": "missing", "error": "步骤不存在"}
        if row["status"] != "queued":
            return {"status": row["status"], "error": row["error"],
                    "skipped": True}
        ref = self.registry.resolve(row["tool"], row["tool_version"])
        run = self.store.one("SELECT * FROM runs WHERE id=?", (row["run_id"],))
        if run is None:
            return {"status": "failed", "error": "运行不存在"}
        if run["status"] != "open":
            self._finalize_failure(step_id, "run_closed", "运行已关闭", release=True)
            return {"status": "failed", "error_code": "run_closed", "retryable": False}

        attempt = row["attempt"] + 1
        now = time.time()
        with self.store.write() as c:
            cur = c.execute(
                "UPDATE run_steps SET status='running', started_at=COALESCE(started_at,?),"
                " attempt=? WHERE id=? AND status='queued'", (now, attempt, step_id))
            if cur.rowcount == 0:
                latest = c.execute("SELECT status FROM run_steps WHERE id=?",
                                   (step_id,)).fetchone()
                return {"status": latest["status"], "skipped": True}
            self.events.append(c, row["run_id"], "step.running",
                               {"step_id": step_id, "attempt": attempt, "tool": row["tool"]})

        step = self.get_step(step_id)
        secrets = {}
        missing_secret = None
        for name in ref.spec.get("secret_refs") or []:
            value = os.environ.get(name)
            if value is None:
                missing_secret = name
                break
            secrets[name] = value
        if missing_secret:
            self._finalize_failure(step_id, "secret_missing",
                                   f"环境变量 {missing_secret} 未配置", release=True)
            return {"status": "failed", "error_code": "secret_missing", "retryable": False}

        allowed = max(1, ref.spec["max_attempts"] - (attempt - 1))
        result = self.executor.execute(ref, _run_dict(run), step, secrets,
                                       max_attempts=allowed)

        with self.store.write() as c:
            for item in result.attempts:
                c.execute(
                    "INSERT INTO step_attempts(step_id, attempt, status, http_status, latency_ms,"
                    " error_code, error, ts) VALUES (?,?,?,?,?,?,?,?)",
                    (step_id, item.attempt, item.status, item.http_status, item.latency_ms,
                     item.error_code, item.error, time.time()))
        if self.metrics is not None:
            self.metrics.observe("gantry_step_latency_ms", result.latency_ms,
                                 {"tool": ref.name})
            if result.attempt_count > 1:
                self.metrics.inc("gantry_step_retries_total", {"tool": ref.name},
                                 result.attempt_count - 1)

        if result.ok:
            schema = ref.spec.get("output_schema")
            errors = jsonschema.validate(result.output, schema) if schema else []
            if errors:
                self._finalize_failure(step_id, "output_schema_violation",
                                       "上游返回不符合输出契约", release=False,
                                       detail={"errors": errors},
                                       output=result.output)
                return {"status": "failed", "error_code": "output_schema_violation",
                        "retryable": False, "errors": errors}
            self._finalize_success(step_id, result)
            return {"status": "succeeded", "http_status": result.http_status,
                    "latency_ms": result.latency_ms}

        # ---- 失败：判断是作业级重排还是终止 ----
        retry_after = 0.0
        if result.circuit_open:
            retry_after = max(0.5, result.retry_after or 1.0)
        elif result.error_code == "rate_limited":
            retry_after = max(1.0, result.retry_after or 1.5)
        elif result.error_code == "tool_rate_limited":
            retry_after = max(0.2, result.retry_after or 0.5)
        can_reschedule = (
            result.retryable
            and job_attempts_left > 0
            and retry_after > 0
            and attempt < ref.spec["max_attempts"]
        )
        if can_reschedule:
            with self.store.write() as c:
                c.execute(
                    "UPDATE run_steps SET status='queued', error_code=?, error=? WHERE id=?",
                    (result.error_code, result.error, step_id))
                self.events.append(c, row["run_id"], "step.requeued",
                                   {"step_id": step_id, "code": result.error_code,
                                    "delay_seconds": round(retry_after, 3),
                                    "attempt": attempt})
            if self.metrics is not None:
                self.metrics.inc("gantry_step_rescheduled_total", {"tool": ref.name})
            return {"status": "queued", "error_code": result.error_code,
                    "error": result.error, "retry_after": retry_after,
                    "retryable": True}

        self._finalize_failure(step_id, result.error_code or "upstream_error",
                               result.error or "调用失败", release=True,
                               http_status=result.http_status,
                               latency_ms=result.latency_ms)
        return {"status": "failed", "error_code": result.error_code,
                "error": result.error, "retryable": bool(result.retryable),
                "http_status": result.http_status}

    def handle_job(self, job) -> dict[str, Any]:
        step = self.store.one("SELECT * FROM run_steps WHERE id=?", (job["step_id"],))
        if step is None:
            return {"action": "dead", "error": "步骤已被删除"}
        if step["status"] not in {"queued"}:
            return {"action": "done", "error": f"步骤状态 {step['status']}"}
        remaining = max(0, int(job["max_attempts"]) - int(job["attempts"]))
        outcome = self._execute_step(step["id"], job_attempts_left=remaining)
        if outcome["status"] == "queued":
            return {"action": "requeue", "delay": outcome.get("retry_after", 1.0),
                    "error": outcome.get("error")}
        if outcome["status"] == "failed" and outcome.get("retryable"):
            return {"action": "dead", "error": f"{outcome.get('error_code')}: "
                                                f"{outcome.get('error')}"}
        return {"action": "done", "error": outcome.get("error")}

    def _finalize_success(self, step_id: str, result) -> None:
        row = self.store.one("SELECT * FROM run_steps WHERE id=?", (step_id,))
        cost = row["cost"]
        now = time.time()
        with self.store.write() as c:
            c.execute(
                "UPDATE run_steps SET status='succeeded', output=?, http_status=?,"
                " finished_at=?, error_code=NULL, error=NULL WHERE id=?",
                (dumps(result.output), result.http_status, now, step_id))
            c.execute(
                "UPDATE runs SET reserved=reserved-?, settled=settled+? WHERE id=?",
                (cost, cost, row["run_id"]))
            balances = c.execute("SELECT reserved, settled FROM runs WHERE id=?",
                                 (row["run_id"],)).fetchone()
            c.execute(
                "INSERT INTO budget_entries(run_id, step_id, kind, amount, reserved_after,"
                " settled_after, ts) VALUES (?,?,'settle',?,?,?,?)",
                (row["run_id"], step_id, cost, balances["reserved"], balances["settled"], now))
            self.events.append(c, row["run_id"], "step.succeeded",
                               {"step_id": step_id, "tool": row["tool"], "cost": cost,
                                "http_status": result.http_status,
                                "latency_ms": result.latency_ms})
        self.audit.append(row["tool"], "step.succeeded", f"step:{step_id}",
                          {"run_id": row["run_id"], "cost": cost})
        if self.metrics is not None:
            self.metrics.inc("gantry_steps_total", {"tool": row["tool"], "status": "succeeded"})
            self.metrics.inc("gantry_budget_settled_total", {"tool": row["tool"]}, cost)

    def _finalize_failure(self, step_id: str, code: str, message: str,
                          release: bool, detail: dict | None = None,
                          output: Any = None, http_status: int | None = None,
                          latency_ms: float | None = None) -> None:
        row = self.store.one("SELECT * FROM run_steps WHERE id=?", (step_id,))
        if row["status"] in TERMINAL_STEP:
            return
        cost = row["cost"]
        now = time.time()
        charge = cost if not release else 0
        with self.store.write() as c:
            c.execute(
                "UPDATE run_steps SET status='failed', error_code=?, error=?, finished_at=?,"
                " http_status=?, output=? WHERE id=?",
                (code, message, now, http_status,
                 dumps(output) if output is not None else None, step_id))
            c.execute(
                "UPDATE runs SET reserved=reserved-?, settled=settled+? WHERE id=?",
                (cost, charge, row["run_id"]))
            balances = c.execute("SELECT reserved, settled FROM runs WHERE id=?",
                                 (row["run_id"],)).fetchone()
            c.execute(
                "INSERT INTO budget_entries(run_id, step_id, kind, amount, reserved_after,"
                " settled_after, ts) VALUES (?,?,?,?,?,?,?)",
                (row["run_id"], step_id, "settle" if charge else "release", charge or cost,
                 balances["reserved"], balances["settled"], now))
            self.events.append(c, row["run_id"], "step.failed",
                               {"step_id": step_id, "tool": row["tool"], "code": code,
                                "message": message, "charged": charge})
        self.audit.append(row["tool"], "step.failed", f"step:{step_id}",
                          {"run_id": row["run_id"], "code": code, "charged": charge,
                           "detail": detail or {}})
        if self.metrics is not None:
            self.metrics.inc("gantry_steps_total", {"tool": row["tool"], "status": "failed"})
            if charge:
                self.metrics.inc("gantry_budget_settled_total", {"tool": row["tool"]}, charge)

    # ================= 死信重放 =================

    def replay_dead_job(self, principal: dict, job_id: str) -> dict[str, Any]:
        """把「重试预算耗尽」的作业放回队列，并重新占用预算。

        必须回到编排层做：重放要重新扣预算、重置步骤状态、写事件，
        JobQueue 只认识自己的表，不应该知道预算账本。
        """
        job = self.store.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if job is None:
            raise NotFound(f"作业不存在：{job_id}")
        if job["status"] != "dead":
            raise Conflict(f"只有死信作业可以重放（当前 {job['status']}）")
        step = self.store.one("SELECT * FROM run_steps WHERE id=?", (job["step_id"],))
        if step is None:
            raise NotFound("作业关联的步骤已不存在")
        if step["status"] not in {"failed"}:
            raise Conflict(f"步骤状态 {step['status']} 不允许重放")
        run = self.store.one("SELECT * FROM runs WHERE id=?", (step["run_id"],))
        if run is None or run["status"] != "open":
            raise RunClosed("运行已关闭，不能重放死信")

        cost = step["cost"]
        now = time.time()
        with self.store.write() as c:
            cur = c.execute(
                "UPDATE runs SET reserved=reserved+? WHERE id=? AND status='open'"
                " AND reserved+settled+?<=budget", (cost, step["run_id"], cost))
            if cur.rowcount == 0:
                raise BudgetExceeded("运行预算不足，无法重放死信",
                                     details={"cost": cost, "run_id": step["run_id"]})
            balances = c.execute("SELECT reserved, settled FROM runs WHERE id=?",
                                 (step["run_id"],)).fetchone()
            c.execute(
                "INSERT INTO budget_entries(run_id, step_id, kind, amount, reserved_after,"
                " settled_after, ts) VALUES (?,?,'reserve',?,?,?,?)",
                (step["run_id"], step["id"], cost, balances["reserved"],
                 balances["settled"], now))
            c.execute(
                "UPDATE run_steps SET status='queued', error_code=NULL, error=NULL,"
                " finished_at=NULL, attempt=0 WHERE id=?", (step["id"],))
            c.execute(
                "UPDATE jobs SET status='queued', attempts=0, visible_at=?, last_error=NULL,"
                " lease_owner=NULL, lease_expires_at=NULL, updated_at=? WHERE id=?",
                (now, now, job_id))
            self.events.append(c, step["run_id"], "step.replayed",
                               {"step_id": step["id"], "job_id": job_id, "cost": cost})
        self.audit.append(principal["name"], "job.replayed", f"job:{job_id}",
                          {"step_id": step["id"], "cost": cost})
        return {"job_id": job_id, "step_id": step["id"], "status": "queued", "cost": cost}

    # ================= 运维视图 =================
    def overview(self) -> dict[str, Any]:
        run_counts = {r["status"]: r["n"] for r in self.store.all(
            "SELECT status, COUNT(*) AS n FROM runs GROUP BY status")}
        step_counts = {r["status"]: r["n"] for r in self.store.all(
            "SELECT status, COUNT(*) AS n FROM run_steps GROUP BY status")}
        tool_counts = self.store.scalar("SELECT COUNT(*) FROM tools", (), 0)
        published = self.store.scalar(
            "SELECT COUNT(*) FROM tool_versions WHERE status='published'", (), 0)
        pending = self.store.scalar(
            "SELECT COUNT(*) FROM approvals WHERE status='pending'", (), 0)
        budget = self.store.one(
            "SELECT COALESCE(SUM(settled),0) AS settled, COALESCE(SUM(reserved),0) AS reserved"
            " FROM runs")
        recent = self.store.all(
            "SELECT id, title, status, created_at FROM runs ORDER BY created_at DESC LIMIT 5")
        return {
            "tools": {"total": tool_counts, "published": published},
            "runs": run_counts,
            "steps": step_counts,
            "approvals_pending": pending,
            "budget": {"settled": budget["settled"], "reserved": budget["reserved"]},
            "jobs": self.jobs.depth(),
            "breakers": self.breakers.snapshot() if self.breakers else [],
            "recent_runs": [dict(r) for r in recent],
        }

    def verify_budget(self) -> dict[str, Any]:
        issues = []
        rows = self.store.all("SELECT * FROM runs")
        for row in rows:
            if row["reserved"] < 0 or row["settled"] < 0:
                issues.append({"run_id": row["id"], "reason": "余额为负",
                               "reserved": row["reserved"], "settled": row["settled"]})
                continue
            if row["reserved"] + row["settled"] > row["budget"]:
                issues.append({"run_id": row["id"], "reason": "超出预算",
                               "budget": row["budget"], "reserved": row["reserved"],
                               "settled": row["settled"]})
            agg = self.store.one(
                "SELECT COALESCE(SUM(CASE WHEN kind='settle' THEN amount END),0) AS settled,"
                " COALESCE(SUM(CASE WHEN kind='reserve' THEN amount END),0) AS reserved,"
                " COALESCE(SUM(CASE WHEN kind='release' THEN amount END),0) AS released"
                " FROM budget_entries WHERE run_id=?", (row["id"],))
            if agg["settled"] != row["settled"]:
                issues.append({"run_id": row["id"], "reason": "settled 与台账不符",
                               "expected": agg["settled"], "actual": row["settled"]})
            if agg["reserved"] - agg["released"] - agg["settled"] != row["reserved"]:
                issues.append({"run_id": row["id"], "reason": "reserved 与台账不符",
                               "expected": agg["reserved"] - agg["released"] - agg["settled"],
                               "actual": row["reserved"]})
        return {"ok": not issues, "runs": len(rows), "issues": issues}
