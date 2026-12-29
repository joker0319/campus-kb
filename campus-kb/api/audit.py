"""MCP 工具调用审计（T1.2）。

每次 `tools/call` 无论成功、失败还是被策略拦截，都往 `audit` 表写一条 `action = tool.call`
的记录（与 T1.3 的审批记录 `tool.approval*` 同表，按 action 区分）：

- 调用者：`actor` 为调用主体（HTTP API Key 名 / stdio），`detail.role` 为当时角色；
- 目标：`target_id` 为工具名，`risk` 为工具风险级（read / write / destructive）；
- 结果：`status` 取 `ok`（工具正常返回）/ `error`（工具返回错误或抛异常）/ `denied`
  （被限流、权限、确认或审批拦截）；
- 参数：`detail.argsDigest` 为规范化参数摘要（SHA-256，剔除 confirm / approval_id），
  `detail.argsSummary` 为脱敏后的参数摘要（敏感键打码为 `***`、字符串截断、限制嵌套规模，
  不把密钥原文写进审计表）；审批模块复用这里的 `args_digest` / `args_summary`；
- 耗时：`detail.durationMs` 为从进入 `tools/call` 处理到返回的毫秒数；
- 拒绝原因：`detail.code` / `detail.message` 对应结构化拒绝里的 error.code / message。

审计写入失败不阻断工具调用（`record_call` 吞掉异常并记日志）；管理查询走
`GET /api/admin/audit`（仅 admin）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select

from . import db, models

logger = logging.getLogger(__name__)

ACTION_TOOL_CALL = "tool.call"

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_DENIED = "denied"
_STATUSES = (STATUS_OK, STATUS_ERROR, STATUS_DENIED)

_MAX_MESSAGE = 300

_SENSITIVE_KEY_PARTS = (
    "secret",
    "token",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
)
_MAX_STR = 200
_MAX_LIST = 20


def _clean_arguments(arguments: Any) -> dict[str, Any]:
    """参与摘要/绑定计算的参数：剔除确认与审批标记。"""
    if not isinstance(arguments, Mapping):
        return {}
    return {str(k): v for k, v in arguments.items() if k not in ("confirm", "approval_id")}


def args_digest(arguments: Any) -> str:
    """参数摘要（SHA-256，规范化 JSON；confirm / approval_id 不参与）。"""
    raw = json.dumps(
        _clean_arguments(arguments),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_sensitive(key: str) -> bool:
    lowered = key.strip().lower()
    return any(part in lowered for part in _SENSITIVE_KEY_PARTS)


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return value if len(value) <= _MAX_STR else value[:_MAX_STR] + "…"
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 50:
                break
            key = str(k)
            out[key] = "***" if _is_sensitive(key) else _redact_value(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact_value(v) for v in list(value)[:_MAX_LIST]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:_MAX_STR]


def args_summary(arguments: Any) -> dict[str, Any]:
    """审计用参数摘要：敏感键打码，字符串截断，限制嵌套规模。"""
    out: dict[str, Any] = {}
    for idx, (k, v) in enumerate(_clean_arguments(arguments).items()):
        if idx >= 30:
            break
        key = str(k)
        out[key] = "***" if _is_sensitive(key) else _redact_value(v)
    return out


def _short(value: Any, limit: int = _MAX_MESSAGE) -> str:
    text = str(value or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "…"


def _result_parts(result: Any) -> tuple[bool, str, str]:
    """从工具返回结果里提取 (是否错误, 错误码, 错误信息)。

    兼容 dict 形状（`{"content": [...], "isError": true}`）与 SDK 的 CallToolResult 对象。
    """
    is_error = False
    if isinstance(result, Mapping):
        is_error = bool(result.get("isError") or result.get("is_error"))
        content = result.get("content")
    else:
        is_error = bool(getattr(result, "isError", False) or getattr(result, "is_error", False))
        content = getattr(result, "content", None)
    if not is_error or not content:
        return is_error, "", ""
    text = ""
    try:
        first = content[0] if isinstance(content, (list, tuple)) and content else content
        if isinstance(first, Mapping):
            text = str(first.get("text") or "")
        else:
            text = str(getattr(first, "text", "") or "")
    except Exception:  # noqa: BLE001 - 解析失败不影响主流程
        text = ""
    if not text:
        return is_error, "", ""
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return is_error, "", _short(text)
    if isinstance(payload, Mapping):
        err = payload.get("error")
        if isinstance(err, Mapping):
            return is_error, str(err.get("code") or ""), _short(err.get("message") or "")
        if isinstance(err, str):
            return is_error, err, _short(payload.get("message") or "")
        return is_error, "", _short(payload.get("message") or text)
    return is_error, "", _short(text)


def record_call(
    *,
    principal: str,
    role: str,
    tool: str,
    risk: str,
    status: str,
    arguments: Any = None,
    duration_ms: int = 0,
    code: str = "",
    message: str = "",
    transport: str = "",
    approval_id: str | None = None,
) -> None:
    """写一条工具调用审计；失败只记日志，不向上抛异常。"""
    try:
        now = datetime.now(timezone.utc)
        detail: dict[str, Any] = {
            "role": role,
            "transport": transport,
            "argsDigest": args_digest(arguments),
            "argsSummary": args_summary(arguments),
            "durationMs": max(0, int(duration_ms)),
        }
        if code:
            detail["code"] = _short(code, 80)
        if message:
            detail["message"] = _short(message)
        if approval_id:
            detail["approvalId"] = _short(approval_id, 40)
        row = models.AuditRecord(
            id=f"ev-{uuid.uuid4().hex[:24]}",
            at=now,
            actor=(principal or "").strip().lower()[:254],
            action=ACTION_TOOL_CALL,
            target_type="tool",
            target_id=tool[:80],
            risk=risk,
            status=status if status in _STATUSES else STATUS_ERROR,
            detail=detail,
        )
        with db.session_scope() as session:
            session.add(row)
    except Exception:  # noqa: BLE001 - 审计失败不阻断工具调用
        logger.warning("写入工具调用审计失败：tool=%s principal=%s", tool, principal, exc_info=True)


def record_denied(
    *,
    principal: str,
    role: str,
    tool: str,
    risk: str,
    arguments: Any,
    payload: Mapping[str, Any],
    duration_ms: int = 0,
    transport: str = "",
) -> None:
    """记录一次被拒绝的工具调用；payload 为结构化拒绝载荷（含 error.code / message）。"""
    err = payload.get("error") if isinstance(payload, Mapping) else None
    err = err if isinstance(err, Mapping) else {}
    raw_aid = arguments.get("approval_id") if isinstance(arguments, Mapping) else None
    approval_id = raw_aid if isinstance(raw_aid, str) and raw_aid.strip() else None
    if not approval_id and isinstance(err.get("approval_id"), str):
        approval_id = err["approval_id"]
    record_call(
        principal=principal,
        role=role,
        tool=tool,
        risk=risk,
        status=STATUS_DENIED,
        arguments=arguments,
        duration_ms=duration_ms,
        code=str(err.get("code") or ""),
        message=str(err.get("message") or ""),
        transport=transport,
        approval_id=approval_id,
    )


def record_result(
    *,
    principal: str,
    role: str,
    tool: str,
    risk: str,
    arguments: Any,
    result: Any,
    duration_ms: int = 0,
    transport: str = "",
) -> None:
    """按工具返回结果记录 ok / error。"""
    is_error, code, message = _result_parts(result)
    raw_aid = arguments.get("approval_id") if isinstance(arguments, Mapping) else None
    approval_id = raw_aid if isinstance(raw_aid, str) and raw_aid.strip() else None
    record_call(
        principal=principal,
        role=role,
        tool=tool,
        risk=risk,
        status=STATUS_ERROR if is_error else STATUS_OK,
        arguments=arguments,
        duration_ms=duration_ms,
        code=code,
        message=message,
        transport=transport,
        approval_id=approval_id,
    )


def _event(row: models.AuditRecord) -> dict[str, Any]:
    return {
        "id": row.id,
        "at": db.iso_utc(row.at),
        "actor": row.actor,
        "action": row.action,
        "targetType": row.target_type,
        "targetId": row.target_id,
        "risk": row.risk,
        "status": row.status,
        "detail": row.detail if isinstance(row.detail, dict) else {},
    }


def list_events(
    *,
    action: str | None = None,
    status: str | None = None,
    actor: str | None = None,
    tool: str | None = None,
    risk: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[int, list[dict[str, Any]]]:
    """分页查询审计事件（按时间倒序）；返回 (总数, 当前页)。"""
    if limit <= 0:
        return 0, []
    conds = []
    if action:
        conds.append(models.AuditRecord.action == action.strip())
    if status:
        conds.append(models.AuditRecord.status == status.strip())
    if actor:
        conds.append(models.AuditRecord.actor.contains(actor.strip().lower()))
    if tool:
        conds.append(models.AuditRecord.target_id.contains(tool.strip()))
    if risk:
        conds.append(models.AuditRecord.risk == risk.strip())
    with db.session_scope() as session:
        count_stmt = select(func.count()).select_from(models.AuditRecord)
        stmt = select(models.AuditRecord)
        for cond in conds:
            count_stmt = count_stmt.where(cond)
            stmt = stmt.where(cond)
        total = int(session.scalar(count_stmt) or 0)
        rows = session.scalars(
            stmt.order_by(models.AuditRecord.at.desc(), models.AuditRecord.id.desc())
            .offset(max(0, offset))
            .limit(limit)
        ).all()
        return total, [_event(row) for row in rows]
