"""测试夹具。

上游只起一次（session 级），每个用例前重置业务数据：这样既有真实 HTTP
开销，又不会让「上一个用例删掉了 O-1003」影响下一个用例。
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from gantry.app import build_deps, create_app
from gantry.config import Settings
from gantry.demo import seed
from gantry.demo_upstream import serve_in_thread


@pytest.fixture(scope="session")
def upstream():
    base, server, thread = serve_in_thread(0)
    yield base, server, server.config.app.state.demo
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def env(tmp_path, upstream):
    base, server, demo = upstream
    demo.reset()
    settings = replace(
        Settings.from_env(),
        data_dir=tmp_path,
        db_path=str(tmp_path / "gantry-test.db"),
        demo_base_url=base,
        worker_enabled=False,
        allowed_hosts=frozenset({"127.0.0.1", "localhost"}),
        backoff_base_ms=5,
        backoff_cap_ms=40,
        breaker_threshold=2,
        breaker_window_seconds=5.0,
        breaker_cooldown_seconds=0.3,
        breaker_max_cooldown_seconds=1.0,
        job_max_attempts=3,
        approval_ttl_seconds=60,
        key_burst=10000,
        key_refill_per_sec=10000,
    )
    deps = build_deps(settings)
    result = seed(deps.store, settings, deps.registry, deps.policy, deps.keys,
                  deps.audit, with_example=False, base_url=base)
    principals = {name: deps.keys.lookup(token) for name, token in result["tokens"].items()}
    ns = SimpleNamespace(settings=settings, deps=deps, tokens=result["tokens"],
                         principals=principals, demo=demo, base_url=base,
                         agent=principals["agent"], operator=principals["operator"],
                         finance=principals["finance"], admin=principals["admin"],
                         builder=principals["builder"])
    yield ns
    deps.jobs.stop()
    deps.executor.close()
    deps.store.close()


@pytest.fixture
def client(env):
    app = create_app(env.settings, env.deps)
    with TestClient(app) as test_client:
        yield test_client


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def wait_for(deps, step_id: str, timeout: float = 8.0) -> dict:
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        step = deps.runs.get_step(step_id, with_attempts=True)
        if step["status"] not in {"queued", "running"}:
            return step
        time.sleep(0.02)
    return deps.runs.get_step(step_id, with_attempts=True)
