"""事件驱动多 Agent 运行时（event_driven_multi_agent）。

参考 MindBridge 的多 Agent 协作设计，抽出的与业务无关的调度内核：

- 共享任务板（TaskBoard）：任务、产物、事件都在同一块板上；Agent 之间不直接调用，
  只经板上的产物交换信息，全程可审计、可回放。
- 能力声明（AgentProfile.capabilities）：每个 Agent 声明自己接哪类任务；同一能力
  有多个 Agent 时按 priority 优先，派单前还会调用 accepts() 让 Agent 自己声明是否接手。
- 事件驱动：任务完成即发事件；协调器通过 on_task_done 钩子监听事件，再发布后续任务。
- 协调器统一控制：轮次上限（max_rounds）、任务数上限（max_tasks）、模型调用预算
  （Budget）、安全审查一票否决（AgentOutput.approved=False）与最终采纳（accept 钩子）。

本模块不依赖任何业务代码；业务 Agent 与工作流在 multi_agent.py 中定义。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from . import observability


# ---------------------------------------------------------------- 数据结构


@dataclass
class Task:
    """任务板上的一个任务。状态：pending → running → done / failed / skipped / cancelled。"""

    id: str
    kind: str
    capability: str
    title: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    status: str = "pending"
    claimed_by: str = ""
    role: str = ""
    cost: int = 0
    summary: str = ""
    detail: str = ""
    error: str = ""
    attempts: int = 0
    artifacts: dict[str, Any] = field(default_factory=dict)
    tokens: int = 0
    model: str = ""
    duration_ms: int = 0
    round: int = 0
    created_round: int = 0

    def snapshot(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "capability": self.capability,
            "status": self.status,
            "agent": self.claimed_by,
            "role": self.role,
            "round": self.round,
            "cost": self.cost,
            "attempts": self.attempts,
            "tokens": self.tokens,
            "model": self.model,
            "durationMs": self.duration_ms,
            "summary": self.summary,
            "detail": self.detail,
            "error": self.error,
            "artifacts": sorted(self.artifacts.keys()),
            "dependsOn": list(self.depends_on),
        }


@dataclass
class AgentProfile:
    """Agent 的「能力声明」：名字、职责、能接的任务能力、预算成本与优先级。"""

    name: str
    role: str
    description: str
    capabilities: frozenset[str]
    cost: int = 0
    priority: int = 50
    model: str = ""
    temperature: float | None = None
    max_tokens: int | None = None

    def snapshot(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "role": self.role,
            "description": self.description,
            "capabilities": sorted(self.capabilities),
            "cost": self.cost,
            "priority": self.priority,
            "model": self.model,
        }
        if self.temperature is not None:
            out["temperature"] = self.temperature
        if self.max_tokens is not None:
            out["maxTokens"] = self.max_tokens
        return out


@dataclass
class AgentOutput:
    """Agent 执行一个任务后的产出：摘要 + 写入黑板的产物 + 审查结论。"""

    summary: str
    artifacts: dict[str, Any] = field(default_factory=dict)
    approved: bool = True  # False = 安全/合规审查未通过，协调器据此一票否决
    detail: str = ""
    veto: str = ""  # 否决原因（approved=False 时必填）


@dataclass
class Budget:
    """模型调用预算：按任务声明的 cost 扣减，用尽后不再派发需要预算的任务。"""

    limit: int
    used: int = 0

    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    def can_spend(self, cost: int) -> bool:
        return self.used + cost <= self.limit

    def spend(self, cost: int) -> None:
        if cost < 0:
            raise ValueError("cost 不能为负")
        self.used += cost

    def refund(self, cost: int) -> None:
        """退回未成功消费的预算（任务失败、超时、被否决取消时调用）。"""
        if cost <= 0:
            return
        self.used = max(0, self.used - cost)

    def snapshot(self) -> dict[str, int]:
        return {"used": self.used, "limit": self.limit}


EventSink = Callable[[dict[str, Any]], None]


@dataclass
class RunContext:
    """一次运行共享的不可变上下文（规则、模型配置、会话上下文等）。"""

    question: str
    rules: list[dict[str, Any]]
    settings: Any = None
    client: Any = None
    session_id: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    brief: str = ""
    # 流式回调：Agent 调模型时可把增量文本实时推给调用方（SSE 的 token 事件）
    on_token: Callable[[str], None] | None = None


# ---------------------------------------------------------------- 任务板


class TaskBoard:
    """共享任务板：任务、产物、事件、预算与轮次都在这里，是唯一的共享状态。"""

    def __init__(
        self,
        question: str,
        *,
        run_id: str | None = None,
        budget_limit: int = 4,
        max_tasks: int = 16,
        on_event: EventSink | None = None,
        token_budget: int = 0,
        history: list[dict[str, Any]] | None = None,
        artifact_validator: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.run_id = run_id or new_run_id()
        self.question = question
        # 会话历史与产物契约校验器由业务侧注入；通用运行时默认不启用
        self.history = list(history or [])
        self.artifact_validator = artifact_validator
        self.tasks: list[Task] = []
        self.artifacts: dict[str, Any] = {}
        # 按任务保存产物：并发任务写同名键（如 evidence / review）时互不覆盖，全局 artifacts 保留最新值
        self.task_artifacts: dict[str, dict[str, Any]] = {}
        self.flags: dict[str, Any] = {}
        self.events: list[dict[str, Any]] = []
        # 模型调用用量：每次调用一条（含任务/Agent/模型/token），并汇总总数
        self.usage: list[dict[str, Any]] = []
        self.tokens: dict[str, int] = {
            "promptTokens": 0,
            "completionTokens": 0,
            "totalTokens": 0,
        }
        self.budget = Budget(limit=max(0, int(budget_limit)))
        # token 预算：0 表示不启用；超限后不再派发需要模型的任务
        self.token_budget = max(0, int(token_budget))
        self.token_shortfall = False
        self.max_tasks = max(1, int(max_tasks))
        self.round = 0
        self.vetoed = False
        self.budget_shortfall = False
        self._seq = 0
        self._task_seq = 0
        self._started = time.monotonic()
        self._sink = on_event

    # ---- 事件 ----
    def emit(
        self,
        type: str,
        *,
        actor: str = "coordinator",
        task: Task | None = None,
        message: str = "",
        **extra: Any,
    ) -> dict[str, Any]:
        self._seq += 1
        event: dict[str, Any] = {
            "seq": self._seq,
            "at": int((time.monotonic() - self._started) * 1000),
            "round": self.round,
            "type": type,
            "actor": actor,
            "taskId": task.id if task is not None else None,
            "message": message,
        }
        event.update(extra)
        self.events.append(event)
        if self._sink is not None:
            try:
                self._sink(event)
            except Exception:  # 事件消费方（如 SSE 队列）异常不能拖垮调度
                pass
        return event

    def record_usage(self, task: Task, agent: "BaseAgent", record: dict[str, Any]) -> None:
        """登记一次模型调用用量：归到发起它的任务与 Agent，并累加到任务/全局 token。"""
        prompt = int(record.get("promptTokens") or 0)
        completion = int(record.get("completionTokens") or 0)
        total = int(record.get("totalTokens") or prompt + completion)
        model = str(record.get("model") or "")
        entry: dict[str, Any] = {
            "taskId": task.id,
            "kind": task.kind,
            "agent": agent.profile.name,
            "role": agent.profile.role,
            "model": model,
            "provider": str(record.get("provider") or ""),
            "promptTokens": prompt,
            "completionTokens": completion,
            "totalTokens": total,
            "estimated": bool(record.get("estimated")),
        }
        self.usage.append(entry)
        task.tokens += total
        if model:
            task.model = model
        self.tokens["promptTokens"] += prompt
        self.tokens["completionTokens"] += completion
        self.tokens["totalTokens"] += total
        self.emit(
            "model.usage",
            actor=agent.profile.name,
            task=task,
            message=f"{model or '模型'} 调用：{total} tokens（输入 {prompt} / 输出 {completion}）",
            model=model,
            provider=entry["provider"],
            promptTokens=prompt,
            completionTokens=completion,
            totalTokens=total,
            estimated=entry["estimated"],
        )
        if (
            self.token_budget > 0
            and not self.token_shortfall
            and self.tokens["totalTokens"] > self.token_budget
        ):
            self.token_shortfall = True
            self.emit(
                "budget.exhausted",
                message=(
                    f"token 用量超出预算（已用 {self.tokens['totalTokens']} / 上限 {self.token_budget}），"
                    "后续不再派发需要模型的任务"
                ),
                unit="token",
                used=self.tokens["totalTokens"],
                limit=self.token_budget,
            )

    def token_exhausted(self) -> bool:
        """token 预算是否已用尽（未配置 token 预算时恒为 False）。"""
        return self.token_shortfall or (
            self.token_budget > 0 and self.tokens["totalTokens"] > self.token_budget
        )

    def validate_artifacts(self, artifacts: dict[str, Any] | None) -> None:
        """按注入的契约校验器检查产物；未注入校验器时直接放行。"""
        if self.artifact_validator is not None:
            self.artifact_validator(artifacts or {})

    # ---- 任务 ----
    def publish(
        self,
        kind: str,
        capability: str,
        *,
        title: str = "",
        payload: dict[str, Any] | None = None,
        depends_on: tuple[str, ...] | list[str] = (),
        actor: str = "coordinator",
    ) -> Task | None:
        """发布一个待办任务；超过 max_tasks 时拒绝发布并返回 None。"""
        if len(self.tasks) >= self.max_tasks:
            self.emit(
                "task.rejected",
                actor=actor,
                message=f"任务数达到上限 {self.max_tasks}，未发布「{title or kind}」",
            )
            return None
        self._task_seq += 1
        task = Task(
            id=f"t{self._task_seq}",
            kind=kind,
            capability=capability,
            title=title or kind,
            payload=dict(payload or {}),
            depends_on=tuple(depends_on),
            created_round=self.round,
        )
        self.tasks.append(task)
        self.emit(
            "task.published",
            actor=actor,
            task=task,
            message=task.title,
            capability=capability,
            kind=kind,
        )
        return task

    def get_task(self, task_id: str) -> Task:
        for task in self.tasks:
            if task.id == task_id:
                return task
        raise KeyError(f"任务不存在：{task_id}")

    def pending(self) -> list[Task]:
        return [t for t in self.tasks if t.status == "pending"]

    def ready(self) -> list[Task]:
        """依赖已全部完成、且尚未有人接手的任务。"""
        done = {t.id for t in self.tasks if t.status == "done"}
        return [t for t in self.tasks if t.status == "pending" and all(d in done for d in t.depends_on)]

    def claim(self, task: Task, agent: "BaseAgent") -> None:
        task.status = "running"
        task.claimed_by = agent.profile.name
        task.role = agent.profile.role
        task.round = self.round
        self.emit(
            "task.claimed",
            actor=agent.profile.name,
            task=task,
            message=f"{agent.profile.role}｜{agent.profile.name} 接手「{task.title}」",
            capability=task.capability,
            kind=task.kind,
            role=agent.profile.role,
            cost=task.cost,
        )

    def complete(self, task: Task, output: AgentOutput, *, agent: "BaseAgent | None" = None) -> None:
        task.status = "done"
        task.summary = output.summary
        task.detail = output.detail
        payload = dict(output.artifacts or {})
        task.artifacts = payload
        self.task_artifacts[task.id] = payload
        for name, value in payload.items():
            self.artifacts[name] = value
        self.emit(
            "task.completed",
            actor=agent.profile.name if agent is not None else task.claimed_by,
            task=task,
            message=output.summary,
            capability=task.capability,
            kind=task.kind,
            role=task.role,
            approved=bool(output.approved),
            artifacts=sorted((output.artifacts or {}).keys()),
            durationMs=task.duration_ms,
            tokens=task.tokens,
            model=task.model,
        )

    def fail(self, task: Task, error: str, *, agent: "BaseAgent | None" = None) -> None:
        task.status = "failed"
        task.error = error
        self.emit(
            "task.failed",
            actor=agent.profile.name if agent is not None else task.claimed_by,
            task=task,
            message=error,
            capability=task.capability,
            kind=task.kind,
            role=task.role,
        )

    def skip(self, task: Task, reason: str, *, actor: str = "coordinator") -> None:
        task.status = "skipped"
        task.detail = reason
        self.emit(
            "task.skipped",
            actor=actor,
            task=task,
            message=reason,
            capability=task.capability,
            kind=task.kind,
        )

    def cancel_task(self, task: Task, reason: str, *, actor: str = "coordinator") -> bool:
        """取消单个尚未结束的任务（含正在运行的同轮并发任务）。"""
        if task.status in ("done", "failed", "skipped", "cancelled"):
            return False
        task.status = "cancelled"
        task.detail = reason
        self.emit(
            "task.cancelled",
            actor=actor,
            task=task,
            message=reason,
            capability=task.capability,
            kind=task.kind,
        )
        return True

    def cancel_pending(self, reason: str) -> int:
        count = 0
        for task in self.tasks:
            if task.status != "pending":
                continue
            if self.cancel_task(task, reason):
                count += 1
        return count

    # ---- 产物与标记 ----
    def put(self, name: str, value: Any) -> None:
        self.artifacts[name] = value

    def get(self, name: str, default: Any = None) -> Any:
        if name in self.artifacts:
            return self.artifacts[name]
        for payload in reversed(list(self.task_artifacts.values())):
            if name in payload:
                return payload[name]
        return default

    def has(self, name: str) -> bool:
        if name in self.artifacts:
            return True
        return any(name in payload for payload in self.task_artifacts.values())

    def get_task_artifact(self, task_id: str, name: str, default: Any = None) -> Any:
        """按任务读取产物：并发任务写了同名产物键时，各自取自己的那份。"""
        return (self.task_artifacts.get(task_id) or {}).get(name, default)

    def flag(self, name: str, default: Any = None) -> Any:
        return self.flags.get(name, default)

    def set_flag(self, name: str, value: Any) -> None:
        self.flags[name] = value

    # ---- 快照 ----
    def summary(self) -> dict[str, Any]:
        tasks = [t.snapshot() for t in self.tasks]
        counts = {"total": len(tasks)}
        for status in ("done", "failed", "skipped", "cancelled", "running", "pending"):
            counts[status] = sum(1 for t in self.tasks if t.status == status)
        return {
            "runId": self.run_id,
            "question": self.question,
            "rounds": self.round,
            "vetoed": self.vetoed,
            "budget": self.budget.snapshot(),
            "tokenBudget": {"used": self.tokens["totalTokens"], "limit": self.token_budget},
            "counts": counts,
            "tokens": dict(self.tokens),
            "usage": list(self.usage),
            "tasks": tasks,
            "events": list(self.events),
            "artifacts": sorted(self.artifacts.keys()),
        }


def new_run_id() -> str:
    """多 Agent 运行 id：前缀 + 毫秒时间戳 + 随机后缀。"""
    return f"ma-{int(time.time() * 1000)}-{os.urandom(2).hex()}"


# ---------------------------------------------------------------- Agent 基类


class BaseAgent:
    """业务 Agent 的基类：声明能力、判断是否接手、执行任务。"""

    profile: AgentProfile

    def accepts(self, task: Task, board: TaskBoard) -> bool:
        """是否接手该任务：默认只看能力声明，子类可按任务参数补充拒绝条件。"""
        return task.capability in self.profile.capabilities

    def cost_for(self, task: Task) -> int:
        """该任务的预算成本；默认取 Agent 声明的固定成本。"""
        return self.profile.cost

    async def handle(self, task: Task, board: TaskBoard, context: RunContext) -> AgentOutput:
        raise NotImplementedError

    def info(self) -> dict[str, Any]:
        return self.profile.snapshot()


# ---------------------------------------------------------------- 协调器


DoneHook = Callable[[TaskBoard, Task, AgentOutput], Any]
AcceptHook = Callable[[TaskBoard], dict[str, Any]]


async def _execute(
    agent: BaseAgent,
    task: Task,
    board: TaskBoard,
    context: RunContext,
    *,
    timeout: float | None = None,
) -> tuple[AgentOutput | None, str | None]:
    """执行单个任务：透传该 Agent 的模型配置、采集模型用量并累计耗时。"""
    scope = {
        "model": agent.profile.model,
        "temperature": agent.profile.temperature,
        "maxTokens": agent.profile.max_tokens,
    }
    started = time.monotonic()
    try:
        with (
            observability.usage_scope(lambda rec: board.record_usage(task, agent, rec)),
            observability.model_scope(scope),
        ):
            coro = agent.handle(task, board, context)
            if timeout is not None and timeout > 0:
                output = await asyncio.wait_for(coro, timeout=timeout)
            else:
                output = await coro
            if output is not None:
                # 产物契约校验放在调度侧：不符合契约按任务失败处理，便于重试与定位
                board.validate_artifacts(output.artifacts)
            return output, None
    except asyncio.TimeoutError:
        return None, f"任务超时（{timeout:g}s）"
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # 单个任务异常记失败，不拖垮其它任务
        return None, str(exc) or exc.__class__.__name__
    finally:
        task.duration_ms += max(0, int((time.monotonic() - started) * 1000))


def _pick_agent(task: Task, agents: list[BaseAgent], board: TaskBoard) -> BaseAgent | None:
    """按能力声明筛选能接手的 Agent：accepts 为真者按 priority 从高到低。"""
    candidates = [
        (idx, agent)
        for idx, agent in enumerate(agents)
        if task.capability in agent.profile.capabilities and agent.accepts(task, board)
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[1].profile.priority, item[0]))
    return candidates[0][1]


async def run_event_driven(
    board: TaskBoard,
    agents: list[BaseAgent],
    *,
    initial_tasks: list[dict[str, Any]],
    on_task_done: DoneHook | None = None,
    accept: AcceptHook | None = None,
    max_rounds: int = 8,
    context: RunContext | None = None,
    task_timeout: float | None = None,
    max_attempts: int = 1,
) -> dict[str, Any]:
    """事件驱动调度：发布初始任务 → 每轮派发就绪任务 → 完成任务触发后续任务 → 最终采纳。

    - task_timeout：单次任务执行超时（秒），None 表示不限时；超时按失败处理并退回预算。
    - max_attempts：单任务最多尝试次数（含首次）；失败/超时后自动重试，全部失败记 failed。
    - 否决（approved=False）会取消同轮仍在并发执行的任务并退回其预算。

    返回 {runId, rounds, budget, accepted, acceptance, vetoed, veto, snapshot}。
    """
    if not agents:
        raise ValueError("至少需要一个 Agent")
    if max_rounds < 1:
        raise ValueError("max_rounds 至少为 1")
    if max_attempts < 1:
        raise ValueError("max_attempts 至少为 1")
    # 轻量调用（单测 / 独立运行时）可不传上下文；统一给一个空上下文，
    # 避免 Agent 侧收到 None 后到处判空。
    if context is None:
        context = RunContext(question=board.question, rules=[])

    board.emit(
        "run.started",
        message=(
            f"协调器启动：{len(agents)} 个 Agent 待命，轮次上限 {max_rounds}，"
            f"模型调用预算 {board.budget.limit}"
        ),
        runtime="event_driven_multi_agent",
        maxRounds=max_rounds,
        budget=board.budget.limit,
        agents=[a.profile.name for a in agents],
    )
    for spec in initial_tasks:
        board.publish(
            spec["kind"],
            spec["capability"],
            title=spec.get("title", ""),
            payload=spec.get("payload"),
            depends_on=spec.get("depends_on") or (),
        )

    veto: dict[str, Any] | None = None
    failure: str | None = None

    async def _attempt(task: Task, agent: BaseAgent) -> tuple[AgentOutput | None, str | None, str | None]:
        """执行单个任务（含超时与重试）；每次失败退回预算，重试前重新扣费。"""
        cost = task.cost
        for attempt in range(1, max_attempts + 1):
            task.attempts = attempt
            output, error = await _execute(
                agent, task, board, context, timeout=task_timeout
            )
            if error is None and output is not None:
                return output, None, None
            board.budget.refund(cost)
            if attempt >= max_attempts:
                task.cost = 0
                return None, error or "Agent 未返回结果", None
            board.emit(
                "task.retry",
                actor=agent.profile.name,
                task=task,
                message=f"第 {attempt} 次执行失败：{error}；准备重试",
                attempt=attempt,
                error=error,
                capability=task.capability,
                kind=task.kind,
            )
            if cost > 0:
                if board.token_exhausted():
                    task.cost = 0
                    return None, None, (
                        f"token 预算已用尽（{board.tokens['totalTokens']}/{board.token_budget}），无法重试"
                    )
                if not board.budget.can_spend(cost):
                    board.budget_shortfall = True
                    board.emit(
                        "budget.exhausted",
                        task=task,
                        message=(
                            f"预算不足，无法重试「{task.title}」"
                            f"（需 {cost}，剩余 {board.budget.remaining()}）"
                        ),
                        required=cost,
                        remaining=board.budget.remaining(),
                    )
                    task.cost = 0
                    return None, None, (
                        f"模型调用预算不足，无法重试（需 {cost}，剩余 {board.budget.remaining()}）"
                    )
                board.budget.spend(cost)
        return None, "Agent 未返回结果", None

    while not board.vetoed:
        ready = board.ready()
        if not ready:
            pending = board.pending()
            if pending:
                # 没有就绪任务但仍有待办：依赖失败/跳过，调度就此停住
                for task in pending:
                    blockers = [
                        dep for dep in task.depends_on
                        if board.get_task(dep).status in ("failed", "skipped", "cancelled")
                    ]
                    reason = (
                        f"依赖任务未完成（{'、'.join(blockers)} 失败或跳过）"
                        if blockers
                        else "依赖任务未完成，无法调度"
                    )
                    board.skip(task, reason)
                board.emit(
                    "run.stalled",
                    message="存在无法满足依赖的任务，调度停止",
                )
            break
        if board.round >= max_rounds:
            board.emit(
                "rounds.exhausted",
                message=f"达到轮次上限 {max_rounds}，停止调度",
                pending=[t.id for t in board.pending()],
            )
            for task in board.pending():
                board.skip(task, "达到轮次上限")
            failure = "达到轮次上限"
            break

        board.round += 1
        dispatched: list[tuple[Task, BaseAgent]] = []
        for task in ready:
            agent = _pick_agent(task, agents, board)
            if agent is None:
                board.skip(task, "没有 Agent 声明接手该任务")
                board.emit(
                    "task.unclaimed",
                    task=task,
                    message=f"没有 Agent 能接手「{task.title}」",
                    capability=task.capability,
                    kind=task.kind,
                )
                continue
            cost = agent.cost_for(task)
            if cost > 0 and board.token_exhausted():
                board.skip(
                    task,
                    f"token 预算已用尽（{board.tokens['totalTokens']}/{board.token_budget}）",
                )
                board.emit(
                    "budget.exhausted",
                    task=task,
                    message=(
                        f"token 预算已用尽：已用 {board.tokens['totalTokens']} / "
                        f"上限 {board.token_budget}，跳过「{task.title}」"
                    ),
                    unit="token",
                    used=board.tokens["totalTokens"],
                    limit=board.token_budget,
                )
                continue
            if not board.budget.can_spend(cost):
                board.budget_shortfall = True
                board.skip(task, f"模型调用预算不足（需 {cost}，剩余 {board.budget.remaining()}）")
                board.emit(
                    "budget.exhausted",
                    task=task,
                    message=(
                        f"预算不足：剩 {board.budget.remaining()}，"
                        f"「{task.title}」需要 {cost}，跳过"
                    ),
                    required=cost,
                    remaining=board.budget.remaining(),
                )
                continue
            board.budget.spend(cost)
            task.cost = cost
            board.claim(task, agent)
            dispatched.append((task, agent))

        if not dispatched:
            # 本轮没有派出任何任务：回到循环顶部，ready 会重新计算（通常为空 → stall/结束）
            if board.pending():
                for task in board.pending():
                    board.skip(task, "任务无法调度")
                board.emit("run.stalled", message="所有就绪任务都未能派发，调度停止")
            break

        # 同轮任务并发执行；某个任务否决时立即取消仍在运行的兄弟任务并退回其预算
        runs: dict[asyncio.Task[Any], tuple[int, Task, BaseAgent]] = {
            asyncio.create_task(_attempt(task, agent)): (idx, task, agent)
            for idx, (task, agent) in enumerate(dispatched)
        }
        while runs:
            done, _ = await asyncio.wait(list(runs), return_when=asyncio.FIRST_COMPLETED)
            for finished in sorted(done, key=lambda fut: runs[fut][0]):
                _, task, agent = runs.pop(finished)
                if finished.cancelled():
                    continue
                try:
                    output, error, skip_reason = finished.result()
                except asyncio.CancelledError:
                    continue
                except Exception as exc:  # 兜底：_attempt 内部已处理，正常不会到这里
                    output, error, skip_reason = None, str(exc) or exc.__class__.__name__, None

                if skip_reason is not None:
                    board.skip(task, skip_reason)
                    continue
                if error is not None or output is None:
                    board.fail(task, error or "Agent 未返回结果", agent=agent)
                    continue
                board.complete(task, output, agent=agent)
                if not output.approved:
                    board.cancel_pending("安全审查拦截")
                    if not board.vetoed:
                        board.vetoed = True
                        veto = {
                            "taskId": task.id,
                            "kind": task.kind,
                            "agent": agent.profile.name,
                            "role": agent.profile.role,
                            "reason": output.veto or output.detail or output.summary,
                        }
                        board.emit(
                            "run.vetoed",
                            actor=agent.profile.name,
                            task=task,
                            message=f"{agent.profile.role}审查一票否决：{veto['reason']}",
                            kind=task.kind,
                        )
                    # 同轮仍在运行的任务取消并退回预算；已经跑完的任务留在 runs 里照常落账
                    for other in [f for f in list(runs) if not f.done()]:
                        _, other_task, _ = runs.pop(other)
                        other.cancel()
                        with contextlib.suppress(BaseException):
                            await other
                        board.budget.refund(other_task.cost)
                        other_task.cost = 0
                        board.cancel_task(other_task, "安全审查拦截（同轮取消）")
                    continue
                if board.vetoed:
                    # 同轮已有任务触发否决：其余并发的任务照常落账，但不再发布后续任务
                    continue
                if on_task_done is not None:
                    maybe = on_task_done(board, task, output)
                    if inspect.isawaitable(maybe):
                        await maybe
        if board.vetoed:
            board.cancel_pending("安全审查拦截")

    acceptance = (
        accept(board)
        if accept is not None
        else {
            # 默认验收：无否决、无中途失败，且所有任务正常完成（跳过/失败都算未采纳）
            "accepted": (
                not board.vetoed
                and failure is None
                and not board.budget_shortfall
                and bool(board.tasks)
                and all(t.status == "done" for t in board.tasks)
            ),
            "checks": [],
            "reasons": [],
        }
    )
    if failure and failure not in acceptance.get("reasons", []):
        acceptance.setdefault("reasons", []).append(failure)
        if acceptance.get("accepted"):
            acceptance["accepted"] = False
    board.emit(
        "acceptance",
        message="最终采纳：通过" if acceptance.get("accepted") else "最终采纳：未通过",
        acceptance=acceptance,
    )
    board.emit(
        "run.finished",
        message=(
            f"运行结束：{board.round} 轮，预算 {board.budget.used}/{board.budget.limit}，"
            f"{'已采纳' if acceptance.get('accepted') else '未采纳'}"
        ),
        accepted=bool(acceptance.get("accepted")),
        vetoed=board.vetoed,
        rounds=board.round,
        budget=board.budget.snapshot(),
        tokens=dict(board.tokens),
    )
    return {
        "runId": board.run_id,
        "rounds": board.round,
        "budget": board.budget.snapshot(),
        "tokens": dict(board.tokens),
        "usage": list(board.usage),
        "accepted": bool(acceptance.get("accepted")),
        "acceptance": acceptance,
        "vetoed": board.vetoed,
        "veto": veto,
        "snapshot": board.summary(),
    }
