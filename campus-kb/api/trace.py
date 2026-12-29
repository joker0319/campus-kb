"""运行追踪（Run / Step Trace）：记录一次成稿流水线里每一步发生了什么。

- 一次运行 = 关系库 `traces` 表一行（`run_id` 主键，摘要列 + `payload` 完整记录）
- 每个 step 只记元信息（标签、摘要、耗时），不落模型原文；
- runId 只允许 [A-Za-z0-9_-]{1,64}；每次 step/finish 以事务 upsert 当前记录，
  进程中途崩溃也留得下已有步骤。

接口层通过 RunRecorder 采集，格式独立于编排方式：以后换黑板/多 Agent，
数据模型不用重做。
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError

from . import db, models

RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_STEPS = 64


def _check_run_id(run_id: str) -> str:
    if not RUN_ID_RE.fullmatch(run_id or ""):
        raise ValueError("runId 只能包含字母、数字、下划线和连字符（1-64 位）")
    return run_id


def _now_ms() -> int:
    return int(time.time() * 1000)


def new_run_id() -> str:
    return f"tr-{_now_ms()}-{os.urandom(2).hex()}"


def _owner_visible(row_owner: str | None, owner: str | None) -> bool:
    if owner is None:
        return True
    return row_owner is None or row_owner == owner.strip().lower()


def load_run(run_id: str, owner: str | None = None) -> dict[str, Any] | None:
    """读取一次运行记录；不存在/不属于 `owner` 时返回 None。

    `owner=None` 不做归属过滤（admin 或内部调用）；无主历史记录对登录用户可见，
    保证升级前的旧数据还能查。
    """
    _check_run_id(run_id)
    with db.session_scope() as session:
        row = session.get(models.Trace, run_id)
        if row is None or not isinstance(row.payload, dict) or not row.payload.get("runId"):
            return None
        if not _owner_visible(row.owner, owner):
            return None
        payload = dict(row.payload)
        if row.owner:
            payload["owner"] = row.owner
        return payload


def save_run(record: dict[str, Any]) -> dict[str, Any]:
    """事务 upsert 一次运行记录；返回落库后的记录。"""
    run_id = str(record.get("runId") or "")
    _check_run_id(run_id)
    payload = dict(record)
    payload.setdefault("updatedAt", datetime.now(timezone.utc).isoformat())
    owner = db.normalize_owner(payload.get("owner"))
    if owner:
        payload["owner"] = owner
    else:
        payload.pop("owner", None)
    steps = payload.get("steps") or []
    updated_at = db.parse_datetime(payload.get("updatedAt")) or datetime.now(timezone.utc)
    with db.session_scope() as session:
        row = session.get(models.Trace, run_id)
        if row is None:
            row = models.Trace(run_id=run_id)
            session.add(row)
        row.at = int(payload.get("at") or 0)
        row.topic = str(payload.get("topic") or "")
        row.platform = str(payload.get("platform") or "wechat")
        row.style = str(payload.get("style") or "auto")
        row.ok = bool(payload.get("ok"))
        error = payload.get("error")
        row.error = None if error is None else str(error)
        row.step_count = len(steps) if isinstance(steps, list) else 0
        row.total_ms = int(payload.get("totalMs") or 0)
        row.owner = owner
        row.payload = payload
        row.updated_at = updated_at
    return payload


def list_runs(limit: int = 20, owner: str | None = None) -> list[dict[str, Any]]:
    """列出最近的运行（摘要，按时间倒序）；`owner` 非空时只返回该用户与无主记录。"""
    if limit <= 0:
        return []
    stmt = select(models.Trace)
    if owner is not None:
        norm = owner.strip().lower()
        stmt = stmt.where(or_(models.Trace.owner.is_(None), models.Trace.owner == norm))
    stmt = stmt.order_by(models.Trace.at.desc()).limit(limit)
    with db.session_scope() as session:
        rows = session.scalars(stmt).all()
        items: list[dict[str, Any]] = []
        for row in rows:
            payload = dict(row.payload or {}) if isinstance(row.payload, dict) else {}
            if not payload.get("runId"):
                continue
            if row.owner:
                payload["owner"] = row.owner
            items.append(summarize(payload))
        return items


def summarize(record: dict[str, Any]) -> dict[str, Any]:
    """运行摘要：列表页用，不返回完整 steps。"""
    steps = record.get("steps") or []
    return {
        "runId": record.get("runId"),
        "at": record.get("at") or 0,
        "topic": record.get("topic") or "",
        "platform": record.get("platform") or "wechat",
        "style": record.get("style") or "auto",
        "ok": bool(record.get("ok")),
        "error": record.get("error"),
        "stepCount": len(steps) if isinstance(steps, list) else 0,
        "totalMs": record.get("totalMs") or 0,
        "finalCounts": record.get("finalCounts"),
    }


class RunRecorder:
    """一次运行的记录器：每次 step/完成都落库，中途崩溃也留得下已有步骤。"""

    def __init__(
        self,
        *,
        topic: str,
        platform: str,
        style: str,
        auto_revise: bool = True,
        owner: str = "",
    ) -> None:
        self.run_id = new_run_id()
        self._started = _now_ms()
        self.record: dict[str, Any] = {
            "runId": self.run_id,
            "at": self._started,
            "topic": topic,
            "platform": platform,
            "style": style,
            "autoRevise": auto_revise,
            "steps": [],
            "ok": False,
            "error": None,
        }
        if owner:
            self.record["owner"] = owner
        self._last_ms = self._started
        self._persist()

    def step(self, step: dict[str, Any]) -> dict[str, Any]:
        """追加一个步骤：只保留可展示的元信息（id/label/detail），不带大对象。"""
        now = _now_ms()
        entry = {
            "id": str(step.get("id") or ""),
            "label": str(step.get("label") or ""),
            "detail": str(step.get("detail") or ""),
            "at": now - self._started,
            "ms": now - self._last_ms,
        }
        self._last_ms = now
        steps = self.record["steps"]
        if len(steps) < MAX_STEPS:
            steps.append(entry)
        self._persist()
        return entry

    def finish(self, result: dict[str, Any] | None = None) -> dict[str, Any]:
        """标记运行成功并补最终计数 / 修订轮次。"""
        self.record["ok"] = True
        self.record["error"] = None
        self.record["totalMs"] = _now_ms() - self._started
        if result:
            pipeline = result.get("pipeline") or {}
            if pipeline.get("revisions") is not None:
                self.record["revisions"] = len(pipeline.get("revisions") or [])
            if pipeline.get("finalCounts") is not None:
                self.record["finalCounts"] = pipeline.get("finalCounts")
            board = pipeline.get("board")
            if isinstance(board, dict):
                # 只留黑板的任务/事件快照，不落产物内容（体积与隐私）
                self.record["board"] = {
                    "tasks": board.get("tasks") or [],
                    "events": board.get("events") or [],
                    "artifactNames": board.get("artifactNames") or [],
                }
        self._persist()
        return self.record

    def fail(self, message: str) -> dict[str, Any]:
        """标记运行失败并记录错误信息。"""
        self.record["ok"] = False
        self.record["error"] = message or "运行失败"
        self.record["totalMs"] = _now_ms() - self._started
        self._persist()
        return self.record

    def _persist(self) -> None:
        try:
            save_run(self.record)
        except (OSError, ValueError, SQLAlchemyError):
            # 落库失败不能拖垮成稿主流程
            pass
