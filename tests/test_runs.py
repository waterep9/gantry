"""运行与步骤：预算、幂等、拒绝留痕、审批、关闭与释放。"""

from __future__ import annotations

import threading
import time

import pytest

from conftest import wait_for
from gantry.errors import (BudgetExceeded, Conflict, Forbidden, NotFound,
                           RunClosed, Unprocessable)


def new_run(env, budget=100, principal=None, title="测试运行"):
    return env.deps.runs.create_run(principal or env.agent, title, budget)


def invoke(env, run, tool, payload, key=None, principal=None, async_=False):
    return env.deps.runs.invoke(principal or env.agent, run["id"], tool, payload,
                                idempotency_key=key, async_=async_)


# ---------------- 运行生命周期 ----------------

def test_create_run_defaults_and_event(env):
    run = new_run(env)
    assert run["status"] == "open"
    assert run["budget"] == 100
    assert run["reserved"] == 0 and run["settled"] == 0
    events = env.deps.events.list(run["id"])
    assert events[0]["type"] == "run.opened"
    assert env.deps.audit.verify()["valid"]


@pytest.mark.parametrize("budget", [0, -5, 10_000])
def test_create_run_rejects_bad_budget(env, budget):
    with pytest.raises(Unprocessable):
        new_run(env, budget=budget)


def test_create_run_idempotent(env):
    first = env.deps.runs.create_run(env.agent, "幂等", 20, idempotency_key="run-key")
    second = env.deps.runs.create_run(env.agent, "幂等", 20, idempotency_key="run-key")
    assert first["id"] == second["id"]
    assert second["replayed"] is True


def test_unknown_run_and_tool(env):
    with pytest.raises(NotFound):
        env.deps.runs.get_run("run_missing")
    run = new_run(env)
    with pytest.raises(NotFound):
        invoke(env, run, "nope.none", {})


def test_invoke_success_settles_budget(env):
    run = new_run(env, budget=50)
    result = invoke(env, run, "orders.lookup", {"order_id": "O-1001"})
    step = result["step"]
    assert step["status"] == "succeeded"
    assert step["output"]["order"]["id"] == "O-1001"
    detail = env.deps.runs.get_run(run["id"])
    assert detail["settled"] == 1
    assert detail["reserved"] == 0
    assert detail["remaining"] == 49
    assert env.deps.runs.verify_budget()["ok"]


def test_budget_exceeded_leaves_rejected_step(env):
    run = new_run(env, budget=2)
    with pytest.raises(BudgetExceeded) as exc:
        invoke(env, run, "payments.charge", {"order_id": "O-1001", "amount": 100})
    step_id = exc.value.details["step_id"]
    step = env.deps.runs.get_step(step_id)
    assert step["status"] == "rejected"
    assert step["error_code"] == "budget_exceeded"
    assert env.deps.runs.get_run(run["id"])["settled"] == 0
    assert env.demo.calls.get("/payments/charge", 0) == 0


def test_policy_denied_records_step(env):
    run = new_run(env)
    with pytest.raises(Forbidden) as exc:
        invoke(env, run, "billing.refund", {"payment_id": "PAY-00001"})
    step = env.deps.runs.get_step(exc.value.details["step_id"])
    assert step["status"] == "rejected"
    assert step["error_code"] == "policy_denied"
    assert env.demo.calls.get("/billing/refund", 0) == 0


def test_missing_tool_scope_rejected(env):
    limited = env.deps.keys.create("limited-invoker", ["runs:invoke"])
    principal = env.deps.keys.lookup(limited["key"])
    run = new_run(env, principal=principal)
    with pytest.raises(Forbidden) as exc:
        invoke(env, run, "orders.lookup", {"order_id": "O-1001"}, principal=principal)
    step = env.deps.runs.get_step(exc.value.details["step_id"])
    assert step["error_code"] == "tool_scope_missing"


