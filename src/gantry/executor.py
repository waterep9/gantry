"""连接器执行器：把工具契约编译成一次受控的 HTTP 调用。

这一层是平台的「危险面」，因此每一个决定都是显式的：

- **出站校验**在发布期与执行期各做一次（``netguard``），settings 收紧后旧工具
  也不会绕过；
- **不跟随重定向**：白名单可以被 302 绕过，3xx 一律记为失败；
- **响应体上限**按字节流式截断，而不是 ``resp.read()`` 之后再判断 ——
  否则一个 500MB 响应先把进程内存打爆；
- **超时/连接错误/5xx** 计入熔断；**4xx** 不计入（那是调用方契约错误，
  不是上游故障）；**429** 单独处理（限流是背压信号，不是故障）；
- 重试只对 ``retry_safe`` 或只读工具发生；写工具默认单次执行，避免重复副作用。
"""

from __future__ import annotations

import json
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from . import netguard
from .breaker import BreakerRegistry
from .config import Settings
from .errors import TemplateError
from .registry import ToolRef
from .security import TokenBucket
from .templating import Context, render

ERROR_CODES_RETRYABLE = {"timeout", "connection", "upstream_5xx", "rate_limited"}


@dataclass
class Attempt:
    attempt: int
    status: str            # ok / error
    http_status: int | None = None
    latency_ms: float = 0.0
    error_code: str | None = None
    error: str | None = None


@dataclass
class CallResult:
    ok: bool
    output: Any = None
    http_status: int | None = None
    latency_ms: float = 0.0
    error_code: str | None = None
    error: str | None = None
    attempts: list[Attempt] = field(default_factory=list)
    retryable: bool = False
    circuit_open: bool = False
    retry_after: float = 0.0

    @property
    def attempt_count(self) -> int:
        return len(self.attempts)


