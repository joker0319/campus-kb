"""运行追踪（Run / Step Trace）：记录一次成稿流水线里每一步发生了什么。

平台化第一步：把流水线从「只有 SSE 帧」升级为「可回看的运行记录」。
- 一次运行 = data/traces/<runId>.json
- 每个 step 只记元信息（标签、摘要、耗时），不落模型原文；
- 写入用「临时文件 + 原子替换」，runId 只允许 [A-Za-z0-9_-]{1,64}。

接口层通过 RunRecorder 采集，格式独立于编排方式：以后换黑板/多 Agent，
数据模型不用重做。
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .feedback import data_dir

RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_STEPS = 64


def trace_dir() -> Path:
    return data_dir() / "traces"


def _run_path(run_id: str) -> Path:
    if not RUN_ID_RE.fullmatch(run_id or ""):
        raise ValueError("runId 只能包含字母、数字、下划线和连字符（1-64 位）")
    return trace_dir() / f"{run_id}.json"


def _now_ms() -> int:
    return int(time.time() * 1000)


def new_run_id() -> str:
    return f"tr-{_now_ms()}-{os.urandom(2).hex()}"


def load_run(run_id: str, owner: str | None = None) -> dict[str, Any] | None:
    """读取一次运行记录；不存在、损坏或不属于 `owner` 时返回 None。

    `owner=None` 不做归属过滤（admin 或内部调用）；无主历史记录对登录用户可见
    （`owner not in (None, owner)` 才拦截），保证升级前的旧数据还能查。
    """
    path = _run_path(run_id)  # 先校验 id，避免把 ValueError 当读盘失败吞掉
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not raw.get("runId"):
        return None
    if owner is not None and raw.get("owner") not in (None, owner):
        return None
    return raw


def save_run(record: dict[str, Any]) -> dict[str, Any]:
    """原子写入一次运行记录；返回落盘后的记录。"""
    run_id = str(record.get("runId") or "")
    target = _run_path(run_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(record)
    payload.setdefault("updatedAt", datetime.now(timezone.utc).isoformat())
    tmp = target.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return payload


def list_runs(limit: int = 20, owner: str | None = None) -> list[dict[str, Any]]:
    """列出最近的运行（摘要，按时间倒序）；`owner` 非空时只返回该用户与无主记录。"""
    try:
        files = list(trace_dir().glob("*.json"))
    except OSError:
        return []
    items: list[dict[str, Any]] = []
    for p in files:
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict) or not raw.get("runId"):
            continue
        if owner is not None and raw.get("owner") not in (None, owner):
            continue
        items.append(summarize(raw))
    items.sort(key=lambda x: x.get("at") or 0, reverse=True)
    return items[: max(0, limit)]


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
        "stepCount": len(steps),
        "totalMs": record.get("totalMs") or 0,
        "finalCounts": record.get("finalCounts"),
    }


class RunRecorder:
    """一次运行的记录器：每次 step/完成都落盘，中途崩溃也留得下已有步骤。"""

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
        except (OSError, ValueError):
            # 落盘失败不能拖垮成稿主流程
            pass
