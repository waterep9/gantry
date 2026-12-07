"""基础压测：直连上游 vs 经 Gantry，以及不同并发下的延迟分布。

用法（先起 ``gantry demo``）::

    python scripts/bench.py --duration 4

两点必须说明，否则数字会被误读：

1. **每线程复用 httpx.Client**：每请求新建客户端的构造成本（Windows 上可达
   百毫秒级）会完全盖过被测逻辑，第一版压测就因此得到「直连上游 5 rps」的
   假结论。
2. **本机单进程有吞吐上限**：uvicorn 单 worker 在 Windows 上通常先于架构
   饱和，所以结论写成「运行时瓶颈」，不写成「平台容量」。
"""

from __future__ import annotations

import argparse
import json
import statistics
import threading
import time

import httpx


def read_token(path: str, name: str = "agent") -> str:
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.startswith(name + "="):
                return line.strip().split("=", 1)[1]
    raise SystemExit(f"令牌文件里没有 {name}")


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(q * len(ordered)))
    return ordered[index]


def run_level(concurrency: int, duration: float, fn) -> dict:
    latencies: list[float] = []
    ok = 0
    err = 0
    rejected: dict[int, int] = {}
    lock = threading.Lock()
    barrier = threading.Barrier(concurrency)
    deadline = time.time() + duration

    def worker(index: int):
        nonlocal ok, err
        client = httpx.Client(timeout=10.0, trust_env=False)
        barrier.wait(timeout=5)
        try:
            while time.time() < deadline:
                started = time.perf_counter()
                try:
                    status = fn(client, index)
                    elapsed = (time.perf_counter() - started) * 1000
                    with lock:
                        latencies.append(elapsed)
                        if 200 <= status < 300:
                            ok += 1
                        else:
                            rejected[status] = rejected.get(status, 0) + 1
                except Exception:  # noqa: BLE001
                    with lock:
                        err += 1
        finally:
            client.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(concurrency)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    total = ok + err
    return {
        "concurrency": concurrency,
        "requests": total,
        "rps": round(total / duration, 1),
        "p50": round(percentile(latencies, 0.50), 1),
        "p95": round(percentile(latencies, 0.95), 1),
        "p99": round(percentile(latencies, 0.99), 1),
        "errors": err,
        "rejected": rejected,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8080")
    parser.add_argument("--upstream", default="http://127.0.0.1:8099")
    parser.add_argument("--token-file", default="data/gantry.token")
    parser.add_argument("--duration", type=float, default=4.0)
    parser.add_argument("--concurrency", default="1,4,8,16")
    args = parser.parse_args()

    token = read_token(args.token_file)
    levels = [int(x) for x in args.concurrency.split(",")]
    headers = {"Authorization": f"Bearer {token}"}

    runs: list[str] = []
    with httpx.Client(base_url=args.base, timeout=10.0, trust_env=False) as client:
        for i in range(max(levels) * 2):
            resp = client.post("/api/runs", headers=headers,
                               json={"title": f"压测 {i}", "budget": 2000})
            resp.raise_for_status()
            runs.append(resp.json()["id"])
    print(f"预建 {len(runs)} 个运行，每个预算 2000 点")

    def direct(client: httpx.Client, index: int) -> int:
        return client.get(f"{args.upstream}/orders/O-1001").status_code

    def gateway(client: httpx.Client, index: int) -> int:
        run_id = runs[index % len(runs)]
        resp = client.post(f"{args.base}/api/runs/{run_id}/steps", headers=headers,
                           json={"tool": "orders.lookup", "input": {"order_id": "O-1001"}})
        return resp.status_code

    results = {"direct": [], "gateway": []}
    print("\n== 直连上游 ==")
    for level in levels[:3]:
        row = run_level(level, args.duration, direct)
        results["direct"].append(row)
        print(f"  并发 {level:2d}: {row['rps']:7.1f} rps  p50 {row['p50']:6.1f}ms  "
              f"p95 {row['p95']:7.1f}ms  非2xx {row['rejected']}")

    print("\n== 经 Gantry（策略 + 预算 + 幂等检查 + 上游调用）==")
    for level in levels:
        row = run_level(level, args.duration, gateway)
        results["gateway"].append(row)
        print(f"  并发 {level:2d}: {row['rps']:7.1f} rps  p50 {row['p50']:6.1f}ms  "
              f"p95 {row['p95']:7.1f}ms  p99 {row['p99']:7.1f}ms  非2xx {row['rejected']}")

    direct_p50 = statistics.median([r["p50"] for r in results["direct"]])
    gateway_p50 = statistics.median([r["p50"] for r in results["gateway"]])
    print(f"\n网关中位延迟：{gateway_p50:.1f}ms（直连 {direct_p50:.1f}ms，"
          f"增量 {gateway_p50 - direct_p50:.1f}ms）")

    with open("docs/bench.json", "w", encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=2)
    print("结果已写入 docs/bench.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
