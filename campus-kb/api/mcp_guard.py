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

风险分级与授权（T1.1，规则见 api/tool_risk.py）：
- 先鉴权、再限流，然后按调用主体角色检查工具风险级别；
- 未授权或缺少 `confirm=true` 确认标记时不进入下游工具，直接返回结构化 JSON 拒绝
  （CallToolResult，isError=true，`{"ok": false, "error": {"code": "forbidden" | "confirmation_required", ...}}`）；
- `tools/list` 按角色过滤：只返回该角色有权调用的工具（读/写/破坏级工具均带 `_meta.risk`）。

人工审批（T1.3，状态机见 api/approvals.py）：
- `destructive` 级工具通过角色与 confirm 校验后，还要过审批闸门：
  未带审批单时返回 `approval_required`（error 里带 approval_id / status / expires_at）；
- 管理员在 Web 端审批（`/api/admin/approvals`，仅 admin）；通过后原主体以同一工具、
  同一参数重新调用才会执行一次，必须显式带 `approval_id` 或直接重放同一调用；
- 拒绝 / 过期 / 已使用 / 参数或主体不匹配都返回对应 error code，不进入下游工具。

审计（T1.2，见 api/audit.py）：
- 每次 `tools/call`（成功、工具报错、被限流/权限/确认拦截）都往 `audit` 表写一条
  `tool.call` 记录，含调用主体、角色、工具、风险级、脱敏参数摘要、结果状态与耗时；
- 审计写入失败只记日志，不阻断工具调用。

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

from . import approvals, audit, tool_risk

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


def _filter_tools(result: Any, role: str) -> Any:
    """按角色过滤 tools/list 结果；不是列表结果时原样返回。"""
    if not isinstance(result, Mapping) or not isinstance(result.get("tools"), list):
        return result
    kept = []
    for item in result["tools"]:
        if isinstance(item, Mapping):
            name = str(item.get("name") or "")
        else:
            name = str(getattr(item, "name", "") or "")
        if tool_risk.role_allows(role, tool_risk.risk_of(name)):
            kept.append(item)
    filtered = dict(result)
    filtered["tools"] = kept
    return filtered


async def guard_middleware(ctx: Any, call_next: Any) -> Any:
    """MCPServer 中间件：鉴权 → tools/call 限流与风险授权 → tools/list 按角色过滤 → 下游。"""
    request = getattr(ctx, "request", None)
    headers = getattr(request, "headers", None) if request is not None else None
    if headers is not None:
        principal = authenticate(headers)
    else:
        principal = "stdio"

    method = getattr(ctx, "method", "")
    role = tool_risk.principal_role(principal)

    if method == "tools/call":
        params = getattr(ctx, "params", None) or {}
        tool = str(params.get("name") or "") if isinstance(params, Mapping) else ""
        arguments = params.get("arguments") if isinstance(params, Mapping) else None
        transport = "http" if headers is not None else "stdio"
        risk = tool_risk.risk_of(tool) if tool else ""
        started = time.perf_counter()

        def _ms() -> int:
            return int((time.perf_counter() - started) * 1000)

        try:
            check_rate_limit(principal, tool)
        except MCPError as exc:
            if tool:
                audit.record_call(
                    principal=principal,
                    role=role,
                    tool=tool,
                    risk=risk,
                    status=audit.STATUS_DENIED,
                    arguments=arguments,
                    duration_ms=_ms(),
                    code="rate_limited",
                    message=str(exc.message),
                    transport=transport,
                )
            raise
        if tool:
            denied = tool_risk.authorize(tool, role, arguments)
            if denied is not None:
                audit.record_denied(
                    principal=principal,
                    role=role,
                    tool=tool,
                    risk=risk,
                    arguments=arguments,
                    payload=denied,
                    duration_ms=_ms(),
                    transport=transport,
                )
                return tool_risk.denial_result(denied)
            if risk == tool_risk.DESTRUCTIVE:
                blocked = approvals.gate(tool, principal, role, arguments)
                if blocked is not None:
                    audit.record_denied(
                        principal=principal,
                        role=role,
                        tool=tool,
                        risk=risk,
                        arguments=arguments,
                        payload=blocked,
                        duration_ms=_ms(),
                        transport=transport,
                    )
                    return tool_risk.denial_result(blocked)
        try:
            result = await call_next(ctx)
        except Exception as exc:
            if tool:
                audit.record_call(
                    principal=principal,
                    role=role,
                    tool=tool,
                    risk=risk,
                    status=audit.STATUS_ERROR,
                    arguments=arguments,
                    duration_ms=_ms(),
                    code="exception",
                    message=str(exc),
                    transport=transport,
                )
            raise
        if tool:
            audit.record_result(
                principal=principal,
                role=role,
                tool=tool,
                risk=risk,
                arguments=arguments,
                result=result,
                duration_ms=_ms(),
                transport=transport,
            )
        return result
    elif method == "tools/list":
        return _filter_tools(await call_next(ctx), role)
    return await call_next(ctx)
