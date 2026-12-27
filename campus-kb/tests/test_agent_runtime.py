"""事件驱动多 Agent 运行时单测：能力认领、事件顺序、预算、安全否决、轮次与失败处理。"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

import pytest

from api.agent_runtime import (
    AgentOutput,
    AgentProfile,
    BaseAgent,
    Budget,
    RunContext,
    Task,
    TaskBoard,
    run_event_driven,
)


def _profile(
    name: str,
    caps: set[str],
    *,
    role: str = "测试",
    priority: int = 50,
    cost: int = 0,
) -> AgentProfile:
    return AgentProfile(
        name=name,
        role=role,
        description=f"{name} 的测试描述",
        capabilities=frozenset(caps),
        cost=cost,
        priority=priority,
    )


class _FnAgent(BaseAgent):
    """用回调实现的测试 Agent；accepts 可选覆盖以验证「声明是否接手」。"""

    def __init__(
        self,
        profile: AgentProfile,
        fn: Callable[[Task, TaskBoard, RunContext], Awaitable[AgentOutput] | AgentOutput],
        accepts: Callable[[Task, TaskBoard], bool] | None = None,
    ) -> None:
        self.profile = profile
        self._fn = fn
        self._accepts = accepts

    def accepts(self, task: Task, board: TaskBoard) -> bool:
        if self._accepts is not None:
            return self._accepts(task, board)
        return task.capability in self.profile.capabilities

    async def handle(self, task: Task, board: TaskBoard, context: RunContext) -> AgentOutput:
        result = self._fn(task, board, context)
        if asyncio.iscoroutine(result):
            return await result
        return result


def _run(board: TaskBoard, agents: list[BaseAgent], tasks: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
    ctx = RunContext(question=board.question, rules=[])
    return asyncio.run(
        run_event_driven(board, agents, initial_tasks=tasks, context=ctx, **kwargs)
    )


class TestEventFlow:
    def test_event_sequence_and_board_state(self) -> None:
        async def handle(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="完成", artifacts={"out": task.kind})

        agent = _FnAgent(_profile("a", {"cap"}), handle)
        board = TaskBoard("问题")
        out = _run(board, [agent], [{"kind": "k", "capability": "cap", "title": "任务"}], max_rounds=3)

        assert [e["type"] for e in board.events] == [
            "run.started", "task.published", "task.claimed", "task.completed",
            "acceptance", "run.finished",
        ]
        assert out["accepted"] is True and out["rounds"] == 1
        task = board.tasks[0]
        assert task.status == "done" and task.claimed_by == "a" and task.role == "测试"
        assert board.artifacts["out"] == "k"
        assert out["snapshot"]["counts"]["done"] == 1
        assert out["snapshot"]["artifacts"] == ["out"]

    def test_priority_and_agent_can_decline(self) -> None:
        async def handle_high(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="high")

        async def handle_low(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="low")

        # 高优先级 Agent 对第一个任务主动声明「不接手」，应落到低优先级 Agent
        high = _FnAgent(
            _profile("high", {"cap"}, priority=90),
            handle_high,
            accepts=lambda task, board: task.payload.get("easy") is True,
        )
        low = _FnAgent(_profile("low", {"cap"}, priority=10), handle_low)
        board = TaskBoard("问题")
        out = _run(
            board,
            [low, high],
            [
                {"kind": "hard", "capability": "cap", "title": "难", "payload": {"easy": False}},
                {"kind": "easy", "capability": "cap", "title": "易", "payload": {"easy": True}},
            ],
            max_rounds=2,
        )
        by_kind = {t.kind: t for t in board.tasks}
        assert by_kind["hard"].claimed_by == "low"
        assert by_kind["easy"].claimed_by == "high"
        assert out["accepted"] is True

    def test_followup_task_published_on_event(self) -> None:
        rounds: list[int] = []

        def react(board: TaskBoard, task: Task, output: AgentOutput) -> None:
            rounds.append(board.round)
            if task.kind == "first":
                board.publish(
                    "second", "b", title="第二步", depends_on=(task.id,)
                )

        async def handle_a(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="A 完成")

        async def handle_b(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="B 完成", artifacts={"b": 1})

        board = TaskBoard("问题")
        out = _run(
            board,
            [_FnAgent(_profile("a", {"a"}), handle_a), _FnAgent(_profile("b", {"b"}), handle_b)],
            [{"kind": "first", "capability": "a", "title": "第一步"}],
            on_task_done=react,
            max_rounds=4,
        )
        assert out["rounds"] == 2
        assert rounds == [1, 2]  # 每个完成的任务都会回调一次
        assert [t.kind for t in board.tasks] == ["first", "second"]
        assert board.tasks[1].depends_on == (board.tasks[0].id,)
        assert board.artifacts["b"] == 1
        assert out["accepted"] is True
        published = [e for e in board.events if e["type"] == "task.published"]
        assert len(published) == 2

    def test_max_rounds_stops_runaway_chain(self) -> None:
        def react(board: TaskBoard, task: Task, output: AgentOutput) -> None:
            board.publish("loop", "loop", title="继续", depends_on=(task.id,))

        async def handle(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="再来一轮")

        board = TaskBoard("问题")
        out = _run(
            board,
            [_FnAgent(_profile("looper", {"loop"}), handle)],
            [{"kind": "loop", "capability": "loop", "title": "第一轮"}],
            on_task_done=react,
            max_rounds=2,
        )
        assert out["rounds"] == 2
        assert sum(1 for t in board.tasks if t.status == "done") == 2
        assert any(e["type"] == "rounds.exhausted" for e in board.events)
        assert out["accepted"] is False
        assert "达到轮次上限" in " ".join(out["acceptance"]["reasons"])


class TestBudget:
    def test_cost_deducted_and_recorded(self) -> None:
        async def handle(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="贵任务")

        agent = _FnAgent(_profile("model", {"llm"}, cost=2), handle)
        board = TaskBoard("问题", budget_limit=5)
        out = _run(board, [agent], [{"kind": "k", "capability": "llm", "title": "模型任务"}])
        assert out["budget"] == {"used": 2, "limit": 5}
        assert board.tasks[0].cost == 2 and board.tasks[0].status == "done"

    def test_insufficient_budget_skips_task_and_marks_shortfall(self) -> None:
        called = {"n": 0}

        async def handle(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            called["n"] += 1
            return AgentOutput(summary="不该执行")

        agent = _FnAgent(_profile("model", {"llm"}, cost=2), handle)
        board = TaskBoard("问题", budget_limit=1)
        out = _run(board, [agent], [{"kind": "k", "capability": "llm", "title": "模型任务"}])
        task = board.tasks[0]
        assert called["n"] == 0
        assert task.status == "skipped" and "预算不足" in task.detail
        assert board.budget_shortfall is True and out["budget"]["used"] == 0
        events = [e for e in board.events if e["type"] == "budget.exhausted"]
        assert events and events[0]["required"] == 2 and events[0]["remaining"] == 1
        assert out["accepted"] is False

    def test_budget_object(self) -> None:
        budget = Budget(limit=3)
        assert budget.remaining() == 3 and budget.can_spend(3) and not budget.can_spend(4)
        budget.spend(2)
        assert budget.remaining() == 1 and budget.snapshot() == {"used": 2, "limit": 3}
        with pytest.raises(ValueError):
            budget.spend(-1)


class TestSafetyVeto:
    def test_veto_stops_flow_and_cancels_pending(self) -> None:
        followups: list[str] = []

        def react(board: TaskBoard, task: Task, output: AgentOutput) -> None:
            followups.append(task.kind)
            board.publish("after", "write", title="后续", depends_on=(task.id,))

        async def veto(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="命中风险", approved=False, veto="命中风险词")

        async def never(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="不应被调用")

        board = TaskBoard("问题")
        out = _run(
            board,
            [
                _FnAgent(_profile("guardian", {"safety"}, priority=90), veto),
                _FnAgent(_profile("writer", {"write"}), never),
            ],
            [
                {"kind": "check", "capability": "safety", "title": "审查"},
                {"kind": "pending_work", "capability": "write", "title": "后续任务"},
            ],
            on_task_done=react,
            max_rounds=4,
        )
        assert followups == []
        assert board.vetoed is True
        assert out["vetoed"] is True and out["accepted"] is False
        assert out["veto"] and out["veto"]["reason"] == "命中风险词"
        assert out["veto"]["kind"] == "check"
        assert any(e["type"] == "run.vetoed" for e in board.events)
        statuses = {t.kind: t.status for t in board.tasks}
        assert statuses["check"] == "done"
        # 同轮已经并发的任务照常落账（不留 running 僵尸），但否决后不再触发任何后续任务
        assert statuses["pending_work"] == "done"
        assert not any(t.kind == "after" for t in board.tasks)

    def test_veto_with_dependent_pending_cancels_it(self) -> None:
        async def veto(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="拦截", approved=False, veto="越界")

        async def never(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="不会执行")

        board = TaskBoard("问题")
        out = _run(
            board,
            [
                _FnAgent(_profile("guardian", {"safety"}, priority=90), veto),
                _FnAgent(_profile("writer", {"write"}), never),
            ],
            [
                {"kind": "c0", "capability": "safety", "title": "审查"},
                {"kind": "c1", "capability": "write", "title": "依赖审查", "depends_on": ("t1",)},
            ],
            max_rounds=4,
        )
        assert board.get_task("t2").status == "cancelled"
        assert any(e["type"] == "task.cancelled" for e in board.events)
        assert out["accepted"] is False


class TestFailureAndStall:
    def test_failed_task_marks_dependents_skipped_and_emits_stalled(self) -> None:
        async def boom(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            raise RuntimeError("模型挂了")

        async def ok(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="独立任务成功")

        board = TaskBoard("问题")
        out = _run(
            board,
            [
                _FnAgent(_profile("bad", {"a", "b"}), boom),
                _FnAgent(_profile("good", {"good"}), ok),
            ],
            [
                {"kind": "fails", "capability": "a", "title": "失败任务"},
                {"kind": "sibling", "capability": "good", "title": "独立任务"},
                {"kind": "dependent", "capability": "b", "title": "依赖失败任务", "depends_on": ("t1",)},
            ],
            max_rounds=4,
        )
        assert board.get_task("t1").status == "failed"
        assert "模型挂了" in board.get_task("t1").error
        assert board.get_task("t2").status == "done"
        assert board.get_task("t3").status == "skipped"
        types = [e["type"] for e in board.events]
        assert "task.failed" in types and "run.stalled" in types
        assert out["accepted"] is False

    def test_unclaimed_task_is_skipped(self) -> None:
        async def ok(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="ok")

        board = TaskBoard("问题")
        out = _run(
            board,
            [_FnAgent(_profile("a", {"known"}), ok)],
            [{"kind": "orphan", "capability": "nobody", "title": "无人能接"}],
        )
        task = board.tasks[0]
        assert task.status == "skipped" and "没有 Agent" in task.detail
        assert any(e["type"] == "task.unclaimed" for e in board.events)
        assert out["accepted"] is False


class TestBoardPrimitives:
    def test_max_tasks_rejects_extra_publish(self) -> None:
        board = TaskBoard("问题", max_tasks=1)
        first = board.publish("k", "c")
        second = board.publish("k2", "c")
        assert first is not None and second is None
        assert any(e["type"] == "task.rejected" for e in board.events)

    def test_event_sink_error_does_not_break_run(self) -> None:
        def sink(event: dict[str, Any]) -> None:
            raise RuntimeError("消费者异常")

        async def handle(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="ok")

        board = TaskBoard("问题", on_event=sink)
        out = _run(board, [_FnAgent(_profile("a", {"c"}), handle)], [{"kind": "k", "capability": "c"}])
        assert out["accepted"] is True and len(board.events) >= 5

    def test_flags_and_artifacts_helpers(self) -> None:
        board = TaskBoard("问题")
        board.put("x", 1)
        board.set_flag("seen", True)
        assert board.has("x") and board.get("x") == 1 and board.get("missing") is None
        assert board.flag("seen") is True and board.flag("nope", "d") == "d"
        with pytest.raises(KeyError):
            board.get_task("t999")
        assert board.cancel_pending("停") == 0

    def test_invalid_arguments(self) -> None:
        board = TaskBoard("问题")
        with pytest.raises(ValueError):
            _run(board, [], [])
        with pytest.raises(ValueError):
            _run(board, [_FnAgent(_profile("a", {"c"}), lambda t, b, c: AgentOutput(summary="x"))], [], max_rounds=0)


class TestTimeoutAndRetry:
    def test_timeout_fails_task_refunds_budget_and_skips_dependents(self) -> None:
        async def hang(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            await asyncio.sleep(0.05)
            return AgentOutput(summary="太慢")

        agent = _FnAgent(_profile("slow", {"cap"}, cost=2), hang)
        board = TaskBoard("问题", budget_limit=4)
        out = _run(
            board,
            [agent],
            [
                {"kind": "slow", "capability": "cap", "title": "超时任务"},
                {
                    "kind": "after",
                    "capability": "cap",
                    "title": "后续任务",
                    "depends_on": ("t1",),
                },
            ],
            task_timeout=0.01,
            max_attempts=1,
            max_rounds=3,
        )
        task = board.get_task("t1")
        assert task.status == "failed" and "超时" in task.error
        assert task.attempts == 1 and task.cost == 0
        assert board.budget.used == 0 and out["budget"] == {"used": 0, "limit": 4}
        dependent = board.get_task("t2")
        assert dependent.status == "skipped" and "t1" in dependent.detail
        assert out["accepted"] is False

    def test_retry_then_success_recharges_budget_once(self) -> None:
        calls = {"n": 0}

        async def flaky(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("上游抖动")
            return AgentOutput(summary="重试成功")

        agent = _FnAgent(_profile("model", {"cap"}, cost=1), flaky)
        board = TaskBoard("问题", budget_limit=2)
        out = _run(board, [agent], [{"kind": "k", "capability": "cap", "title": "模型任务"}], max_attempts=2)
        task = board.tasks[0]
        assert calls["n"] == 2 and task.attempts == 2 and task.status == "done"
        assert task.summary == "重试成功" and task.cost == 1
        assert board.budget.used == 1 and out["budget"] == {"used": 1, "limit": 2}
        retries = [e for e in board.events if e["type"] == "task.retry"]
        assert len(retries) == 1 and retries[0]["attempt"] == 1
        assert "上游抖动" in retries[0]["error"]
        assert out["accepted"] is True

    def test_retry_exhausted_fails_without_budget_leak(self) -> None:
        calls = {"n": 0}

        async def boom(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            calls["n"] += 1
            raise RuntimeError("模型挂了")

        agent = _FnAgent(_profile("model", {"cap"}, cost=1), boom)
        board = TaskBoard("问题", budget_limit=3)
        out = _run(board, [agent], [{"kind": "k", "capability": "cap", "title": "模型任务"}], max_attempts=2)
        task = board.tasks[0]
        assert calls["n"] == 2 and task.attempts == 2 and task.status == "failed"
        assert "模型挂了" in task.error and task.cost == 0
        assert board.budget.used == 0 and out["budget"] == {"used": 0, "limit": 3}
        assert len([e for e in board.events if e["type"] == "task.retry"]) == 1
        assert out["accepted"] is False

    def test_max_attempts_must_be_positive(self) -> None:
        async def ok(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="ok")

        with pytest.raises(ValueError):
            _run(
                TaskBoard("问题"),
                [_FnAgent(_profile("a", {"c"}), ok)],
                [{"kind": "k", "capability": "c"}],
                max_attempts=0,
            )


class TestVetoConcurrency:
    def test_veto_cancels_running_sibling_and_refunds_budget(self) -> None:
        finished = {"slow": False}

        async def veto(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            return AgentOutput(summary="命中风险", approved=False, veto="命中风险词")

        async def slow(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            await asyncio.sleep(0.5)
            finished["slow"] = True
            return AgentOutput(summary="不应跑完")

        guardian = _FnAgent(_profile("guardian", {"safety"}, priority=90), veto)
        writer = _FnAgent(_profile("writer", {"write"}, cost=1), slow)
        board = TaskBoard("问题", budget_limit=2)
        out = _run(
            board,
            [guardian, writer],
            [
                {"kind": "check", "capability": "safety", "title": "审查"},
                {"kind": "write_job", "capability": "write", "title": "并发写稿"},
            ],
            max_rounds=3,
        )
        statuses = {t.kind: t.status for t in board.tasks}
        assert statuses == {"check": "done", "write_job": "cancelled"}
        slow_task = next(t for t in board.tasks if t.kind == "write_job")
        assert finished["slow"] is False
        assert slow_task.cost == 0 and "同轮取消" in slow_task.detail
        assert board.budget.used == 0 and out["budget"] == {"used": 0, "limit": 2}
        assert any(
            e["type"] == "task.cancelled" and e["taskId"] == slow_task.id
            for e in board.events
        )
        assert out["vetoed"] is True and out["accepted"] is False


class TestArtifactIsolation:
    def test_concurrent_tasks_keep_their_own_artifacts(self) -> None:
        async def produce(task: Task, board: TaskBoard, ctx: RunContext) -> AgentOutput:
            await asyncio.sleep(0.01)
            return AgentOutput(summary=task.title, artifacts={"evidence": task.kind})

        agent = _FnAgent(_profile("ctx", {"context"}), produce)
        board = TaskBoard("问题")
        out = _run(
            board,
            [agent],
            [
                {"kind": "rules", "capability": "context", "title": "规范检索"},
                {"kind": "archive", "capability": "context", "title": "档案检索"},
            ],
        )
        assert board.get_task_artifact("t1", "evidence") == "rules"
        assert board.get_task_artifact("t2", "evidence") == "archive"
        assert board.artifacts["evidence"] in ("rules", "archive")
        assert board.get_task("t1").artifacts == {"evidence": "rules"}
        assert board.get("evidence") == board.artifacts["evidence"]
        assert out["accepted"] is True