def test_input_schema_violation(env):
    run = new_run(env)
    with pytest.raises(Unprocessable) as exc:
        invoke(env, run, "orders.lookup", {"order_id": "X-1"})
    step = env.deps.runs.get_step(exc.value.details["step_id"])
    assert step["error_code"] == "input_schema_invalid"
    assert env.demo.calls.get("/orders/O-1001", 0) == 0


def test_oversized_input_rejected(env):
    run = new_run(env)
    with pytest.raises(Unprocessable):
        invoke(env, run, "orders.lookup", {"order_id": "O-1001", "pad": "x" * 300_000})


def test_invoke_on_closed_run(env):
    run = new_run(env)
    env.deps.runs.close_run(env.agent, run["id"])
    with pytest.raises(RunClosed):
        invoke(env, run, "orders.lookup", {"order_id": "O-1001"})


# ---------------- 幂等 ----------------

def test_idempotent_replay_does_not_double_charge(env):
    run = new_run(env, budget=50)
    first = invoke(env, run, "payments.charge",
                   {"order_id": "O-1001", "amount": 19900}, key="pay-1")
    second = invoke(env, run, "payments.charge",
                    {"order_id": "O-1001", "amount": 19900}, key="pay-1")
    assert second["replayed"] is True
    assert second["step"]["id"] == first["step"]["id"]
    detail = env.deps.runs.get_run(run["id"])
    assert detail["settled"] == 5
    assert env.demo.calls.get("/payments/charge", 0) == 1


def test_idempotency_is_scoped_per_run(env):
    run_a, run_b = new_run(env), new_run(env)
    invoke(env, run_a, "orders.lookup", {"order_id": "O-1001"}, key="same")
    other = invoke(env, run_b, "orders.lookup", {"order_id": "O-1001"}, key="same")
    assert other["replayed"] is False


