"""关系库 ORM 表定义（SQLAlchemy 2.x）。

九张表对应平台元数据：
- `users`    登录用户与角色（角色校验在 T0.4 接入）
- `sessions` 对话记忆（替代 `data/sessions/<sessionId>.json`）
- `drafts`   用户草稿箱（替代 `data/drafts/<email 哈希>.json`）
- `traces`   流水线运行追踪（替代 `data/traces/<runId>.json`）
- `runs`     多 Agent 运行日志（替代 `data/runs/<runId>.jsonl`）
- `jobs`     批量成稿任务（替代 `data/jobs/<jobId>.json`）
- `finals`   最终版成稿（替代 `data/finals/<id>.json`）
- `feedback` 成稿反馈（替代 `data/feedback.jsonl`）
- `audit`    工具调用/审批审计（T1.2/T1.3 使用）

字段约定：摘要/列表接口常读的字段单独成列并建索引，完整记录原文保留在
`payload`（或 `meta/events/summary`）JSON 列里，导入导出可无损对回 JSON。
`owner` 归属邮箱列：T0.5 起业务落盘记录自带 owner，导入脚本会回填到这里；业务读写切到关系库后可直接用它做归属过滤（无主为历史数据）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    email: Mapped[str] = mapped_column(String(254), primary_key=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="editor")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ChatSession(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str | None] = mapped_column(String(254), nullable=True, index=True)
    turns: Mapped[list[dict[str, str]]] = mapped_column(JSON, nullable=False, default=list)
    brief: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, index=True
    )


class Draft(Base):
    __tablename__ = "drafts"

    # 用户草稿箱的 owner 是邮箱哈希（旧数据无法反查邮箱），故用通用 owner_key
    owner_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    topic: Mapped[str] = mapped_column(Text, nullable=False, default="")
    result: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class Trace(Base):
    __tablename__ = "traces"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, index=True)
    topic: Mapped[str] = mapped_column(Text, nullable=False, default="")
    platform: Mapped[str] = mapped_column(String(20), nullable=False, default="wechat")
    style: Mapped[str] = mapped_column(String(40), nullable=False, default="auto")
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    step_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_ms: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    owner: Mapped[str | None] = mapped_column(String(254), nullable=True, index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class RunLog(Base):
    __tablename__ = "runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    question: Mapped[str] = mapped_column(Text, nullable=False, default="")
    runtime: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    model: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    started_at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, index=True)
    finished_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    event_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    owner: Mapped[str | None] = mapped_column(String(254), nullable=True, index=True)
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    events: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default="article")
    skill: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    platform: Mapped[str] = mapped_column(String(20), nullable=False, default="wechat")
    style: Mapped[str] = mapped_column(String(40), nullable=False, default="auto")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    owner: Mapped[str | None] = mapped_column(String(254), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class Final(Base):
    __tablename__ = "finals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, index=True
    )
    topic: Mapped[str] = mapped_column(Text, nullable=False, default="")
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    platform: Mapped[str] = mapped_column(String(20), nullable=False, default="wechat")
    style: Mapped[str] = mapped_column(String(40), nullable=False, default="auto")
    mode: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    owner: Mapped[str | None] = mapped_column(String(254), nullable=True, index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class Feedback(Base):
    __tablename__ = "feedback"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, index=True
    )
    rating: Mapped[str] = mapped_column(String(8), nullable=False, index=True)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    platform: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    style: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    mode: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    session_id: Mapped[str] = mapped_column(String(64), nullable=False, default="", index=True)
    instruction: Mapped[str] = mapped_column(Text, nullable=False, default="")
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    owner: Mapped[str | None] = mapped_column(String(254), nullable=True, index=True)


class AuditRecord(Base):
    __tablename__ = "audit"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, index=True
    )
    actor: Mapped[str] = mapped_column(String(254), nullable=False, default="", index=True)
    action: Mapped[str] = mapped_column(String(80), nullable=False, default="", index=True)
    target_type: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    target_id: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    risk: Mapped[str] = mapped_column(String(16), nullable=False, default="read")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ok")
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
