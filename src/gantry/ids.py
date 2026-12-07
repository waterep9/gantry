"""时间有序的短 ID（Crockford base32）。

为什么不用 uuid4：控制台与审计里需要按时间排序的游标，字典序即时间序
可以直接用于 ``ORDER BY id``；为什么不用数据库自增：跨表引用（run / step /
approval / job）需要自带前缀，日志里一眼能分清对象类型。
"""

from __future__ import annotations

import secrets
import time

_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"  # 去掉 i l o u，避免人眼混淆


def _b32(value: int, width: int) -> str:
    chars = []
    for _ in range(width):
        chars.append(_ALPHABET[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def new_id(prefix: str) -> str:
    """48 位毫秒时间戳 + 40 位随机，共 11 字符。"""
    now_ms = int(time.time() * 1000)
    rand = secrets.randbits(40)
    return f"{prefix}_{_b32(now_ms, 10)}{_b32(rand, 8)}"


def now() -> float:
    return time.time()
