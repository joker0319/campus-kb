"""接口级滑动窗口限流（进程内）。

按 bucket + 客户端标识（通常是 IP）统计窗口内命中次数，窗口与上限用环境变量配置，
格式 `次数/秒`：
- CAMPUS_RATE_LIMIT_AUTH_CODE   发送登录验证码（默认 5/60）
- CAMPUS_RATE_LIMIT_AUTH_VERIFY 登录校验（默认 10/60）

超限由接口层转 429 并返回 Retry-After。单实例进程内计数；多实例部署时每个实例独立计数。
客户端标识优先取内网反代（nginx）写入的 X-Real-IP，直连或不可信来源取对端地址，
不读取可被客户端伪造的 X-Forwarded-For 首跳。
"""

from __future__ import annotations

import ipaddress
import math
import os
import threading
import time
from collections import deque
from typing import Any

_DEFAULT_RULES: dict[str, tuple[str, str]] = {
    "auth_code": ("CAMPUS_RATE_LIMIT_AUTH_CODE", "5/60"),
    "auth_verify": ("CAMPUS_RATE_LIMIT_AUTH_VERIFY", "10/60"),
}

_lock = threading.Lock()
_hits: dict[tuple[str, str], deque[float]] = {}


def parse_rule(raw: str, default: tuple[int, float]) -> tuple[int, float]:
    """解析 `次数/秒` 配置；非法回落到默认值。"""
    try:
        count_s, window_s = (raw or "").strip().split("/", 1)
        count = int(count_s)
        window = float(window_s)
    except ValueError:
        return default
    if count < 1 or window <= 0:
        return default
    return count, window


def _rule(bucket: str) -> tuple[int, float]:
    env_name, default_raw = _DEFAULT_RULES.get(bucket, ("", "60/60"))
    default = parse_rule(default_raw, (60, 60.0))
    if not env_name:
        return default
    return parse_rule(os.environ.get(env_name, ""), default)


def hit(bucket: str, key: str) -> float | None:
    """记一次命中；允许返回 None，超限返回建议等待秒数（向上取整，至少 1）。"""
    limit, window = _rule(bucket)
    now = time.monotonic()
    with _lock:
        bucket_hits = _hits.setdefault((bucket, key), deque())
        cutoff = now - window
        while bucket_hits and bucket_hits[0] <= cutoff:
            bucket_hits.popleft()
        if len(bucket_hits) >= limit:
            retry_after = max(0.0, window - (now - bucket_hits[0]))
            return float(max(1, math.ceil(retry_after)))
        bucket_hits.append(now)
    return None


def usage(bucket: str, key: str) -> dict[str, float]:
    """当前窗口用量（诊断/测试用）。"""
    limit, window = _rule(bucket)
    now = time.monotonic()
    with _lock:
        bucket_hits = _hits.get((bucket, key)) or deque()
        used = sum(1 for ts in bucket_hits if ts > now - window)
    return {"limit": limit, "window": window, "used": used, "remaining": max(0, limit - used)}


def reset() -> None:
    """清空计数（测试用）。"""
    with _lock:
        _hits.clear()


def _is_internal(host: str) -> bool:
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_private


def client_ip(request: Any) -> str:
    """取限流用的客户端标识：内网反代转发时取 X-Real-IP，否则取对端地址。"""
    peer = request.client.host if getattr(request, "client", None) else "unknown"
    if _is_internal(peer):
        headers = getattr(request, "headers", None) or {}
        forwarded = str(headers.get("x-real-ip") or "").strip()
        if forwarded:
            return forwarded
    return peer
