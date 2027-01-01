"""关系库 ORM 表定义（SQLAlchemy 2.x）。

十张表对应平台业务元数据（业务读写已全部切到关系库，`data/` 旧 JSON 只作迁移来源）：
- `users`         登录用户与角色
- `sessions`      对话记忆（替代 `data/sessions/<sessionId>.json`）
- `session_drafts` 跨轮续稿草稿（替代 `data/drafts/<sessionId>.json`）
- `drafts`        用户草稿箱（替代 `data/drafts/<email 哈希>.json`，owner 列存邮箱）
- `traces`        流水线运行追踪（替代 `data/traces/<runId>.json`）
- `runs`          多 Agent 运行日志（替代 `data/runs/<runId>.jsonl`）
- `jobs`          批量成稿任务（替代 `data/jobs/<jobId>.json`，含幂等键与入队耗时）
- `finals`        最终版成稿（替代 `data/finals/<id>.json`）
- `feedback`      成稿反馈（替代 `data/feedback.jsonl`）
- `audit`         工具调用/审批审计（T1.2/T1.3 使用）

字段约定：摘要/列表接口常读的字段单独成列并建索引，完整记录原文保留在
`payload`（或 `meta/events/summary`）JSON 列里，导入导出可无损对回 JSON。
`owner` 归属邮箱列统一存归一化小写；无主历史数据为 NULL。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Float, Index, Integer, String, Text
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
    title: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    search_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    turns: Mapped[list[dict[str, str]]] = mapped_column(JSON, nullable=False, default=list)
    brief: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, index=True
    )


class SessionDraft(Base):
    """跨轮续稿草稿：一个会话一份最近草稿（不做用户草稿箱的 5 篇限制）。"""

    __tablename__ = "session_drafts"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str | None] = mapped_column(String(254), nullable=True, index=True)
    topic: Mapped[str] = mapped_column(Text, nullable=False, default="")
    style: Mapped[str] = mapped_column(String(40), nullable=False, default="auto")
    platform: Mapped[str] = mapped_column(String(20), nullable=False, default="wechat")
    result: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    saved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class Draft(Base):
    __tablename__ = "drafts"

    # 用户草稿箱的 owner_key 是邮箱哈希（兼容旧数据）；owner 列另存归一化邮箱
    owner_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    at: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    topic: Mapped[str] = mapped_column(Text, nullable=False, default="")
    result: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    owner: Mapped[str | None] = mapped_column(String(254), nullable=True, index=True)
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
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    idempotency_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enqueue_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)

    __table_args__ = (Index("ix_jobs_idempotency_key", "idempotency_key", unique=True),)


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
