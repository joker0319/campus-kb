"""多 Agent 运行日志（关系库 `runs` 表）与指标聚合。

一次运行 = `runs` 表一行（`run_id` 主键）：

- `meta`：runId、提问（截断并脱敏）、运行时、默认模型、参与 Agent、预算与轮次上限、owner；
- `events`：任务板事件数组（seq/at/round/type/actor/taskId/...），事件发生时追加；
- `summary`：是否采纳、轮次、预算、token、各 Agent 用量、耗时、意图、错误。

设计取舍：
- 事件增量写同一行（每次 append_event 一个事务），进程中途崩溃也留得下已发生的事件；
- 只记元信息与用量，不落模型原文/最终回答，控制体积与隐私；写库前统一 PII 脱敏，
  `owner` 归属列单独保存原值（权限标识，供归属过滤）；
- 落库失败静默跳过，观测不能拖垮主流程；
- runId 只允许 `[A-Za-z0-9_-]{1,64}`，非法直接抛 ValueError。
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError

from . import db, models, privacy

RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_QUESTION_CHARS = 500


def _check_run_id(run_id: str) -> str:
    if not RUN_ID_RE.fullmatch(run_id or ""):
        raise ValueError("runId 只能包含字母、数字、下划线和连字符（1-64 位）")
    return run_id


def _now_ms() -> int:
    return int(time.time() * 1000)


def _clean_record(record: dict[str, Any], owner: str | None) -> dict[str, Any]:
    """PII 脱敏并去掉内部 record 标记；owner 列单独保留原值。"""
    clean = privacy.sanitize_obj(record)
    if not isinstance(clean, dict):
        clean = {}
    clean.pop("record", None)
    if owner:
        clean["owner"] = owner
    return clean


def start_run(
    run_id: str,
    *,
    question: str,
    runtime: str,
    model: str,
    agents: list[dict[str, Any]] | None = None,
    budget: int | None = None,
    max_rounds: int | None = None,
    owner: str = "",
) -> None:
    """写入一次运行的头部记录；`owner` 为发起者邮箱（用于归属过滤）。"""
    _check_run_id(run_id)
    owner_norm = db.normalize_owner(owner)
    raw: dict[str, Any] = {
        "record": "run",
        "runId": run_id,
        "at": _now_ms(),
        "startedAt": datetime.now(timezone.utc).isoformat(),
        "question": privacy.sanitize_text(str(question or ""))[:MAX_QUESTION_CHARS],
        "runtime": runtime,
        "model": model,
        "agents": agents or [],
        "budget": budget,
        "maxRounds": max_rounds,
    }
    meta = _clean_record(raw, owner_norm)
    now = datetime.now(timezone.utc)
    try:
        with db.session_scope() as session:
            row = session.get(models.RunLog, run_id)
            if row is None:
                row = models.RunLog(run_id=run_id)
                session.add(row)
            row.question = str(meta.get("question") or "")
            row.runtime = str(meta.get("runtime") or "")
            row.model = str(meta.get("model") or "")[:80]
            row.started_at = int(meta.get("at") or 0)
            row.finished_at = None
            row.event_count = 0
            row.owner = owner_norm
            row.meta = meta
            row.events = []
            row.summary = None
            row.updated_at = now
    except (SQLAlchemyError, TypeError, ValueError):
        # 观测失败不影响业务主流程
        pass


def append_event(run_id: str, event: dict[str, Any]) -> None:
    """追加一条任务板事件（仅对已 start_run 的运行生效）。"""
    _check_run_id(run_id)
    clean = _clean_record({"record": "event", **event}, None)
    try:
        with db.session_scope() as session:
            row = session.get(models.RunLog, run_id, with_for_update=True)
            if row is None:
                return
            events = list(row.events or []) if isinstance(row.events, list) else []
            events.append(clean)
            row.events = events
            row.event_count = len(events)
            row.updated_at = datetime.now(timezone.utc)
    except (SQLAlchemyError, TypeError, ValueError):
        # 观测失败不影响业务主流程
        pass


def finish_run(run_id: str, summary: dict[str, Any]) -> None:
    """写入收尾汇总：采纳结论、轮次、预算、token、用量、耗时与错误。"""
    _check_run_id(run_id)
    at_ms = _now_ms()
    clean = _clean_record({"record": "summary", "at": at_ms, **summary}, None)
    try:
        with db.session_scope() as session:
            row = session.get(models.RunLog, run_id, with_for_update=True)
            if row is None:
                return
            row.summary = clean
            row.finished_at = int(clean.get("at") or at_ms)
            row.updated_at = datetime.now(timezone.utc)
    except (SQLAlchemyError, TypeError, ValueError):
        pass


def _owner_visible(row_owner: str | None, owner: str | None) -> bool:
    if owner is None:
        return True
    return row_owner is None or row_owner == owner.strip().lower()


def _row_parts(row: models.RunLog) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
    meta = dict(row.meta or {}) if isinstance(row.meta, dict) else {}
    if row.owner:
        meta["owner"] = row.owner
    events = list(row.events or []) if isinstance(row.events, list) else []
    summary = dict(row.summary) if isinstance(row.summary, dict) else None
    return meta, events, summary


def load_run(run_id: str, owner: str | None = None) -> dict[str, Any] | None:
    """读取一次运行：头部 + 全部事件 + 汇总；不存在/不属于 `owner` 返回 None。

    `owner=None` 不做归属过滤；无主历史记录对登录用户可见，有主记录仅本人与 admin 可读。
    """
    _check_run_id(run_id)
    with db.session_scope() as session:
        row = session.get(models.RunLog, run_id)
        if row is None:
            return None
        if not _owner_visible(row.owner, owner):
            return None
        meta, events, summary = _row_parts(row)
        if not meta.get("runId"):
            return None
        return {
            **meta,
            "events": events,
            "summary": summary,
            "eventCount": len(events),
            "accepted": bool((summary or {}).get("accepted")),
            "error": (summary or {}).get("error"),
        }


def _summarize(
    meta: dict[str, Any], events: list[dict[str, Any]], summary: dict[str, Any] | None
) -> dict[str, Any]:
    summary = summary or {}
    intent = summary.get("intent") or {}
    return {
        "runId": meta.get("runId"),
        "at": int(meta.get("at") or 0),
        "question": str(meta.get("question") or ""),
        "runtime": str(meta.get("runtime") or ""),
        "model": str(meta.get("model") or ""),
        "accepted": bool(summary.get("accepted")),
        "error": summary.get("error"),
        "rounds": int(summary.get("rounds") or 0),
        "durationMs": int(summary.get("durationMs") or 0),
        "tokens": summary.get("tokens") or {},
        "intentKind": str(intent.get("kind") or ""),
        "eventCount": len(events),
    }


def _filtered_rows(session: Any, owner: str | None) -> list[models.RunLog]:
    stmt = select(models.RunLog)
    if owner is not None:
        norm = owner.strip().lower()
        stmt = stmt.where(or_(models.RunLog.owner.is_(None), models.RunLog.owner == norm))
    return list(session.scalars(stmt).all())


def list_runs(limit: int = 20, owner: str | None = None) -> list[dict[str, Any]]:
    """最近 N 次运行摘要，按开始时间倒序；`owner` 非空时只返回该用户与无主记录。"""
    if limit <= 0:
        return []
    with db.session_scope() as session:
        rows = _filtered_rows(session, owner)
        items = [
            _summarize(meta, events, summary)
            for meta, events, summary in (_row_parts(row) for row in rows)
        ]
    items.sort(key=lambda x: x.get("at") or 0, reverse=True)
    return items[:limit]


def _usage_entries(summary: dict[str, Any], events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """优先取 summary.usage；旧记录或未收尾运行则从 model.usage 事件还原。"""
    usage = summary.get("usage")
    if isinstance(usage, list) and usage:
        return [u for u in usage if isinstance(u, dict)]
    entries: list[dict[str, Any]] = []
    for event in events:
        if event.get("type") != "model.usage":
            continue
        entries.append(
            {
                "agent": event.get("actor") or "",
                "model": event.get("model") or "",
                "promptTokens": event.get("promptTokens") or 0,
                "completionTokens": event.get("completionTokens") or 0,
                "totalTokens": event.get("totalTokens") or 0,
            }
        )
    return entries


def _add_usage(bucket: dict[str, dict[str, int]], key: str, entry: dict[str, Any]) -> None:
    item = bucket.setdefault(
        key,
        {"calls": 0, "promptTokens": 0, "completionTokens": 0, "totalTokens": 0},
    )
    item["calls"] += 1
    item["promptTokens"] += int(entry.get("promptTokens") or 0)
    item["completionTokens"] += int(entry.get("completionTokens") or 0)
    item["totalTokens"] += int(entry.get("totalTokens") or 0)


def stats(owner: str | None = None) -> dict[str, Any]:
    """聚合运行记录：采纳率、平均轮次/耗时、token 总量、按 Agent/模型/意图分布。

    `owner` 非空时只统计该用户与无主记录；admin 传 None 看全局。
    """
    total = 0
    accepted = 0
    vetoed = 0
    unfinished = 0
    rounds_sum = 0
    duration_sum = 0
    event_count = 0
    tokens = {"promptTokens": 0, "completionTokens": 0, "totalTokens": 0}
    by_agent: dict[str, dict[str, int]] = {}
    by_model: dict[str, dict[str, int]] = {}
    by_intent: dict[str, int] = {}

    with db.session_scope() as session:
        rows = _filtered_rows(session, owner)
        parts = [_row_parts(row) for row in rows]

    for meta, events, summary in parts:
        total += 1
        event_count += len(events)
        s = summary or {}
        if summary is None or s.get("error"):
            unfinished += 1
        if s.get("accepted"):
            accepted += 1
        if s.get("vetoed"):
            vetoed += 1
        rounds_sum += int(s.get("rounds") or 0)
        duration_sum += int(s.get("durationMs") or 0)
        entries = _usage_entries(s, events)
        run_tokens = s.get("tokens") or {}
        if not run_tokens and entries:
            run_tokens = {
                "promptTokens": sum(int(e.get("promptTokens") or 0) for e in entries),
                "completionTokens": sum(int(e.get("completionTokens") or 0) for e in entries),
                "totalTokens": sum(int(e.get("totalTokens") or 0) for e in entries),
            }
        tokens["promptTokens"] += int(run_tokens.get("promptTokens") or 0)
        tokens["completionTokens"] += int(run_tokens.get("completionTokens") or 0)
        tokens["totalTokens"] += int(run_tokens.get("totalTokens") or 0)
        kind = str((s.get("intent") or {}).get("kind") or "unknown")
        by_intent[kind] = by_intent.get(kind, 0) + 1
        for entry in entries:
            _add_usage(by_agent, str(entry.get("agent") or "unknown"), entry)
            _add_usage(by_model, str(entry.get("model") or "unknown"), entry)

    return {
        "totalRuns": total,
        "acceptedRuns": accepted,
        "acceptanceRate": round(accepted / total, 4) if total else 0.0,
        "vetoedRuns": vetoed,
        "unfinishedRuns": unfinished,
        "avgRounds": round(rounds_sum / total, 2) if total else 0.0,
        "avgDurationMs": int(duration_sum / total) if total else 0,
        "tokens": tokens,
        "byAgent": dict(sorted(by_agent.items())),
        "byModel": dict(sorted(by_model.items())),
        "byIntent": dict(sorted(by_intent.items())),
        "eventCount": event_count,
    }
