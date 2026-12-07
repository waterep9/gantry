"""按工具维度的熔断器（closed / open / half_open）。

为什么不复用 HTTP 客户端自带的连接池退避：工具调用的失败模式是**上游业务
整体不可用**（对端 5xx 持续），而不是单连接问题。按工具熔断的收益是
「失败快」：上游挂掉时后续步骤在 1ms 内返回 circuit_open，而不是每个都
等满 3 秒超时，把 agent 的整个预算与等待时间烧光。

半开只放一个探针，避免恢复瞬间被并发的重试打回原形。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class Breaker:
    name: str
    threshold: int = 4
    window_seconds: float = 30.0
    cooldown_seconds: float = 5.0
    max_cooldown_seconds: float = 60.0
    state: str = "closed"
    failures: list[float] = field(default_factory=list)
    opened_at: float = 0.0
    cooldown: float = 0.0
    probe_in_flight: bool = False
    trips: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        self.cooldown = self.cooldown_seconds

    def allow(self, now: float | None = None) -> tuple[bool, float]:
        now = now if now is not None else time.time()
        with self._lock:
            if self.state == "closed":
                return True, 0.0
            if self.state == "open":
                elapsed = now - self.opened_at
                if elapsed >= self.cooldown:
                    self.state = "half_open"
                    if self.probe_in_flight:
                        return False, 0.0
                    self.probe_in_flight = True
                    return True, 0.0
                return False, max(0.0, self.cooldown - elapsed)
            # half_open：已经有一个探针在飞，其余一律快速失败
            if self.probe_in_flight:
                return False, 0.0
            self.probe_in_flight = True
            return True, 0.0

    def on_success(self) -> None:
        with self._lock:
            self.state = "closed"
            self.failures.clear()
            self.probe_in_flight = False
            self.cooldown = self.cooldown_seconds

    def on_failure(self, now: float | None = None) -> None:
        now = now if now is not None else time.time()
        with self._lock:
            if self.state == "half_open":
                self.state = "open"
                self.opened_at = now
                self.probe_in_flight = False
                self.cooldown = min(self.max_cooldown_seconds, self.cooldown * 2)
                self.trips += 1
                return
            self.failures = [t for t in self.failures if now - t <= self.window_seconds]
            self.failures.append(now)
            if len(self.failures) >= self.threshold:
                self.state = "open"
                self.opened_at = now
                self.probe_in_flight = False
                self.trips += 1

    def snapshot(self) -> dict:
        with self._lock:
            return {"state": self.state, "trips": self.trips,
                    "failure_count": len(self.failures),
                    "cooldown_seconds": round(self.cooldown, 3)}


class BreakerRegistry:
    def __init__(self, threshold: int = 4, window: float = 30.0,
                 cooldown: float = 5.0, max_cooldown: float = 60.0,
                 clock: Callable[[], float] = time.time,
                 metrics=None):
        self.threshold = threshold
        self.window = window
        self.cooldown = cooldown
        self.max_cooldown = max_cooldown
        self.clock = clock
        self.metrics = metrics
        self._lock = threading.Lock()
        self._breakers: dict[str, Breaker] = {}

    def get(self, name: str) -> Breaker:
        with self._lock:
            breaker = self._breakers.get(name)
            if breaker is None:
                breaker = Breaker(
                    name=name, threshold=self.threshold, window_seconds=self.window,
                    cooldown_seconds=self.cooldown, max_cooldown_seconds=self.max_cooldown,
                )
                self._breakers[name] = breaker
            return breaker

    def allow(self, name: str) -> tuple[bool, float]:
        return self.get(name).allow(self.clock())

    def on_success(self, name: str) -> None:
        self.get(name).on_success()
        self._publish()

    def on_failure(self, name: str) -> None:
        self.get(name).on_failure(self.clock())
        self._publish()

    def _publish(self) -> None:
        if self.metrics is None:
            return
        for name, breaker in self._breakers.items():
            state = breaker.snapshot()["state"]
            self.metrics.gauge("gantry_breaker_state", {"closed": 0, "half_open": 1, "open": 2}[state],
                               {"tool": name})

    def snapshot(self) -> list[dict]:
        with self._lock:
            items = list(self._breakers.items())
        return [{"tool": name, **breaker.snapshot()} for name, breaker in sorted(items)]
