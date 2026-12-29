"""destructive 级 MCP 工具调用的人工审批（T1.3）。

状态机（审批单存在 `audit` 表里，`action = tool.approval` 的请求行 `status` 字段）：

    pending ──approve──▶ approved ──consume──▶ consumed
       │
       ├────reject─────▶ rejected
       └────过期────────▶ expired

- 请求行：`id = ap-*`，`actor` 为 MCP 调用主体（stdio 或 API Key 名），`target_id` 为工具名，
  `detail` 保存 principal / role / argsDigest / argsSummary / requestedAt / expiresAt、
  审批结果 decidedBy / decidedAt / reason 与消费时间 consumedAt；
- 决策行：`id = apd-*`，`action = tool.approval.decision`，`actor` 为管理员邮箱，
  `target_id` 为审批单 id，`status = approved | rejected`；
- 消费行：`id = apc-*`，`action = tool.approval.consumed`，`actor` 为调用主体，
  `target_id` 为审批单 id。

绑定与一次性：
- 审批绑定 `principal + tool + argsDigest`（参数去掉 `confirm` / `approval_id` 后的规范化 JSON）；
- 管理员审批通过后，仅原调用主体以同一工具、同一参数重新调用才会执行一次；
  可显式带 `approval_id`，也可直接重放同一调用（中间件自动找到已通过且未消费的审批单）；
- 消费与审批用条件 `UPDATE ... WHERE status = ...` 原子更新，并发重复审批/重复消费只有一个成功；
- 审批单默认有效期 30 分钟（`CAMPUS_MCP_APPROVAL_TTL` 秒，可用环境变量调整）。
- 审计 `argsSummary` 做敏感键脱敏与长度截断，不把密钥原文写进审计表。
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult

from . import audit, db, models, tool_risk

ACTION_REQUEST = "tool.approval"
ACTION_DECISION = "tool.approval.decision"
ACTION_CONSUMED = "tool.approval.consumed"
APPROVAL_ID_PREFIX = "ap-"
DEFAULT_TTL = 1800  # 30 分钟
STATUSES = ("pending", "approved", "rejected", "consumed", "expired")

class ApprovalNotFound(LookupError):
    """审批单不存在。"""


class ApprovalConflict(ValueError):
    """审批单状态不允许当前操作（重复处理、已过期等）。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def ttl_seconds() -> int:
    try:
        value = int(os.environ.get("CAMPUS_MCP_APPROVAL_TTL", str(DEFAULT_TTL)))
    except ValueError:
        value = DEFAULT_TTL
    return max(1, value)


def _is_expired(detail: Mapping[str, Any], now: datetime) -> bool:
    expires = db.parse_datetime(detail.get("expiresAt"))
    return expires is not None and now >= expires


def _record(row: models.AuditRecord) -> dict[str, Any]:
    detail = row.detail if isinstance(row.detail, dict) else {}
    summary = detail.get("argsSummary")
    return {
        "id": row.id,
        "at": db.iso_utc(row.at),
        "principal": str(detail.get("principal") or row.actor or ""),
        "role": str(detail.get("role") or ""),
        "tool": row.target_id,
        "risk": row.risk,
        "status": row.status,
        "argsDigest": str(detail.get("argsDigest") or ""),
        "argsSummary": summary if isinstance(summary, dict) else {},
        "requestedAt": str(detail.get("requestedAt") or db.iso_utc(row.at)),
        "expiresAt": str(detail.get("expiresAt") or ""),
        "decidedBy": detail.get("decidedBy") or None,
        "decidedAt": detail.get("decidedAt") or None,
        "reason": str(detail.get("reason") or ""),
        "consumedAt": detail.get("consumedAt") or None,
    }


def _get_row(session: Any, approval_id: str) -> models.AuditRecord | None:
    row = session.get(models.AuditRecord, approval_id)
    if row is None or row.action != ACTION_REQUEST:
        return None
    return row


def _decision_row(
    approval_id: str,
    admin: str,
    decision: str,
    reason: str,
    now: datetime,
    tool: str,
    principal: str,
) -> models.AuditRecord:
    return models.AuditRecord(
        id=f"apd-{uuid.uuid4().hex[:20]}",
        at=now,
        actor=admin,
        action=ACTION_DECISION,
        target_type="approval",
        target_id=approval_id,
        risk=tool_risk.DESTRUCTIVE,
        status=decision,
        detail={
            "approvalId": approval_id,
            "tool": tool,
            "principal": principal,
            "decision": decision,
            "reason": reason,
        },
    )


