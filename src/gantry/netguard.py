"""出站目标校验（SSRF 闸门）。

工具定义里的 URL 是**用户可控的外部输入**，而执行器跑在控制面进程里。
默认只允许白名单主机，且：
- 只接受 http/https，拒绝 file:// gopher:// 这类协议；
- 拒绝带 userinfo 的 URL（``http://a@b`` 这类绕过白名单的经典手法）；
- 拒绝跟随重定向（3xx 视为失败），否则白名单可以被 302 绕过；
- 白名单支持 ``*.example.com`` 后缀形式，但只匹配整段后缀，不做子串匹配。

剩余风险与取舍：不做 DNS 解析后的私网判定（每次调用都要解析会让 p99
不可控），依赖「白名单主机本身受控」这个前提。这条边界写在 README 的
安全一节里，而不是假装不存在。
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from .config import Settings
from .errors import Forbidden, Unprocessable

ALLOWED_SCHEMES = {"http", "https"}


class TargetRejected(Forbidden):
    code = "target_rejected"


def _host_allowed(host: str, allowlist: frozenset[str]) -> bool:
    host = host.lower().rstrip(".")
    for entry in allowlist:
        if entry == host:
            return True
        if entry.startswith("*.") and host.endswith(entry[1:]) and host != entry[2:]:
            return True
    return False


def check_url(url: str, settings: Settings) -> str:
    """校验并返回规范化后的 URL；不合法直接抛异常。"""
    if not isinstance(url, str) or not url.strip():
        raise Unprocessable("连接器 URL 不能为空", details={"field": "connector.url"})
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise TargetRejected(f"只允许 http/https，收到 {parts.scheme or '(空)'}")
    if parts.username or parts.password:
        raise TargetRejected("URL 不允许携带 userinfo")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise TargetRejected("URL 缺少主机名")
    try:
        parts.port
    except ValueError as exc:
        raise Unprocessable(f"URL 端口非法：{exc}") from exc
    if not _host_allowed(host, settings.allowed_hosts):
        raise TargetRejected(
            f"主机 {host} 不在出站白名单内（当前：{sorted(settings.allowed_hosts)}）",
            details={"host": host, "allowed_hosts": sorted(settings.allowed_hosts)},
        )
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local
                           or ip.is_reserved or ip.is_multicast):
        # 只有在白名单里逐字列出才允许（本机 demo 属于这种显式信任）
        if host not in settings.allowed_hosts:
            raise TargetRejected(f"不允许访问内网地址 {host}")
    return url.strip()


def describe(settings: Settings) -> dict:
    return {
        "allowed_schemes": sorted(ALLOWED_SCHEMES),
        "allowed_hosts": sorted(settings.allowed_hosts),
        "follow_redirects": False,
        "userinfo_allowed": False,
    }
