"""可靠性：死信重放、熔断重排、租约回收、审计防篡改。"""

from __future__ import annotations

import time

from conftest import wait_for
from gantry.errors import Conflict


def _jobs(env, status):
    return env.deps.jobs.list(status)


def test_dead_job_replay_succeeds_and_re_reserves(env):
    env.deps.jobs.start()
    run = env.deps.runs.create_run(env.agent, "死信重放", 10)
    env.demo.set_fault("/orders/O-1001", "error_500", 50)
    result = env.deps.runs.invoke(env.agent, run["id"], "orders.lookup",
                                  {"order_id": "O-1001"}, async_=True)
    step = wait_for(env.deps, result["step"]["id"])
    assert step["status"] == "failed"
    assert step["error_code"] in {"upstream_5xx", "circuit_open"}
    dead = _jobs(env, "dead")
    assert len(dead) == 1 and dead[0]["step_id"] == step["id"]
    assert env.deps.runs.get_run(run["id"])["settled"] == 0

    env.demo.clear_faults()
    env.deps.runs.replay_dead_job(env.admin, dead[0]["id"])
    replayed = wait_for(env.deps, step["id"])
    assert replayed["status"] == "succeeded"
    detail = env.deps.runs.get_run(run["id"])
    assert detail["settled"] == 1 and detail["reserved"] == 0
    assert env.deps.runs.verify_budget()["ok"]


def test_replay_requires_dead_job(env):
    env.deps.jobs.start()
    run = env.deps.runs.create_run(env.agent, "非死信", 10)
    result = env.deps.runs.invoke(env.agent, run["id"], "orders.lookup",
                                  {"order_id": "O-1001"}, async_=True)
    wait_for(env.deps, result["step"]["id"])
    job = env.deps.store.one("SELECT id FROM jobs WHERE step_id=?", (result["step"]["id"],))
    with pytest_raises(Conflict):
        env.deps.runs.replay_dead_job(env.admin, job["id"])


class pytest_raises:
    """极简上下文管理器，避免为一个断言引入额外依赖分支。"""

    def __init__(self, exc_type):
        self.exc_type = exc_type

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        assert exc_type is not None and issubclass(exc_type, self.exc_type), \
            f"期望 {self.exc_type.__name__}，实际 {exc_type}"
        return True


def test_breaker_open_requeues_then_recovers(env):
    env.deps.jobs.start()
    run = env.deps.runs.create_run(env.agent, "熔断重排", 20)
    # 先用同步调用把熔断器打开（阈值 2）
    env.demo.set_fault("/orders/O-1001", "error_500", 2)
    first = env.deps.runs.invoke(env.agent, run["id"], "orders.lookup",
                                 {"order_id": "O-1001"})
    assert first["step"]["status"] == "failed"
    env.demo.clear_faults()
    # 熔断中：异步步骤应被重排而不是直接失败
    second = env.deps.runs.invoke(env.agent, run["id"], "orders.lookup",
                                  {"order_id": "O-1001"}, async_=True)
    step = wait_for(env.deps, second["step"]["id"], timeout=10)
    assert step["status"] == "succeeded"
    assert step["attempt"] >= 2
    events = [e["type"] for e in env.deps.events.list(run["id"])]
    assert "step.requeued" in events
    assert env.deps.runs.verify_budget()["ok"]


def test_breaker_isolation_between_tools(env):
    from helpers import tool_spec
    from gantry.registry import Registry

    registry = Registry(env.deps.store, env.settings, None)
    for name in ("iso.a", "iso.b"):
        registry.create(name, name, "d", "c", "t",
                        tool_spec(env.base_url, max_attempts=1), "t")
        registry.publish(name, 1, "t")
    ref_a = registry.resolve("iso.a", 1)
    ref_b = registry.resolve("iso.b", 1)
    ctx_run = {"id": "run_x"}
    step = {"id": "stp_x", "input": {"value": "x"}, "idempotency_key": None}
    env.demo.set_fault("/reports/echo", "error_500", 2)
    env.deps.executor.execute(ref_a, ctx_run, step, {})
    env.deps.executor.execute(ref_a, ctx_run, step, {})
    assert {b["tool"]: b["state"] for b in env.deps.breakers.snapshot()}["iso.a@v1"] == "open"
    env.demo.clear_faults()
    assert env.deps.executor.execute(ref_b, ctx_run, step, {}).ok


def test_leased_job_recovered_after_worker_crash(env):
    env.deps.jobs.stop()
    run = env.deps.runs.create_run(env.agent, "租约回收", 10)
    result = env.deps.runs.invoke(env.agent, run["id"], "orders.lookup",
                                  {"order_id": "O-1001"}, async_=True)
    job = env.deps.store.one("SELECT * FROM jobs WHERE step_id=?", (result["step"]["id"],))
    with env.deps.store.write() as c:
        c.execute("UPDATE jobs SET status='leased', lease_owner='dead-worker',"
                  " lease_expires_at=? WHERE id=?", (time.time() - 1, job["id"]))
    assert env.deps.jobs.reap_expired() == 1
    assert env.deps.store.one("SELECT status FROM jobs WHERE id=?",
                              (job["id"],))["status"] == "queued"
    env.deps.jobs.start()
    step = wait_for(env.deps, result["step"]["id"])
    assert step["status"] == "succeeded"


def test_closed_run_cancels_queued_step_without_charge(env):
    env.deps.jobs.stop()
    run = env.deps.runs.create_run(env.agent, "关闭后作业", 10)
    result = env.deps.runs.invoke(env.agent, run["id"], "reports.sales",
                                  {"days": 2}, async_=True)
    env.deps.runs.close_run(env.agent, run["id"], force=True, reason="取消")
    assert env.deps.runs.get_run(run["id"])["reserved"] == 0
    env.deps.jobs.start()
    time.sleep(0.2)
    step = env.deps.runs.get_step(result["step"]["id"])
    assert step["status"] == "cancelled"
    assert env.deps.runs.get_run(run["id"])["settled"] == 0
    assert env.deps.runs.verify_budget()["ok"]


def test_audit_tamper_is_detected(env):
    assert env.deps.audit.verify()["valid"]
    env.deps.store.conn().execute(
        "UPDATE audit SET detail='{\"tampered\":true}' WHERE id=1")
    result = env.deps.audit.verify()
    assert result["valid"] is False
    assert result["broken_at"] == 1
    assert "不符" in result["reason"]


def test_budget_verify_detects_manual_drift(env):
    run = env.deps.runs.create_run(env.agent, "漂移", 10)
    env.deps.store.conn().execute("UPDATE runs SET settled=99 WHERE id=?", (run["id"],))
    result = env.deps.runs.verify_budget()
    assert result["ok"] is False
    assert any("settled" in issue["reason"] for issue in result["issues"])


def test_metrics_capture_success_and_failure(env):
    run = env.deps.runs.create_run(env.agent, "指标", 20)
    env.deps.runs.invoke(env.agent, run["id"], "orders.lookup", {"order_id": "O-1001"})
    env.demo.set_fault("/inventory/SKU-RED-M", "error_500", 10)
    failed = env.deps.runs.invoke(env.agent, run["id"], "inventory.check",
                                  {"sku": "SKU-RED-M"})
    assert failed["step"]["status"] == "failed"
    text = env.deps.metrics.render()
    assert 'gantry_steps_total{status="succeeded",tool="orders.lookup"} 1' in text
    assert 'status="failed"' in text
    assert "gantry_step_latency_ms_bucket" in text
    snapshot = env.deps.metrics.snapshot()
    assert any(h["name"] == "gantry_step_latency_ms" for h in snapshot["histograms"])
