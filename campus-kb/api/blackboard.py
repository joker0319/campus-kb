"""黑板（Blackboard）：一次成稿运行的共享状态与任务板。

平台化第二步：把「串行流水线」升级为「共享任务板 + 认领 + 产出 artifact」的最小黑板。
不引入多 Agent 并发调度（当前仍是串行认领），但数据模型已经是黑板的形态：

- RunBoard：一次运行的状态板
  - tasks：计划任务（id / label / status）
  - artifacts：各阶段产物（ctx / article / result / final），后续 Agent 之间只经黑板交换
  - events：事件流（turn_started / task_claimed / task_done）——可审计、可回放
- 每个阶段的执行函数只依赖「黑板 + 参数」，不互相直接调用，方便独立替换/单测。

与 trace 的关系：trace 记录「对外可展示的步骤」，黑板记录「内部协作状态」；
两者都挂在同一次 run 上（runId 一致），互不侵入。
"""

from __future__ import annotations

import os
import time
import os
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class BoardTask:
    """黑板上的一个待办任务。"""

    id: str
    label: str
    status: str = "pending"  # pending | running | done | skipped | failed
    detail: str = ""
    by: str = ""


@dataclass
class BoardEvent:
    """黑板上发生的一件事。"""

    type: str  # turn_started | task_claimed | task_done | artifact_written | run_failed
    actor: str
    task_id: str | None = None
    message: str = ""
    at: int = 0  # 相对运行开始的毫秒数，由 RunBoard 维护


@dataclass
class RunBoard:
    """一次运行的共享黑板：任务 + 产物 + 事件。"""

    run_id: str
    topic: str
    platform: str = "wechat"
    style: str = "auto"
    tasks: list[BoardTask] = field(default_factory=list)
    artifacts: dict[str, Any] = field(default_factory=dict)
    events: list[BoardEvent] = field(default_factory=list)
    _clock: int = 0

    def tick(self, ms: int = 0) -> int:
        """推进板的相对时钟（毫秒），只增不减。"""
        if ms > 0:
            self._clock += ms
        return self._clock

    def plan(self, planned: list[dict[str, str]]) -> None:
        """按计划登记任务（幂等：同 id 不重复登记）。"""
        existing = {t.id for t in self.tasks}
        for item in planned:
            tid = str(item.get("id") or "")
            if not tid or tid in existing:
                continue
            self.tasks.append(BoardTask(id=tid, label=str(item.get("label") or tid)))

    def task(self, task_id: str) -> BoardTask:
        for t in self.tasks:
            if t.id == task_id:
                return t
        # 计划外任务（如条件触发的 revise）即时登记
        t = BoardTask(id=task_id, label=task_id)
        self.tasks.append(t)
        return t

    def claim(self, task_id: str, *, actor: str, message: str = "") -> BoardTask:
        t = self.task(task_id)
        t.status = "running"
        t.by = actor
        self.events.append(
            BoardEvent(type="task_claimed", actor=actor, task_id=task_id, message=message, at=self._clock)
        )
        return t

    def done(self, task_id: str, *, detail: str = "", actor: str = "") -> BoardTask:
        t = self.task(task_id)
        t.status = "done"
        t.detail = detail
        if actor:
            t.by = actor
        self.events.append(
            BoardEvent(type="task_done", actor=actor or t.by, task_id=task_id, message=detail, at=self._clock)
        )
        return t

    def skip(self, task_id: str, *, reason: str = "") -> BoardTask:
        t = self.task(task_id)
        t.status = "skipped"
        t.detail = reason
        return t

    def fail(self, task_id: str, *, detail: str = "", actor: str = "") -> BoardTask:
        t = self.task(task_id)
        t.status = "failed"
        t.detail = detail
        self.events.append(
            BoardEvent(type="task_failed", actor=actor or t.by, task_id=task_id, message=detail, at=self._clock)
        )
        return t

    def put(self, name: str, value: Any) -> None:
        """写入产物；产物名即黑板上的 key，后续阶段只读它，不直接依赖上游函数。"""
        self.artifacts[name] = value

    def get(self, name: str) -> Any:
        return self.artifacts.get(name)

    def has(self, name: str) -> bool:
        return name in self.artifacts

    def summary(self) -> dict[str, Any]:
        """给接口/日志用的黑板快照。"""
        return {
            "runId": self.run_id,
            "tasks": [
                {"id": t.id, "label": t.label, "status": t.status, "detail": t.detail, "by": t.by}
                for t in self.tasks
            ],
            "events": [
                {
                    "type": e.type,
                    "actor": e.actor,
                    "taskId": e.task_id,
                    "message": e.message,
                    "at": e.at,
                }
                for e in self.events
            ],
            "artifactNames": sorted(self.artifacts.keys()),
        }


def new_board_id() -> str:
    """黑板 runId：时间戳 + 随机后缀（与 trace.runId 同构）。"""
    return f"bb-{int(time.time() * 1000)}-{os.urandom(2).hex()}"


def new_board_id() -> str:
    """黑板 runId：时间戳 + 随机后缀（与 trace.runId 同构）。"""
    return f"bb-{int(time.time() * 1000)}-{os.urandom(2).hex()}"