# ---------- 查询 ----------


def expire_stale() -> int:
    """把已过期的 pending / approved 审批单标为 expired，返回更新条数。"""
    now = _now()
    changed = 0
    with db.session_scope() as session:
        rows = session.scalars(
            select(models.AuditRecord).where(
                models.AuditRecord.action == ACTION_REQUEST,
                models.AuditRecord.status.in_(("pending", "approved")),
            )
        ).all()
        for row in rows:
            detail = dict(row.detail) if isinstance(row.detail, dict) else {}
            if _is_expired(detail, now):
                row.status = "expired"
                detail["expiredAt"] = db.iso_utc(now)
                row.detail = detail
                changed += 1
    return changed


def get_approval(approval_id: str) -> dict[str, Any] | None:
    aid = (approval_id or "").strip()
    if not aid:
        return None
    now = _now()
    with db.session_scope() as session:
        row = _get_row(session, aid)
        if row is None:
            return None
        if row.status in ("pending", "approved"):
            detail = dict(row.detail) if isinstance(row.detail, dict) else {}
            if _is_expired(detail, now):
                row.status = "expired"
                detail["expiredAt"] = db.iso_utc(now)
                row.detail = detail
        return _record(row)


def list_approvals(status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """最近审批单（按发起时间倒序）；可按状态过滤。"""
    if limit <= 0:
        return []
    expire_stale()
    stmt = select(models.AuditRecord).where(models.AuditRecord.action == ACTION_REQUEST)
    if status:
        stmt = stmt.where(models.AuditRecord.status == status)
    stmt = stmt.order_by(models.AuditRecord.at.desc()).limit(limit)
    with db.session_scope() as session:
        return [_record(row) for row in session.scalars(stmt).all()]


def find_open(tool: str, principal: str, arguments: Any) -> dict[str, Any] | None:
    """查找该主体、该工具、同参数下未过期的待审/已批未用审批单（最新的优先）。"""
    digest = audit.args_digest(arguments)
    now = _now()
    with db.session_scope() as session:
        rows = session.scalars(
            select(models.AuditRecord)
            .where(
                models.AuditRecord.action == ACTION_REQUEST,
                models.AuditRecord.actor == principal,
                models.AuditRecord.target_id == tool,
                models.AuditRecord.status.in_(("pending", "approved")),
            )
            .order_by(models.AuditRecord.at.desc())
        ).all()
        for row in rows:
            detail = dict(row.detail) if isinstance(row.detail, dict) else {}
            if detail.get("argsDigest") != digest:
                continue
            if _is_expired(detail, now):
                row.status = "expired"
                detail["expiredAt"] = db.iso_utc(now)
                row.detail = detail
                continue
            return _record(row)
    return None


# ---------- 发起与状态流转 ----------


def request_approval(tool: str, principal: str, role: str, arguments: Any) -> dict[str, Any]:
    """新建一条 pending 审批单并写入 audit 表，返回审批单字典。"""
    now = _now()
    expires = now + timedelta(seconds=ttl_seconds())
    approval_id = f"{APPROVAL_ID_PREFIX}{uuid.uuid4().hex[:20]}"
    detail = {
        "principal": principal,
        "role": role,
        "argsDigest": audit.args_digest(arguments),
        "argsSummary": audit.args_summary(arguments),
        "requestedAt": db.iso_utc(now),
        "expiresAt": db.iso_utc(expires),
        "decidedBy": None,
        "decidedAt": None,
        "reason": "",
        "consumedAt": None,
    }
    with db.session_scope() as session:
        session.add(
            models.AuditRecord(
                id=approval_id,
                at=now,
                actor=principal,
                action=ACTION_REQUEST,
                target_type="tool",
                target_id=tool,
                risk=tool_risk.DESTRUCTIVE,
                status="pending",
                detail=detail,
            )
        )
    return {
        "id": approval_id,
        "at": db.iso_utc(now),
        "principal": principal,
        "role": role,
        "tool": tool,
        "risk": tool_risk.DESTRUCTIVE,
        "status": "pending",
        **{k: v for k, v in detail.items() if k not in ("principal", "role")},
    }


def _decide(approval_id: str, admin: str, decision: str, reason: str = "") -> dict[str, Any]:
    if decision not in ("approved", "rejected"):
        raise ValueError("decision 只能是 approved / rejected")
    admin_email = (admin or "").strip().lower()
    if not admin_email:
        raise ValueError("审批人不能为空")
    aid = (approval_id or "").strip()
    clean_reason = (reason or "").strip()[:500]
    now = _now()
    conflict: str | None = None
    with db.session_scope() as session:
        row = _get_row(session, aid)
        if row is None:
            raise ApprovalNotFound(f"审批单 {aid} 不存在")
        tool = row.target_id
        principal = row.actor
        detail = dict(row.detail) if isinstance(row.detail, dict) else {}
        if row.status != "pending":
            conflict = f"审批单 {aid} 当前状态为 {row.status}，不能重复处理"
        elif _is_expired(detail, now):
            row.status = "expired"
            detail["expiredAt"] = db.iso_utc(now)
            row.detail = detail
            conflict = f"审批单 {aid} 已过期，不能审批"
        else:
            detail.update(
                {
                    "decidedBy": admin_email,
                    "decidedAt": db.iso_utc(now),
                    "reason": clean_reason,
                }
            )
            updated = session.execute(
                update(models.AuditRecord)
                .where(
                    models.AuditRecord.id == aid,
                    models.AuditRecord.action == ACTION_REQUEST,
                    models.AuditRecord.status == "pending",
                )
                .values(status=decision, detail=detail)
            )
            if cast(CursorResult[Any], updated).rowcount != 1:
                conflict = f"审批单 {aid} 已被其他管理员处理"
            else:
                session.add(
                    _decision_row(aid, admin_email, decision, clean_reason, now, tool, principal)
                )
    if conflict is not None:
        raise ApprovalConflict(conflict)
    record = get_approval(aid)
    if record is None:  # pragma: no cover - 刚写入的审批单不会消失
        raise ApprovalNotFound(f"审批单 {aid} 不存在")
    return record


def approve(approval_id: str, admin: str, reason: str = "") -> dict[str, Any]:
    """管理员审批通过：pending → approved；非 pending 或已过期抛 ApprovalConflict。"""
    return _decide(approval_id, admin, "approved", reason)


def reject(approval_id: str, admin: str, reason: str = "") -> dict[str, Any]:
    """管理员驳回：pending → rejected。"""
    return _decide(approval_id, admin, "rejected", reason)


# ---------- 中间件接入 ----------


def _approval_error(
    code: str,
    message: str,
    *,
    tool: str,
    role: str,
    approval_id: str | None = None,
    status: str | None = None,
    expires_at: str = "",
    reason: str = "",
) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    if approval_id:
        extra["approval_id"] = approval_id
    if status:
        extra["status"] = status
    if expires_at:
        extra["expires_at"] = expires_at
    if reason:
        extra["reason"] = reason
    return tool_risk.denial(
        code,
        message,
        tool=tool,
        risk=tool_risk.DESTRUCTIVE,
        role=role,
        **extra,
    )


def _required_payload(record: Mapping[str, Any]) -> dict[str, Any]:
    state = "已通过审批，请以相同参数重新调用" if record["status"] == "approved" else "等待管理员审批"
    return _approval_error(
        "approval_required",
        f"destructive 级工具 {record['tool']} 需要人工审批（审批单 {record['id']}，{state}）",
        tool=str(record["tool"]),
        role=str(record.get("role") or ""),
        approval_id=str(record["id"]),
        status=str(record["status"]),
        expires_at=str(record.get("expiresAt") or ""),
    )


def consume_approval(
    tool: str,
    principal: str,
    role: str,
    arguments: Any,
    *,
    approval_id: str,
) -> dict[str, Any] | None:
    """校验审批单并一次性消费：成功返回 None（允许执行），失败返回结构化拒绝载荷。"""
    aid = (approval_id or "").strip()
    now = _now()
    digest = audit.args_digest(arguments)
    with db.session_scope() as session:
        row = _get_row(session, aid)
        if row is None:
            return _approval_error(
                "approval_not_found", f"审批单 {aid} 不存在", tool=tool, role=role, approval_id=aid
            )
        detail = dict(row.detail) if isinstance(row.detail, dict) else {}
        status = row.status
        if status in ("pending", "approved") and _is_expired(detail, now):
            row.status = "expired"
            detail["expiredAt"] = db.iso_utc(now)
            row.detail = detail
            status = "expired"
        if status == "pending":
            return _approval_error(
                "approval_pending",
                f"审批单 {aid} 仍在等待管理员审批",
                tool=tool,
                role=role,
                approval_id=aid,
                status="pending",
                expires_at=str(detail.get("expiresAt") or ""),
            )
        if status == "rejected":
            reason = str(detail.get("reason") or "")
            message = f"审批单 {aid} 已被驳回" + (f"：{reason}" if reason else "")
            return _approval_error(
                "approval_rejected",
                message,
                tool=tool,
                role=role,
                approval_id=aid,
                status="rejected",
                reason=reason,
            )
        if status == "consumed":
            return _approval_error(
                "approval_used",
                f"审批单 {aid} 已使用，不能重复执行",
                tool=tool,
                role=role,
                approval_id=aid,
                status="consumed",
            )
        if status == "expired":
            return _approval_error(
                "approval_expired",
                f"审批单 {aid} 已过期，请重新发起调用申请审批",
                tool=tool,
                role=role,
                approval_id=aid,
                status="expired",
            )
        if status != "approved":
            return _approval_error(
                "approval_invalid",
                f"审批单 {aid} 状态异常（{status}）",
                tool=tool,
                role=role,
                approval_id=aid,
                status=status,
            )
        if row.target_id != tool or row.actor != principal or detail.get("argsDigest") != digest:
            return _approval_error(
                "approval_mismatch",
                "审批单与本次调用的工具、调用主体或参数不一致",
                tool=tool,
                role=role,
                approval_id=aid,
                status="approved",
            )
        consumed = dict(detail)
        consumed["consumedAt"] = db.iso_utc(now)
        updated = session.execute(
            update(models.AuditRecord)
            .where(
                models.AuditRecord.id == aid,
                models.AuditRecord.action == ACTION_REQUEST,
                models.AuditRecord.status == "approved",
            )
            .values(status="consumed", detail=consumed)
        )
        if cast(CursorResult[Any], updated).rowcount != 1:
            return _approval_error(
                "approval_used",
                f"审批单 {aid} 已被使用或状态已变化，请重新发起调用",
                tool=tool,
                role=role,
                approval_id=aid,
                status="consumed",
            )
        session.add(
            models.AuditRecord(
                id=f"apc-{uuid.uuid4().hex[:24]}",
                at=now,
                actor=principal,
                action=ACTION_CONSUMED,
                target_type="approval",
                target_id=aid,
                risk=tool_risk.DESTRUCTIVE,
                status="consumed",
                detail={
                    "approvalId": aid,
                    "tool": tool,
                    "principal": principal,
                    "role": role,
                },
            )
        )
    return None


def gate(
    tool: str, principal: str, role: str, arguments: Any
) -> dict[str, Any] | None:
    """destructive 工具调用的审批闸门：放行返回 None，否则返回结构化拒绝载荷。

    - 带 `approval_id`：按该审批单校验并消费；
    - 不带：找同主体/同工具/同参数未过期的 pending 或 approved 审批单——
      approved 直接消费并放行（管理员已批准这次完全相同的调用），
      pending 返回原审批单，找不到则新建 pending 审批单；
    - 任何未放行分支都不会进入下游工具函数。
    """
    raw_id = arguments.get("approval_id") if isinstance(arguments, Mapping) else None
    if raw_id not in (None, ""):
        if not isinstance(raw_id, str):
            return _approval_error(
                "approval_invalid", "approval_id 必须是非空字符串", tool=tool, role=role
            )
        return consume_approval(tool, principal, role, arguments, approval_id=raw_id.strip())

    existing = find_open(tool, principal, arguments)
    if existing is not None:
        if existing["status"] == "approved":
            return consume_approval(tool, principal, role, arguments, approval_id=existing["id"])
        return _required_payload(existing)
    record = request_approval(tool, principal, role, arguments)
    return _required_payload(record)