class HttpExecutor:
    def __init__(self, settings: Settings, breakers: BreakerRegistry, metrics=None):
        self.settings = settings
        self.breakers = breakers
        self.metrics = metrics
        # trust_env=False：避免容器/CI 里的 HTTP_PROXY 把出站请求改道，
        # 也避免代理环境让白名单校验形同虚设（curl 走代理时目标主机是代理）
        self._client = httpx.Client(
            timeout=settings.default_timeout_ms / 1000.0,
            follow_redirects=False,
            trust_env=False,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
        )
        # 工具级令牌桶：契约里声明的 rate_limit 必须在执行层真正生效，
        # 否则「限流」只是文档里的一句话。
        self._limiters: dict[str, TokenBucket] = {}
        self._limiter_lock = threading.Lock()

    def _limiter_for(self, ref: ToolRef) -> TokenBucket:
        key = f"{ref.name}@v{ref.version}"
        with self._limiter_lock:
            bucket = self._limiters.get(key)
            if bucket is None:
                rate = ref.spec.get("rate_limit") or {}
                bucket = TokenBucket(float(rate.get("burst", 20)),
                                     float(rate.get("per_sec", 10.0)))
                self._limiters[key] = bucket
            return bucket

    def close(self) -> None:
        self._client.close()

    # ---------------- 构建请求 ----------------

    def build(self, ref: ToolRef, run: dict, step: dict,
              secrets: dict[str, str]) -> tuple[str, str, dict, dict, bytes | None]:
        spec = ref.spec
        connector = spec["connector"]
        ctx = Context(input_=step["input"], run=run, step=step,
                      tool={"name": ref.name, "version": ref.version,
                            "side_effect": ref.side_effect},
                      secrets=secrets)
        url = netguard.check_url(str(render(connector["url"], ctx)), self.settings)
        params = render(connector.get("query") or {}, ctx)
        headers = {str(k): str(v) for k, v in (connector.get("headers") or {}).items()}
        headers = {k: render(v, ctx) for k, v in headers.items()}
        headers.setdefault("User-Agent", "gantry/0.1")
        headers.setdefault("X-Gantry-Tool", f"{ref.name}@v{ref.version}")
        headers.setdefault("X-Gantry-Run", run["id"])
        headers.setdefault("X-Gantry-Step", step["id"])
        if step.get("trace_id"):
            headers.setdefault("X-Gantry-Trace", step["trace_id"])

        body_mode = connector.get("body_mode", "json")
        content: bytes | None = None
        body = connector.get("body")
        if body_mode == "json":
            payload = render(body if body is not None else {}, ctx)
            if isinstance(payload, dict):
                # 可选参数渲染成 null 时直接不出现在请求体里，避免下游把
                # {"quantity": null} 当成「显式置空」
                payload = {k: v for k, v in payload.items() if v is not None}
            content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers.setdefault("Content-Type", "application/json; charset=utf-8")
        elif body_mode == "form":
            payload = render(body or {}, ctx)
            pairs = []
            for key, value in payload.items():
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False)
                pairs.append((str(key), "" if value is None else str(value)))
            content = httpx.QueryParams(pairs).encode() if hasattr(httpx.QueryParams, "encode") \
                else _urlencode(pairs).encode()
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif body_mode == "raw":
            rendered = render(str(body or ""), ctx)
            content = str(rendered).encode("utf-8")
            headers.setdefault("Content-Type", "text/plain; charset=utf-8")

        if step.get("idempotency_key") and connector["method"] != "GET":
            headers.setdefault("Idempotency-Key", str(step["idempotency_key"]))
        return connector["method"], url, headers, params, content

    # ---------------- 执行 ----------------

    def execute(self, ref: ToolRef, run: dict, step: dict,
                secrets: dict[str, str], max_attempts: int | None = None) -> CallResult:
        spec = ref.spec
        connector = spec["connector"]
        breaker_key = f"{ref.name}@v{ref.version}"
        allowed = bool(spec.get("retry_safe")) or spec["side_effect"] == "read"
        attempts_allowed = max(1, int(max_attempts or spec["max_attempts"]))
        if not allowed:
            attempts_allowed = 1

        try:
            method, url, headers, params, content = self.build(ref, run, step, secrets)
        except TemplateError as exc:
            return CallResult(ok=False, error_code="template_error", error=exc.message,
                              attempts=[Attempt(1, "error", error_code="template_error",
                                                error=exc.message)])
        except Exception as exc:  # 出站校验失败等
            return CallResult(ok=False, error_code="target_rejected", error=str(exc),
                              attempts=[Attempt(1, "error", error_code="target_rejected",
                                                error=str(exc))])

        timeout = connector["timeout_ms"] / 1000.0
        max_bytes = int(connector["max_response_bytes"])
        success_status = set(connector["success_status"])
        result = CallResult(ok=False)
        started = time.perf_counter()

        for attempt_no in range(1, attempts_allowed + 1):
            limiter = self._limiter_for(ref)
            rate_ok, wait = limiter.allow("tool")
            if not rate_ok:
                if self.metrics is not None:
                    self.metrics.inc("gantry_tool_rate_limited_total", {"tool": ref.name})
                result.attempts.append(Attempt(attempt_no, "error", error_code="tool_rate_limited",
                                               error=f"工具级限流，{wait:.2f}s 后可重试"))
                result.error_code = "tool_rate_limited"
                result.error = f"工具 {ref.name} 触发限流，{wait:.2f}s 后可重试"
                result.retryable = True
                result.retry_after = wait
                result.latency_ms = round((time.perf_counter() - started) * 1000, 3)
                return result

            ok, retry_after = self.breakers.allow(breaker_key)
            if not ok:
                waited_ms = (time.perf_counter() - started) * 1000
                result.circuit_open = True
                result.retry_after = retry_after
                result.error_code = "circuit_open"
                result.error = f"工具 {ref.name} 熔断中，{retry_after:.1f}s 后重试"
                result.latency_ms = round(waited_ms, 3)
                # 熔断是「可恢复的暂不可用」：异步步骤应该被重排到冷却结束，
                # 而不是直接判死。同步调用则由调用方看到 503 + Retry-After。
                result.retryable = True
                return result

            attempt_started = time.perf_counter()
            try:
                with self._client.stream(method, url, params=params or None,
                                         headers=headers, content=content,
                                         timeout=timeout) as response:
                    status = response.status_code
                    raw = bytearray()
                    oversized = False
                    for chunk in response.iter_bytes():
                        raw.extend(chunk)
                        if len(raw) > max_bytes:
                            oversized = True
                            break
                    latency = round((time.perf_counter() - attempt_started) * 1000, 3)
                    if oversized:
                        self.breakers.on_success(breaker_key)  # 上游是通的，不算故障
                        result.attempts.append(Attempt(attempt_no, "error", status, latency,
                                                       "response_too_large",
                                                       f"响应超过 {max_bytes} 字节上限"))
                        result.error_code = "response_too_large"
                        result.error = f"响应超过 {max_bytes} 字节上限"
                        result.http_status = status
                        result.latency_ms = latency
                        return result
                    text = bytes(raw)
                    headers_map = {k.lower(): v for k, v in response.headers.items()}
            except httpx.TimeoutException:
                latency = round((time.perf_counter() - attempt_started) * 1000, 3)
                self.breakers.on_failure(breaker_key)
                result.attempts.append(Attempt(attempt_no, "error", None, latency,
                                               "timeout", f"上游超时（>{timeout * 1000:.0f}ms）"))
                result.error_code, result.error = "timeout", "上游超时"
                result.latency_ms = round((time.perf_counter() - started) * 1000, 3)
                result.retryable = True
                if attempt_no < attempts_allowed:
                    self._sleep(attempt_no)
                    continue
                return result
            except httpx.HTTPError as exc:
                latency = round((time.perf_counter() - attempt_started) * 1000, 3)
                self.breakers.on_failure(breaker_key)
                result.attempts.append(Attempt(attempt_no, "error", None, latency,
                                               "connection", str(exc)))
                result.error_code, result.error = "connection", f"连接失败：{exc}"
                result.latency_ms = round((time.perf_counter() - started) * 1000, 3)
                result.retryable = True
                if attempt_no < attempts_allowed:
                    self._sleep(attempt_no)
                    continue
                return result

            # ---- 响应分类 ----
            if 300 <= status < 400:
                self.breakers.on_success(breaker_key)
                result.attempts.append(Attempt(attempt_no, "error", status, latency,
                                               "unexpected_redirect", "上游返回重定向"))
                result.error_code = "unexpected_redirect"
                result.error = f"上游返回 {status} 重定向；出于 SSRF 防护不跟随"
                result.http_status, result.latency_ms = status, latency
                return result

            if status in success_status:
                self.breakers.on_success(breaker_key)
                parsed, parse_error = _parse_body(text, headers_map)
                if parse_error:
                    result.attempts.append(Attempt(attempt_no, "error", status, latency,
                                                   "invalid_body", parse_error))
                    result.error_code, result.error = "invalid_body", parse_error
                    result.http_status, result.latency_ms = status, latency
                    return result
                try:
                    output = _map_output(connector.get("response_map") or {}, parsed,
                                         status, headers_map)
                except KeyError as exc:
                    result.attempts.append(Attempt(attempt_no, "error", status, latency,
                                                   "response_map_failed", str(exc)))
                    result.error_code = "response_map_failed"
                    result.error = f"response_map 取值失败：{exc}"
                    result.http_status, result.latency_ms = status, latency
                    return result
                result.ok = True
                result.output = output
                result.http_status = status
                result.attempts.append(Attempt(attempt_no, "ok", status, latency))
                result.latency_ms = round((time.perf_counter() - started) * 1000, 3)
                return result

            if status == 429:
                retry_after = _retry_after(headers_map)
                result.attempts.append(Attempt(attempt_no, "error", status, latency,
                                               "rate_limited", "上游限流"))
                result.error_code = "rate_limited"
                result.error = "上游返回 429（限流）"
                result.http_status, result.latency_ms = status, latency
                result.retryable = True
                result.retry_after = retry_after
                if attempt_no < attempts_allowed:
                    self._sleep(attempt_no, retry_after)
                    continue
                return result

            if 500 <= status < 600:
                self.breakers.on_failure(breaker_key)
                result.attempts.append(Attempt(attempt_no, "error", status, latency,
                                               "upstream_5xx", f"上游 {status}"))
                result.error_code = "upstream_5xx"
                result.error = f"上游错误 {status}"
                result.http_status, result.latency_ms = status, latency
                result.retryable = True
                if attempt_no < attempts_allowed:
                    self._sleep(attempt_no, _retry_after(headers_map))
                    continue
                return result

            # 其余 4xx：契约/权限问题，重试无意义，也不计入熔断
            self.breakers.on_success(breaker_key)
            result.attempts.append(Attempt(attempt_no, "error", status, latency,
                                           "upstream_4xx", f"上游 {status}"))
            result.error_code = "upstream_4xx"
            result.error = f"上游拒绝请求 {status}：{text[:300].decode('utf-8', 'replace')}"
            result.http_status, result.latency_ms = status, latency
            return result

        return result

    def _sleep(self, attempt_no: int, retry_after: float = 0.0) -> None:
        base = self.settings.backoff_base_ms / 1000.0
        delay = min(self.settings.backoff_cap_ms / 1000.0, base * (2 ** (attempt_no - 1)))
        delay += random.uniform(0, base / 2)
        if retry_after:
            delay = max(delay, min(retry_after, 2.0))
        time.sleep(delay)


