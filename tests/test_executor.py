"""执行器：分类、重试、熔断、响应上限、出站校验。"""

from __future__ import annotations

import time

import pytest

from helpers import tool_spec


def mk_tool(env, name, side_effect="read", **over):
    registry = env.deps.registry
    spec = tool_spec(env.base_url, side_effect=side_effect, **over)
    registry.create(name, name, "测试工具", "测试", "tester", spec, "tester")
    ref = registry.publish(name, 1, "tester")
    assert ref["head_version"] == 1
    return registry.resolve(name, 1)


def run_ctx(input_value=None, **step_over):
    step = {"id": "stp_test", "input": input_value or {"value": "hello"},
            "idempotency_key": None, "trace_id": "trc_test", **step_over}
    return {"id": "run_test", "owner": "tester"}, step


def test_success_and_response_map(env):
    ref = mk_tool(env, "t.echo")
    run, step = run_ctx()
    result = env.deps.executor.execute(ref, run, step, {})
    assert result.ok
    assert result.http_status == 200
    assert result.output["echo"]["value"] == "hello"
    assert result.attempt_count == 1


def test_upstream_4xx_not_retried(env):
    ref = mk_tool(env, "t.order", connector={"url": f"{env.base_url}/orders/{{{{input.order_id}}}}",
                                             "method": "GET", "body_mode": "none",
                                             "body": None, "response_map": {}},
                  input_schema={"type": "object", "properties": {"order_id": {"type": "string"}},
                                "required": ["order_id"], "additionalProperties": False})
    run, step = run_ctx({"order_id": "O-9999"})
    result = env.deps.executor.execute(ref, run, step, {})
    assert not result.ok
    assert result.error_code == "upstream_4xx"
    assert result.attempt_count == 1


def test_5xx_then_success_retries(env):
    env.demo.set_fault("/reports/echo", "error_500", 1)
    ref = mk_tool(env, "t.retry", max_attempts=3)
    run, step = run_ctx()
    result = env.deps.executor.execute(ref, run, step, {})
    assert result.ok
    assert result.attempt_count == 2
    assert result.attempts[0].error_code == "upstream_5xx"


def test_persistent_5xx_opens_breaker_midcall(env):
    env.demo.set_fault("/reports/echo", "error_500", 10)
    ref = mk_tool(env, "t.dead", max_attempts=3)
    run, step = run_ctx()
    result = env.deps.executor.execute(ref, run, step, {})
    assert not result.ok
    assert result.circuit_open
    assert result.error_code == "circuit_open"
    state = {b["tool"]: b for b in env.deps.breakers.snapshot()}
    assert state["t.dead@v1"]["state"] == "open"


def test_breaker_fast_fails_and_half_open_recovers(env):
    env.demo.set_fault("/reports/echo", "error_500", 2)
    ref = mk_tool(env, "t.breaker", max_attempts=1)
    run, step = run_ctx()
    env.deps.executor.execute(ref, run, step, {})
    env.deps.executor.execute(ref, run, step, {})
    started = time.perf_counter()
    fast = env.deps.executor.execute(ref, run, step, {})
    elapsed = (time.perf_counter() - started) * 1000
    assert fast.circuit_open and elapsed < 100   # 不再打上游

    time.sleep(0.35)  # 冷却 0.3s
    recovered = env.deps.executor.execute(ref, run, step, {})
    assert recovered.ok
    assert {b["tool"]: b for b in env.deps.breakers.snapshot()}["t.breaker@v1"]["state"] == "closed"


def test_timeout_is_retried(env):
    env.demo.set_fault("/reports/echo", "timeout", 5)
    ref = mk_tool(env, "t.slow", max_attempts=2, connector={"timeout_ms": 200})
    run, step = run_ctx()
    result = env.deps.executor.execute(ref, run, step, {})
    assert not result.ok
    assert result.error_code == "timeout"
    assert result.attempt_count == 2


def test_rate_limited_retries(env):
    env.demo.set_fault("/reports/echo", "rate_limit", 1)
    ref = mk_tool(env, "t.ratelimit", max_attempts=2)
    run, step = run_ctx()
    result = env.deps.executor.execute(ref, run, step, {})
    assert result.ok
    assert result.attempts[0].error_code == "rate_limited"


def test_response_size_cap(env):
    env.demo.set_fault("/reports/echo", "huge", 1)
    ref = mk_tool(env, "t.huge", max_attempts=1, connector={"max_response_bytes": 4096})
    run, step = run_ctx()
    result = env.deps.executor.execute(ref, run, step, {})
    assert not result.ok
    assert result.error_code == "response_too_large"


def test_redirect_not_followed(env):
    env.demo.set_fault("/reports/echo", "redirect", 1)
    ref = mk_tool(env, "t.redirect", max_attempts=1)
    run, step = run_ctx()
    result = env.deps.executor.execute(ref, run, step, {})
    assert not result.ok
    assert result.error_code == "unexpected_redirect"


def test_response_map_missing_path(env):
    env.demo.set_fault("/reports/echo", "bad_json", 1)
    ref = mk_tool(env, "t.badmap", max_attempts=1)
    run, step = run_ctx()
    result = env.deps.executor.execute(ref, run, step, {})
    assert not result.ok
    assert result.error_code == "response_map_failed"


def test_template_error_surfaces_before_network(env):
    ref = mk_tool(env, "t.template", connector={"body": {"x": "{{input.nope}}"}})
    run, step = run_ctx()
    result = env.deps.executor.execute(ref, run, step, {})
    assert not result.ok
    assert result.error_code == "template_error"
    assert env.demo.calls.get("/reports/echo", 0) == 0


def test_write_tool_not_retried_even_with_max_attempts(env):
    env.demo.set_fault("/reports/echo", "error_500", 5)
    ref = mk_tool(env, "t.write", side_effect="write", max_attempts=3,
                  retry_safe=False)
    run, step = run_ctx()
    result = env.deps.executor.execute(ref, run, step, {})
    assert not result.ok
    assert result.attempt_count == 1


def test_userinfo_in_url_rejected_at_publish(env):
    with pytest.raises(Exception):
        mk_tool(env, "t.ssrf", connector={"url": "http://user:pass@127.0.0.1/reports/echo"})


def test_private_ip_not_allowlisted_rejected(env):
    with pytest.raises(Exception):
        mk_tool(env, "t.ssrf2", connector={"url": "http://10.0.0.1/reports/echo"})


def test_idempotency_key_header_passed(env):
    ref = mk_tool(env, "t.idem", side_effect="write", retry_safe=False,
                  connector={"response_map": {"idem": "body.headers.idempotency-key"}})
    run, step = run_ctx(idempotency_key="k-123")
    result = env.deps.executor.execute(ref, run, step, {})
    assert result.ok
    assert result.output["idem"] == "k-123"


def test_tool_rate_limit_enforced(env):
    ref = mk_tool(env, "t.ratelimit2", max_attempts=1,
                  rate_limit={"burst": 1, "per_sec": 0.001})
    run, step = run_ctx()
    first = env.deps.executor.execute(ref, run, step, {})
    second = env.deps.executor.execute(ref, run, step, {})
    assert first.ok
    assert not second.ok and second.error_code == "tool_rate_limited"
    assert env.demo.calls.get("/reports/echo", 0) == 1
