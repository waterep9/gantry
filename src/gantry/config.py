"""运行期配置。

所有配置都有安全的默认值，`GANTRY_*` 环境变量可覆盖。默认只允许访问
本机地址（demo 上游），这是对 SSRF 的第一道闸门：没有显式加白的主机，
连接器根本不会被派发出去。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.environ.get(f"GANTRY_{name}", default)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(f"GANTRY_{name}")
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(f"GANTRY_{name}")
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(f"GANTRY_{name}")
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _split(raw: str) -> frozenset[str]:
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    db_path: str
    # 网络安全
    allowed_hosts: frozenset[str] = field(default_factory=lambda: frozenset({"127.0.0.1", "localhost"}))
    allow_private_hosts: bool = False
    # 连接器
    default_timeout_ms: int = 3000
    max_response_bytes: int = 256 * 1024
    max_request_bytes: int = 256 * 1024
    # 后台作业
    worker_enabled: bool = True
    worker_poll_ms: int = 40
    job_lease_seconds: float = 20.0
    job_max_attempts: int = 4
    backoff_base_ms: int = 120
    backoff_cap_ms: int = 8000
    # 审批
    approval_ttl_seconds: int = 900
    # 预算
    default_budget: int = 100
    max_budget: int = 5000
    # 熔断
    breaker_threshold: int = 4
    breaker_window_seconds: float = 30.0
    breaker_cooldown_seconds: float = 5.0
    breaker_max_cooldown_seconds: float = 60.0
    # 限流
    key_burst: float = 60.0
    key_refill_per_sec: float = 30.0
    # demo
    demo_base_url: str = "http://127.0.0.1:8099"

    @classmethod
    def from_env(cls) -> "Settings":
        data_dir = Path(_env("DATA_DIR", "data"))
        db = _env("DB_PATH", str(data_dir / "gantry.db"))
        hosts_raw = _env("ALLOWED_HOSTS", "127.0.0.1,localhost")
        return cls(
            data_dir=data_dir,
            db_path=db,
            allowed_hosts=_split(hosts_raw),
            allow_private_hosts=_env_bool("ALLOW_PRIVATE_HOSTS", False),
            default_timeout_ms=_env_int("DEFAULT_TIMEOUT_MS", 3000),
            max_response_bytes=_env_int("MAX_RESPONSE_BYTES", 256 * 1024),
            max_request_bytes=_env_int("MAX_REQUEST_BYTES", 256 * 1024),
            worker_enabled=_env_bool("WORKER_ENABLED", True),
            worker_poll_ms=_env_int("WORKER_POLL_MS", 40),
            job_lease_seconds=_env_float("JOB_LEASE_SECONDS", 20.0),
            job_max_attempts=_env_int("JOB_MAX_ATTEMPTS", 4),
            backoff_base_ms=_env_int("BACKOFF_BASE_MS", 120),
            backoff_cap_ms=_env_int("BACKOFF_CAP_MS", 8000),
            approval_ttl_seconds=_env_int("APPROVAL_TTL_SECONDS", 900),
            default_budget=_env_int("DEFAULT_BUDGET", 100),
            max_budget=_env_int("MAX_BUDGET", 5000),
            breaker_threshold=_env_int("BREAKER_THRESHOLD", 4),
            breaker_window_seconds=_env_float("BREAKER_WINDOW_SECONDS", 30.0),
            breaker_cooldown_seconds=_env_float("BREAKER_COOLDOWN_SECONDS", 5.0),
            breaker_max_cooldown_seconds=_env_float("BREAKER_MAX_COOLDOWN_SECONDS", 60.0),
            key_burst=_env_float("KEY_BURST", 60.0),
            key_refill_per_sec=_env_float("KEY_REFILL_PER_SEC", 30.0),
            demo_base_url=_env("DEMO_BASE_URL", "http://127.0.0.1:8099").rstrip("/"),
        )
