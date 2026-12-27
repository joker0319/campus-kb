"""MCP 服务鉴权与限流中间件。

鉴权（仅 HTTP 传输）：
- 密钥来自环境变量 `CAMPUS_MCP_API_KEYS`（可多个客户端，逗号分隔 `name:key`）
  或单密钥 `CAMPUS_MCP_API_KEY`（客户端名固定为 default）；
- 请求头支持 `X-API-Key: <key>` 与 `Authorization: Bearer <key>`；
- 未配置任何密钥时拒绝所有 HTTP 请求（fail closed），不做「默认放行」；
- 密钥比较用 `hmac.compare_digest`，避免时序侧信道；
- stdio 是本机受信任通道（由客户端直接拉起进程），不要求 API Key，主体记为 stdio。

限流（所有传输）：
- 按调用主体（HTTP 为 API Key 名，stdio 为 stdio）统计 `tools/call` 次数；
- 滑动窗口，默认每个窗口 60 次 / 60 秒，可用 `CAMPUS_MCP_RATE_LIMIT` 与
  `CAMPUS_MCP_RATE_WINDOW` 调整；超限抛 MCPError(-32029) 并提示重试等待时间；
- 只拦 `tools/call`，initialize / list_tools 等握手与发现请求不占额度。

错误码：鉴权失败 -32001，限流 -32029（JSON-RPC Server error 区间）。
"""

from __future__ import annotations

import hmac
import os
import threading
import time
from collections import deque
from typing import Any, Mapping

from mcp.shared.exceptions import MCPError

UNAUTHORIZED = -32001
RATE_LIMITED = -32029

_DEFAULT_LIMIT = 60
_DEFAULT_WINDOW = 60.0

_lock = threading.Lock()
_hits: dict[str, deque[float]] = {}


def configured_keys() -> dict[str, str]:
    """读取已配置的 API Key（客户端名 → 密钥）。未配置返回空字典。"""
    out: dict[str, str] = {}
    raw = os.environ.get("CAMPUS_MCP_API_KEYS", "").strip()
    if raw:
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            if ":" in part:
                name, key = part.split(":", 1)
            else:
                name, key = "default", part
            name = name.strip() or "default"
            key = key.strip()
            if key:
                out[name] = key
    single = os.environ.get("CAMPUS_MCP_API_KEY", "").strip()
    if single and not out:
        out["default"] = single
    return out


def _extract_token(headers: Mapping[str, Any] | None) -> str:
    if not headers:
        return ""
    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    token = lowered.get("x-api-key", "").strip()
    if token:
        return token
    auth = lowered.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def authenticate(headers: Mapping[str, Any] | None) -> str:
    """校验 HTTP 请求头并返回调用主体名；失败抛 MCPError(-32001)。"""
    keys = configured_keys()
    if not keys:
        raise MCPError(
            UNAUTHORIZED,
            "MCP HTTP 服务未配置 CAMPUS_MCP_API_KEY / CAMPUS_MCP_API_KEYS，已拒绝请求",
        )
    token = _extract_token(headers)
    if not token:
        raise MCPError(UNAUTHORIZED, "缺少 API Key：请传 X-API-Key 或 Authorization: Bearer <key>")
    for name, key in keys.items():
        if hmac.compare_digest(token.encode("utf-8"), key.encode("utf-8")):
            return name
    raise MCPError(UNAUTHORIZED, "API Key 无效")


def _limit() -> int:
    try:
        value = int(os.environ.get("CAMPUS_MCP_RATE_LIMIT", str(_DEFAULT_LIMIT)))
    except ValueError:
        value = _DEFAULT_LIMIT
    return max(1, value)


def _window() -> float:
    try:
        value = float(os.environ.get("CAMPUS_MCP_RATE_WINDOW", str(_DEFAULT_WINDOW)))
    except ValueError:
        value = _DEFAULT_WINDOW
    return max(0.1, value)


def check_rate_limit(principal: str, tool: str = "") -> None:
    """滑动窗口限流：按调用主体统计 tools/call 次数，超限抛 MCPError(-32029)。"""
    limit = _limit()
    window = _window()
    now = time.monotonic()
    with _lock:
        bucket = _hits.setdefault(principal, deque())
        cutoff = now - window
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            oldest = bucket[0]
            retry_after = max(0.0, window - (now - oldest))
            target = f"工具 {tool} " if tool else ""
            raise MCPError(
                RATE_LIMITED,
                f"触发限流：{principal} 调用{target}超过 {limit} 次/{window:g}s，请 {retry_after:.1f}s 后重试",
            )
        bucket.append(now)


def rate_usage(principal: str) -> dict[str, Any]:
    """当前窗口余额（测试/诊断用）。"""
    window = _window()
    limit = _limit()
    now = time.monotonic()
    with _lock:
        bucket = _hits.get(principal) or deque()
        cutoff = now - window
        used = sum(1 for ts in bucket if ts > cutoff)
    return {"limit": limit, "window": window, "used": used, "remaining": max(0, limit - used)}


def reset_rate_limits() -> None:
    """清空限流计数（测试用）。"""
    with _lock:
        _hits.clear()


async def guard_middleware(ctx: Any, call_next: Any) -> Any:
    """MCPServer 中间件：HTTP 先鉴权，再对 tools/call 做限流，最后交给下游处理器。"""
    request = getattr(ctx, "request", None)
    headers = getattr(request, "headers", None) if request is not None else None
    if headers is not None:
        principal = authenticate(headers)
    else:
        principal = "stdio"

    if getattr(ctx, "method", "") == "tools/call":
        params = getattr(ctx, "params", None) or {}
        tool = str(params.get("name") or "") if isinstance(params, Mapping) else ""
        check_rate_limit(principal, tool)
    return await call_next(ctx)