def test_concurrent_same_idempotency_key_executes_once(env):
    run = new_run(env, budget=60)
    results, errors = [], []
    barrier = threading.Barrier(6)

    def worker():
        try:
            barrier.wait(timeout=5)
            results.append(invoke(env, run, "payments.charge",
                                  {"order_id": "O-1001", "amount": 19900}, key="race"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors
    assert len({r["step"]["id"] for r in results}) == 1
    assert sum(1 for r in results if not r["replayed"]) == 1
    assert env.demo.calls.get("/payments/charge", 0) == 1
    assert env.deps.runs.get_run(run["id"])["settled"] == 5


# ---------------- 失败与预算释放 ----------------

def test_upstream_failure_releases_budget(env):
    env.demo.set_fault("/orders/O-1001", "error_500", 5)
    run = new_run(env)
    result = invoke(env, run, "orders.lookup", {"order_id": "O-1001"})
    assert result["step"]["status"] == "failed"
    assert result["step"]["error_code"] in {"upstream_5xx", "circuit_open"}
    detail = env.deps.runs.get_run(run["id"])
    assert detail["settled"] == 0 and detail["reserved"] == 0
    assert env.deps.runs.verify_budget()["ok"]


def test_output_schema_violation_charges_but_fails(env, tmp_path):
    from gantry.registry import Registry
    spec = {
        "description": "输出契约故意写错",
        "side_effect": "read", "cost": 2, "max_attempts": 1,
        "connector": {"type": "http", "method": "POST",
                      "url": f"{env.base_url}/reports/echo",
                      "body": {"value": "x"}, "response_map": {"echo": "body.echo"}},
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "output_schema": {"type": "object", "properties": {"echo": {"type": "string"}},
                          "required": ["echo"]},
    }
    registry = Registry(env.deps.store, env.settings, None)
    registry.create("bad.output", "坏输出", "d", "c", "t", spec, "t")
    registry.publish("bad.output", 1, "t")
    run = new_run(env, budget=10)
    result = invoke(env, run, "bad.output", {})
    assert result["step"]["status"] == "failed"
    assert result["step"]["error_code"] == "output_schema_violation"
    # 上游已经执行过了，费用照收（避免用失败刷免费调用）
    assert env.deps.runs.get_run(run["id"])["settled"] == 2


def test_missing_secret_fails_without_calling_upstream(env, monkeypatch):
    monkeypatch.delenv("GANTRY_TEST_SECRET", raising=False)
    from gantry.registry import Registry
    spec = {
        "description": "需要密钥的工具", "side_effect": "read", "cost": 1,
        "max_attempts": 1, "secret_refs": ["GANTRY_TEST_SECRET"],
        "connector": {"type": "http", "method": "POST",
                      "url": f"{env.base_url}/reports/echo",
                      "headers": {"Authorization": "Bearer {{env.GANTRY_TEST_SECRET}}"},
                      "body": {"value": "x"}},
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    }
    Registry(env.deps.store, env.settings, None).create("needs.secret", "s", "d", "c", "t",
                                                        spec, "t")
    Registry(env.deps.store, env.settings, None).publish("needs.secret", 1, "t")
    run = new_run(env)
    result = invoke(env, run, "needs.secret", {})
    assert result["step"]["error_code"] == "secret_missing"
    assert env.demo.calls.get("/reports/echo", 0) == 0


def test_attempts_are_recorded(env):
    env.demo.set_fault("/orders/O-1001", "error_500", 1)
    run = new_run(env)
    result = invoke(env, run, "orders.purge", {"order_id": "O-1001"})
    assert result["pending"] is True  # 破坏性操作先审批
    approval_id = result["approval"]["id"]
    env.deps.jobs.start()
    env.deps.runs.decide_approval(env.operator, approval_id, "approve")
    step = wait_for(env.deps, result["step"]["id"])
    assert step["status"] == "failed"  # /orders/... 返回 500 两次后失败
    assert len(step["attempts"]) >= 1
    assert all("latency_ms" in a for a in step["attempts"])


# ---------------- 审批 ----------------

def test_destructive_call_creates_approval_without_reserving(env):
    run = new_run(env, budget=10)
    result = invoke(env, run, "orders.purge", {"order_id": "O-1003"})
    assert result["pending"] is True
    assert result["step"]["status"] == "awaiting_approval"
    approval = result["approval"]
    assert approval["status"] == "pending"
    detail = env.deps.runs.get_run(run["id"])
    assert detail["reserved"] == 0 and detail["settled"] == 0
    assert env.deps.runs.list_approvals("pending")[0]["id"] == approval["id"]


def test_approve_executes_and_settles(env):
    env.deps.jobs.start()
    run = new_run(env)
    pending = invoke(env, run, "orders.purge", {"order_id": "O-1003"})
    decision = env.deps.runs.decide_approval(env.operator, pending["approval"]["id"],
                                             "approve", "已核对工单")
    assert decision["approval"]["status"] == "approved"
    step = wait_for(env.deps, pending["step"]["id"])
    assert step["status"] == "succeeded"
    assert step["output"] == {"purged": "O-1003"}
    detail = env.deps.runs.get_run(run["id"])
    assert detail["settled"] == 2
    assert env.deps.runs.verify_budget()["ok"]


def test_deny_leaves_step_denied_without_charge(env):
    run = new_run(env)
    pending = invoke(env, run, "orders.purge", {"order_id": "O-1003"})
    decision = env.deps.runs.decide_approval(env.operator, pending["approval"]["id"],
                                             "deny", "工单不成立")
    assert decision["approval"]["status"] == "denied"
    assert decision["step"]["status"] == "denied"
    assert decision["step"]["error_code"] == "approval_denied"
    detail = env.deps.runs.get_run(run["id"])
    assert detail["settled"] == 0 and detail["reserved"] == 0


def test_requester_cannot_self_approve(env):
    both = env.deps.keys.create("self-approver", ["runs:invoke", "approvals:decide",
                                                   "orders:purge"])
    principal = env.deps.keys.lookup(both["key"])
    run = env.deps.runs.create_run(principal, "自批", 20)
    pending = invoke(env, run, "orders.purge", {"order_id": "O-1003"}, principal=principal)
    with pytest.raises(Forbidden):
        env.deps.runs.decide_approval(principal, pending["approval"]["id"], "approve")
    assert env.deps.runs.get_step(pending["step"]["id"])["status"] == "awaiting_approval"


def test_approval_requires_scope(env):
    pending = invoke(env, new_run(env), "orders.purge", {"order_id": "O-1003"})
    with pytest.raises(Forbidden):
        env.deps.runs.decide_approval(env.agent, pending["approval"]["id"], "approve")


def test_approval_expiry(env):
    run = new_run(env)
    pending = invoke(env, run, "orders.purge", {"order_id": "O-1003"})
    env.deps.store.conn().execute("UPDATE approvals SET expires_at=? WHERE id=?",
                                  (time.time() - 1, pending["approval"]["id"]))
    assert env.deps.runs.expire_approvals() == 1
    assert env.deps.runs.get_step(pending["step"]["id"])["error_code"] == "approval_expired"
    with pytest.raises(Conflict):
        env.deps.runs.decide_approval(env.operator, pending["approval"]["id"], "approve")


def test_approval_with_insufficient_budget(env):
    run = new_run(env, budget=1)
    pending = invoke(env, run, "orders.purge", {"order_id": "O-1003"})
    with pytest.raises(BudgetExceeded):
        env.deps.runs.decide_approval(env.operator, pending["approval"]["id"], "approve")
    assert env.deps.runs.get_step(pending["step"]["id"])["error_code"] == "budget_exceeded"
    assert env.deps.runs.get_run(run["id"])["settled"] == 0


# ---------------- 异步 ----------------

def test_async_invoke_runs_via_job(env):
    env.deps.jobs.start()
    run = new_run(env)
    result = invoke(env, run, "reports.sales", {"days": 2}, async_=True)
    assert result["pending"] is True
    assert result["step"]["status"] == "queued"
    step = wait_for(env.deps, result["step"]["id"])
    assert step["status"] == "succeeded"
    assert step["output"]["days"] == 2
    jobs = env.deps.jobs.list("done")
    assert any(j["step_id"] == step["id"] for j in jobs)


# ---------------- 关闭 ----------------

def test_close_refuses_active_steps_then_force_releases(env):
    env.deps.jobs.stop()
    run = new_run(env)
    pending = invoke(env, run, "orders.purge", {"order_id": "O-1003"})
    async_step = invoke(env, run, "reports.sales", {"days": 1}, async_=True)
    assert async_step["step"]["status"] == "queued"
    with pytest.raises(Conflict) as exc:
        env.deps.runs.close_run(env.agent, run["id"])
    assert len(exc.value.details["active_steps"]) == 2
    closed = env.deps.runs.close_run(env.agent, run["id"], force=True, reason="收尾")
    assert closed["status"] == "closed"
    assert closed["reserved"] == 0
    statuses = {s["id"]: s["status"] for s in closed["steps"]}
    assert statuses[pending["step"]["id"]] == "cancelled"
    assert statuses[async_step["step"]["id"]] == "cancelled"
    assert env.deps.runs.verify_budget()["ok"]
    # 审批也一并取消
    approval = env.deps.runs.list_approvals("cancelled")
    assert any(a["step_id"] == pending["step"]["id"] for a in approval)


def test_events_are_monotonic(env):
    run = new_run(env)
    invoke(env, run, "orders.lookup", {"order_id": "O-1001"})
    invoke(env, run, "inventory.check", {"sku": "SKU-RED-M"})
    events = env.deps.events.list(run["id"])
    seqs = [e["seq"] for e in events]
    assert seqs == sorted(seqs) == list(range(1, len(seqs) + 1))
    types = [e["type"] for e in events]
    assert types[0] == "run.opened"
    assert types.count("step.queued") == 2
    assert types.count("step.succeeded") == 2


def test_overview_reports_pending_approval(env):
    invoke(env, new_run(env), "orders.purge", {"order_id": "O-1003"})
    overview = env.deps.runs.overview()
    assert overview["approvals_pending"] == 1
    assert overview["tools"]["published"] >= 8
