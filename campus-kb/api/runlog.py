"""多 Agent 运行日志（JSONL 落盘）与指标聚合。

一次运行一个文件：`data/runs/<runId>.jsonl`，每行一个 JSON 对象：

- 第一行 `kind=run`：runId、提问（截断）、运行时、默认模型、参与 Agent、预算与轮次上限；
- 中间每行 `kind=event`：任务板事件原样落盘（seq/at/round/type/actor/taskId/...）；
- 最后一行 `kind=summary`：是否采纳、轮次、预算、token、各 Agent 用量、耗时、意图、错误。

设计取舍：
- 用 JSONL 而不是单个 JSON：事件产生时顺序追加，进程中途崩溃也留得下已发生的事件；
- 只记元信息与用量，不落模型原文/最终回答，控制体积与隐私；
- 落盘失败静默跳过，观测不能拖垮主流程；
- runId 只允许 `[A-Za-z0-9_-]{1,64}`，防路径穿越。
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import privacy
from .feedback import data_dir

RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_QUESTION_CHARS = 500


def runs_dir() -> Path:
    return data_dir() / "runs"


def _run_path(run_id: str) -> Path:
    if not RUN_ID_RE.fullmatch(run_id or ""):
        raise ValueError("runId 只能包含字母、数字、下划线和连字符（1-64 位）")
    return runs_dir() / f"{run_id}.jsonl"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _append(run_id: str, record: dict[str, Any]) -> None:
    """追加一行；非法 runId 直接拒绝，落盘错误吞掉，保证观测失败不影响业务。"""
    path = _run_path(run_id)  # 校验 id 在 try 外，编程错误要暴露而不是静默
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 落盘前统一做 PII 脱敏：问题原文、事件消息、收尾汇总都不带原样手机号/邮箱/证件号
        clean = privacy.sanitize_obj(record)
        if isinstance(clean, dict) and "owner" in record:
            # 归属邮箱是权限标识而非正文 PII，保持原样才能按 owner 做查询过滤
            clean["owner"] = record["owner"]
        line = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except (OSError, TypeError, ValueError):
        pass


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
    record: dict[str, Any] = {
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
    if owner:
        record["owner"] = owner
    _append(run_id, record)


def append_event(run_id: str, event: dict[str, Any]) -> None:
    """追加一条任务板事件。"""
    _append(run_id, {"record": "event", **event})


def finish_run(run_id: str, summary: dict[str, Any]) -> None:
    """写入收尾汇总：采纳结论、轮次、预算、token、用量、耗时与错误。"""
    _append(run_id, {"record": "summary", "at": _now_ms(), **summary})


def _parse_lines(text: str) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
    meta: dict[str, Any] = {}
    events: list[dict[str, Any]] = []
    summary: dict[str, Any] | None = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue  # 损坏行跳过，保留其它可读记录
        if not isinstance(rec, dict):
            continue
        record = rec.get("record")
        if record == "run" and not meta:
            meta = {k: v for k, v in rec.items() if k != "record"}
        elif record == "event":
            events.append({k: v for k, v in rec.items() if k != "record"})
        elif record == "summary":
            summary = {k: v for k, v in rec.items() if k != "record"}
    return meta, events, summary


def _iter_runs() -> Iterator[tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]]:
    try:
        files = sorted(runs_dir().glob("*.jsonl"))
    except OSError:
        return
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        meta, events, summary = _parse_lines(text)
        if not meta.get("runId"):
            continue
        yield meta, events, summary


def load_run(run_id: str, owner: str | None = None) -> dict[str, Any] | None:
    """读取一次运行：头部 + 全部事件 + 汇总；不存在/损坏/不属于 `owner` 返回 None。

    `owner=None` 不做归属过滤；无主历史记录对登录用户可见，有主记录仅本人与 admin 可读。
    """
    path = _run_path(run_id)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    meta, events, summary = _parse_lines(text)
    if not meta.get("runId"):
        return None
    if owner is not None and meta.get("owner") not in (None, owner):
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


def _visible(meta: dict[str, Any], owner: str | None) -> bool:
    return owner is None or meta.get("owner") in (None, owner)


def list_runs(limit: int = 20, owner: str | None = None) -> list[dict[str, Any]]:
    """最近 N 次运行摘要，按开始时间倒序；`owner` 非空时只返回该用户与无主记录。"""
    items = [
        _summarize(meta, events, summary)
        for meta, events, summary in _iter_runs()
        if _visible(meta, owner)
    ]
    items.sort(key=lambda x: x.get("at") or 0, reverse=True)
    return items[: max(0, limit)]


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

    for meta, events, summary in _iter_runs():
        if not _visible(meta, owner):
            continue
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
