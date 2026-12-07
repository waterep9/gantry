"""端到端故障演练：真实 HTTP、真实上游、真实熔断与审批。

与 pytest 的区别：这里跑在生产形态上（uvicorn + 独立上游进程 + 真实网络），
用 HTTP 驱动，验证的是「部署起来的系统」而不是「进程内的函数」。评审者可以
直接用 ``python scripts/scenarios.py`` 复现全部结论。

用法::

    python scripts/scenarios.py            # 默认所有场景
    python scripts/scenarios.py --verbose  # 打印每一步的细节
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import tempfile
import time
from dataclasses import replace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from gantry.app import build_deps, create_app  # noqa: E402
from gantry.config import Settings  # noqa: E402
from gantry.demo import seed  # noqa: E402
from gantry.demo_upstream import serve_in_thread  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []
VERBOSE = False


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), detail))
    mark = "✅" if condition else "❌"
    show_detail = detail and (VERBOSE or not condition)
    print(f"{mark} {name}" + (f"  [{detail}]" if show_detail else ""))


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_http(url: str, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(url, timeout=1.0).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.05)
    raise RuntimeError(f"服务未就绪：{url}")


def invoke(client, token, run_id, tool, payload, **extra):
    body = {"tool": tool, "input": payload, **extra}
    return client.post(f"/api/runs/{run_id}/steps", headers={"Authorization": f"Bearer {token}"},
                       json=body)


def wait_step(client, token, step_id, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get(f"/api/steps/{step_id}", headers={"Authorization": f"Bearer {token}"})
        step = resp.json()
        if step["status"] not in {"queued", "running"}:
            return step
        time.sleep(0.05)
    return step


def main() -> int:
    global VERBOSE
    parser = argparse.ArgumentParser()
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    VERBOSE = args.verbose
    if VERBOSE:
        print("verbose 模式：每条断言都打印细节")

    data_dir = tempfile.mkdtemp(prefix="gantry-scenarios-")
    upstream_base, upstream_server, upstream_thread = serve_in_thread(0)
    demo = upstream_server.config.app.state.demo

    settings = replace(
        Settings.from_env(),
        data_dir=__import__("pathlib").Path(data_dir),
        db_path=os.path.join(data_dir, "gantry.db"),
        demo_base_url=upstream_base,
        backoff_base_ms=20,
        backoff_cap_ms=200,
        breaker_threshold=3,
        breaker_cooldown_seconds=0.5,
        breaker_max_cooldown_seconds=2.0,
        approval_ttl_seconds=120,
    )
    deps = build_deps(settings)
    seeded = seed(deps.store, settings, deps.registry, deps.policy, deps.keys, deps.audit,
                  base_url=upstream_base, with_example=False)
    tokens = seeded["tokens"]
    agent, operator = tokens["agent"], tokens["operator"]

    port = free_port()
    app = create_app(settings, deps)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    import threading
    thread = threading.Thread(target=server.run, name="gantry-scenarios", daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    wait_http(f"{base}/api/health")

    headers = {"Authorization": f"Bearer {agent}"}
    with httpx.Client(base_url=base, timeout=10.0) as client:
        print("\n== 1. 正常调用与契约 ==")
        run = client.post("/api/runs", headers=headers,
                          json={"title": "演练：正常链路", "budget": 100}).json()
        run_id = run["id"]
        resp = invoke(client, agent, run_id, "orders.lookup", {"order_id": "O-1001"})
        step = resp.json()["step"]
        check("只读调用成功", resp.status_code == 200 and step["status"] == "succeeded")
        check("输出符合契约字段", step["output"]["order"]["id"] == "O-1001")
        detail = client.get(f"/api/runs/{run_id}", headers=headers).json()
        check("预算已结算", detail["settled"] == 1 and detail["reserved"] == 0,
              f"settled={detail['settled']}")

        print("\n== 2. 契约与权限边界 ==")
        bad = invoke(client, agent, run_id, "orders.lookup", {"order_id": "not-an-id"})
        check("入参不合契约返回 422", bad.status_code == 422, str(bad.status_code))
        check("拒绝原因带字段错误", bool(bad.json()["error"]["details"]["errors"]))
        check("契约失败不触达上游", demo.calls.get("/orders/not-an-id", 0) == 0)
        denied = invoke(client, agent, run_id, "billing.refund", {"payment_id": "PAY-00001"})
        check("策略拒绝非财务退款", denied.status_code == 403
              and denied.json()["error"]["code"] == "forbidden")
        check("拒绝调用留痕", denied.json()["error"]["details"]["step_id"].startswith("stp_"))

        print("\n== 3. 破坏性操作审批 ==")
        pending = invoke(client, agent, run_id, "orders.purge", {"order_id": "O-1003"})
        check("破坏性调用进入审批", pending.status_code == 202
              and pending.json()["step"]["status"] == "awaiting_approval")
        approval_id = pending.json()["approval"]["id"]
        self_denied = client.post(f"/api/approvals/{approval_id}/decision",
                                  headers=headers, json={"decision": "approve"})
        check("申请人不能自批", self_denied.status_code == 403)
        approved = client.post(f"/api/approvals/{approval_id}/decision",
                               headers={"Authorization": f"Bearer {operator}"},
                               json={"decision": "approve", "note": "演练批准"})
        check("他人批准成功", approved.status_code == 200
              and approved.json()["approval"]["status"] == "approved")
        executed = wait_step(client, agent, pending.json()["step"]["id"])
        check("批准后自动执行", executed["status"] == "succeeded", executed["status"])

        print("\n== 4. 幂等与重复扣款 ==")
        first = invoke(client, agent, run_id, "payments.charge",
                       {"order_id": "O-1002", "amount": 8800}, idempotency_key="scn-pay-1")
        second = invoke(client, agent, run_id, "payments.charge",
                        {"order_id": "O-1002", "amount": 8800}, idempotency_key="scn-pay-1")
        check("同键重放复用同一步骤", second.json()["step"]["id"] == first.json()["step"]["id"])
        check("重放标记为 replayed", second.json()["replayed"] is True)
        check("上游只被扣款一次", demo.calls.get("/payments/charge", 0) == 1,
              f"calls={demo.calls.get('/payments/charge', 0)}")

        print("\n== 5. 预算硬限 ==")
        small = client.post("/api/runs", headers=headers,
                            json={"title": "演练：预算 2", "budget": 2}).json()
        over = invoke(client, agent, small["id"], "payments.charge",
                      {"order_id": "O-1001", "amount": 19900})
        check("超预算返回 409", over.status_code == 409
              and over.json()["error"]["code"] == "budget_exceeded")
        small_detail = client.get(f"/api/runs/{small['id']}", headers=headers).json()
        check("超预算未扣款", small_detail["settled"] == 0 and small_detail["reserved"] == 0)

        print("\n== 6. 上游故障与重试 ==")
        demo.set_fault("/orders/O-1002", "error_500", 1)
        retried = invoke(client, agent, run_id, "orders.lookup", {"order_id": "O-1002"})
        check("单次 5xx 后重试成功", retried.json()["step"]["status"] == "succeeded")

        demo.set_fault("/inventory/SKU-RED-M", "error_500", 20)
        broken = invoke(client, agent, run_id, "inventory.check", {"sku": "SKU-RED-M"})
        broken_step = broken.json()["step"]
        check("持续 5xx 最终失败", broken_step["status"] == "failed")
        check("失败错误码可解释", broken_step["error_code"] in
              {"upstream_5xx", "circuit_open"}, str(broken_step["error_code"]))
        check("失败不计费（预算已释放）",
              client.get(f"/api/runs/{run_id}", headers=headers).json()["reserved"] == 0)
        demo.clear_faults()

        print("\n== 7. 熔断与恢复 ==")
        # 上一步已把阈值打满，此时同版本工具应快速失败
        fast = invoke(client, agent, run_id, "inventory.check", {"sku": "SKU-BLUE-L"})
        check("熔断期快速失败", fast.json()["step"]["error_code"] == "circuit_open",
              str(fast.json()["step"]["error_code"]))
        time.sleep(1.2)
        recovered = invoke(client, agent, run_id, "inventory.check", {"sku": "SKU-BLUE-L"})
        check("冷却后半开恢复", recovered.json()["step"]["status"] == "succeeded",
              str(recovered.json()["step"]["status"]))

        print("\n== 8. 响应体与重定向防护 ==")
        demo.set_fault("/reports/sales", "huge", 1)
        huge = invoke(client, agent, run_id, "reports.sales", {"days": 5})
        check("超大响应被截断拒绝", huge.json()["step"]["error_code"] == "response_too_large")
        demo.set_fault("/reports/sales", "redirect", 1)
        redirect = invoke(client, agent, run_id, "reports.sales", {"days": 5})
        check("重定向不跟随", redirect.json()["step"]["error_code"] == "unexpected_redirect")
        demo.clear_faults()

        print("\n== 9. 异步与死信重放 ==")
        demo.set_fault("/orders/O-1002", "error_500", 50)
        async_run = client.post("/api/runs", headers=headers,
                                json={"title": "演练：异步死信", "budget": 20}).json()
        queued = invoke(client, agent, async_run["id"], "orders.lookup",
                        {"order_id": "O-1002"}, **{"async": True})
        check("异步调用返回 202", queued.status_code == 202)
        dead_step = wait_step(client, agent, queued.json()["step"]["id"])
        check("重试耗尽后失败", dead_step["status"] == "failed")
        jobs = client.get("/api/jobs", headers={"Authorization": f"Bearer {tokens['admin']}"}).json()
        dead = [j for j in jobs["items"] if j["status"] == "dead"]
        check("作业进入死信队列", len(dead) >= 1, f"dead={len(dead)}")
        demo.clear_faults()
        job_id = dead[0]["id"]
        replay = client.post(f"/api/jobs/{job_id}/replay",
                             headers={"Authorization": f"Bearer {tokens['admin']}"})
        check("死信可重放", replay.status_code == 200)
        revived = wait_step(client, agent, queued.json()["step"]["id"], timeout=15)
        check("重放后执行成功", revived["status"] == "succeeded",
              f"{revived['status']}/{revived['error_code']}/attempt={revived['attempt']}")

        print("\n== 10. 并发预算不超卖 ==")
        conc = client.post("/api/runs", headers=headers,
                           json={"title": "演练：并发预算", "budget": 6}).json()

        def worker():
            return invoke(client, agent, conc["id"], "orders.reserve", {"order_id": "O-1002"})

        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(worker) for _ in range(8)]
            statuses = [f.result().status_code for f in futures]
        check("并发只有预算内成功", statuses.count(200) == 2, str(statuses))
        check("其余被预算拦下", statuses.count(409) == 6, str(statuses))
        budget_state = client.get("/api/budget/verify", headers=headers).json()
        check("台账自洽", budget_state["ok"] is True, str(budget_state["issues"]))

        print("\n== 11. 可观测面 ==")
        manifest = client.get("/api/manifest", headers=headers).json()
        names = {item["function"]["name"] for item in manifest["tools"]}
        check("模型清单已生成", "orders__lookup" in names and len(names) >= 7)
        check("被拒工具不进清单", "billing__refund" not in names)
        metrics = client.get("/metrics", headers={"Authorization": f"Bearer {tokens['builder']}"})
        check("指标暴露成功", metrics.status_code == 200 and "gantry_steps_total" in metrics.text)
        audit = client.get("/api/audit/verify", headers={"Authorization": f"Bearer {tokens['builder']}"})
        check("审计链完整", audit.json()["valid"] is True)
        events = client.get(f"/api/runs/{run_id}/events", headers=headers).json()["items"]
        check("事件序单调", [e["seq"] for e in events] == sorted(e["seq"] for e in events))
        check("事件含审批与调用", {"step.succeeded", "approval.approved"} <=
              {e["type"] for e in events})

        print("\n== 12. 关闭与只读保护 ==")
        closed = client.post(f"/api/runs/{run_id}/close", headers=headers,
                             json={"force": True, "reason": "演练收尾"})
        check("强制关闭释放预留", closed.json()["reserved"] == 0)
        after = invoke(client, agent, run_id, "orders.lookup", {"order_id": "O-1001"})
        check("关闭后调用被拒", after.status_code == 409
              and after.json()["error"]["code"] == "run_closed")

    server.should_exit = True
    upstream_server.should_exit = True
    deps.jobs.stop()
    deps.store.close()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n结果：{passed}/{total} 通过")
    if passed != total:
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  ❌ {name} {detail}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