def _urlencode(pairs: list[tuple[str, str]]) -> str:
    from urllib.parse import urlencode
    return urlencode(pairs)


def _retry_after(headers: dict[str, str]) -> float:
    raw = headers.get("retry-after")
    if not raw:
        return 0.0
    try:
        return max(0.0, min(float(raw), 60.0))
    except ValueError:
        return 0.0


def _parse_body(raw: bytes, headers: dict[str, str]) -> tuple[Any, str | None]:
    if not raw:
        return {}, None
    content_type = headers.get("content-type", "")
    try:
        if "json" in content_type or raw[:1] in (b"{", b"["):
            return json.loads(raw.decode("utf-8")), None
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"响应不是合法 JSON：{exc}"
    return {"text": raw[:4096].decode("utf-8", "replace")}, None


def _pick(root: Any, path: str) -> Any:
    current = root
    for part in path.split("."):
        if isinstance(current, dict):
            if part not in current:
                raise KeyError(path)
            current = current[part]
        else:
            raise KeyError(path)
    return current


def _map_output(mapping: dict[str, str], body: Any, status: int,
                headers: dict[str, str]) -> Any:
    if not mapping:
        if isinstance(body, dict):
            return body
        if isinstance(body, list):
            return {"items": body}
        return {"body": body}
    frame = {"body": body, "status": status, "headers": headers}
    output = {}
    for key, path in mapping.items():
        head, _, rest = path.partition(".")
        if head not in frame:
            raise KeyError(path)
        output[key] = frame[head] if not rest else _pick(frame[head], rest)
    return output
