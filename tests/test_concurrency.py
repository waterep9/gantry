"""并发正确性：预算不超卖、审批只成功一次、关闭与调用竞争。"""

from __future__ import annotations

import threading
import time

import pytest

from gantry.errors import BudgetExceeded, Conflict, RunClosed


def _parallel(count, fn):
    barrier = threading.Barrier(count)
    results, errors = [], []

    def runner(index):
        try:
            barrier.wait(timeout=5)
            results.append(fn(index))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=runner, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    return results, errors


def test_budget_never_oversells(env):
    run = env.deps.runs.create_run(env.agent, "并发预算", 10)
    results, errors = _parallel(
        12, lambda i: env.deps.runs.invoke(env.agent, run["id"], "orders.reserve",
                                           {"order_id": "O-1002"}))
    assert len(results) == 3                     # 10 // 3
    assert len(errors) == 9
    assert all(isinstance(e, BudgetExceeded) for e in errors)
    detail = env.deps.runs.get_run(run["id"])
    assert detail["settled"] == 9 and detail["reserved"] == 0
    assert env.deps.runs.verify_budget()["ok"]
    assert env.demo.calls.get("/orders/O-1002/reserve", 0) == 3


def test_concurrent_reads_respect_budget(env):
    run = env.deps.runs.create_run(env.agent, "并发读", 5)
    results, errors = _parallel(
        8, lambda i: env.deps.runs.invoke(env.agent, run["id"], "orders.lookup",
                                          {"order_id": "O-1001"}))
    assert len(results) == 5 and len(errors) == 3
    assert env.deps.runs.get_run(run["id"])["settled"] == 5
    assert env.deps.runs.verify_budget()["ok"]


def test_concurrent_approval_only_one_wins(env):
    run = env.deps.runs.create_run(env.agent, "并发审批", 20)
    pending = env.deps.runs.invoke(env.agent, run["id"], "orders.purge",
                                   {"order_id": "O-1003"})
    approval_id = pending["approval"]["id"]
    results, errors = _parallel(
        5, lambda i: env.deps.runs.decide_approval(env.operator, approval_id, "approve"))
    assert len(results) == 1
    assert len(errors) == 4
    assert all(isinstance(e, Conflict) for e in errors)
    assert env.deps.runs.get_run(run["id"])["reserved"] == 2  # 只占一次
    assert len(env.deps.runs.list_approvals("approved")) == 1


def test_close_racing_invoke_keeps_budget_consistent(env):
    run = env.deps.runs.create_run(env.agent, "关闭竞争", 30)
    barrier = threading.Barrier(6)
    errors, results = [], []

    def invoker():
        barrier.wait(timeout=5)
        try:
            results.append(env.deps.runs.invoke(env.agent, run["id"], "orders.lookup",
                                                {"order_id": "O-1001"}))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=invoker) for _ in range(6)]
    for t in threads:
        t.start()
    time.sleep(0.005)   # 让调用先抢到写锁，制造真实的「调用 vs 关闭」竞争
    env.deps.runs.close_run(env.agent, run["id"], force=True, reason="并发收尾")
    for t in threads:
        t.join(timeout=10)

    assert len(results) + len(errors) == 6
    assert all(isinstance(e, RunClosed) for e in errors)
    detail = env.deps.runs.get_run(run["id"])
    assert detail["status"] == "closed"
    assert detail["reserved"] == 0
    assert env.deps.runs.verify_budget()["ok"]


def test_parallel_mixed_tools(env):
    run = env.deps.runs.create_run(env.agent, "混合并发", 24)
    calls = [
        ("orders.lookup", {"order_id": "O-1001"}),
        ("inventory.check", {"sku": "SKU-RED-M"}),
        ("reports.sales", {"days": 2}),
    ]
    results, errors = _parallel(
        12, lambda i: env.deps.runs.invoke(env.agent, run["id"],
                                           calls[i % len(calls)][0],
                                           calls[i % len(calls)][1]))
    assert len(results) + len(errors) == 12
    assert not errors
    assert env.deps.runs.get_run(run["id"])["settled"] == 16
    assert env.deps.runs.verify_budget()["ok"]


@pytest.mark.parametrize("workers", [4])
def test_budget_ledger_balanced(env, workers):
    run = env.deps.runs.create_run(env.agent, "账本", 20)
    _parallel(workers, lambda i: env.deps.runs.invoke(
        env.agent, run["id"], "orders.lookup", {"order_id": "O-1001"}))
    entries = env.deps.store.all(
        "SELECT kind, SUM(amount) AS total FROM budget_entries WHERE run_id=? GROUP BY kind",
        (run["id"],))
    totals = {row["kind"]: row["total"] for row in entries}
    detail = env.deps.runs.get_run(run["id"])
    assert totals.get("settle", 0) == detail["settled"]
    assert totals.get("reserve", 0) - totals.get("release", 0) - totals.get("settle", 0) \
        == detail["reserved"]
