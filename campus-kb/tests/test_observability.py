"""可观测性测试：按 Agent 模型路由、token 计量、JSONL 运行日志与查询/聚合接口。"""

from __future__ import annotations

import asyncio
import itertools
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import checker
from api import auth, deepseek, multi_agent, observability, runlog
from api.agent_runtime import (
    AgentOutput,
    AgentProfile,
    BaseAgent,
    RunContext,
    Task,
    TaskBoard,
    run_event_driven,
)
from api.main import app


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path))


@pytest.fixture(scope="module")
def rules() -> list[dict[str, Any]]:
    return checker.load_rules()[0]


MOCK = deepseek.Settings(ai_provider="mock", embedding="off")


# ---------------------------------------------------------------- token 估算与路由


class TestTokenEstimateAndRouter:
    def test_estimate_tokens_mixed_text(self) -> None:
        assert deepseek.estimate_tokens("") == 0
        assert deepseek.estimate_tokens("你好世界") == 4
        assert deepseek.estimate_tokens("abcd") == 1
        usage = deepseek.estimate_usage(
            [{"role": "system", "content": "规则"}, {"role": "user", "content": "你好"}],
            "回答",
        )
        assert usage["promptTokens"] > 0 and usage["completionTokens"] > 0
        assert usage["totalTokens"] == usage["promptTokens"] + usage["completionTokens"]

    def test_router_parses_env_overrides(self) -> None:
        cfg = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="deepseek-chat")
        router = deepseek.build_model_router(
            cfg,
            env={
                "CAMPUS_AGENT_MODELS": "writer=deepseek-reasoner, responder=deepseek-chat",
                "CAMPUS_AGENT_TEMPERATURES": "writer=0.8,Responder=0.2",
                "CAMPUS_AGENT_MAX_TOKENS": "writer=2000",
            },
        )
        writer = router.resolve("writer")
        assert writer.model == "deepseek-reasoner"
        assert writer.temperature == 0.8 and writer.max_tokens == 2000
        responder = router.resolve("responder")
        assert responder.model == "deepseek-chat" and responder.temperature == 0.2
        assert responder.max_tokens is None
        # 未配置的 Agent 走全局默认
        plain = router.resolve("interpreter")
        assert plain.model == "" and plain.temperature is None and plain.max_tokens is None
        snap = router.snapshot()
        assert snap["defaultModel"] == "deepseek-chat"
        assert snap["agents"]["writer"] == {
            "model": "deepseek-reasoner", "temperature": 0.8, "maxTokens": 2000
        }

    def test_router_ignores_invalid_values(self) -> None:
        cfg = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="deepseek-chat")
        router = deepseek.build_model_router(
            cfg,
            env={
                "CAMPUS_AGENT_MODELS": "writer",
                "CAMPUS_AGENT_TEMPERATURES": "writer=9,responder=abc",
                "CAMPUS_AGENT_MAX_TOKENS": "writer=0,responder=-5,post=500",
            },
        )
        writer = router.resolve("writer")
        assert writer.model == "" and writer.temperature is None and writer.max_tokens is None
        responder = router.resolve("responder")
        assert responder.temperature is None and responder.max_tokens is None
        assert router.resolve("post").max_tokens == 500


# ---------------------------------------------------------------- 模型调用层用量采集


class _UsageResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


class _UsageClient:
    def __init__(self, response: _UsageResponse) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def post(self, url: str, **kwargs: Any) -> _UsageResponse:
        self.calls.append({"url": url, "json": kwargs.get("json")})
        return self.response


class TestChatUsage:
    def test_override_and_usage_from_response(self) -> None:
        cfg = deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="deepseek-chat")
        client = _UsageClient(
            _UsageResponse(
                {
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }
            )
        )
        records: list[dict[str, Any]] = []

        async def run() -> dict[str, Any]:
            with (
                observability.usage_scope(records.append),
                observability.model_scope(
                    {"model": "deepseek-reasoner", "temperature": 0.7, "maxTokens": 512}
                ),
            ):
                return await deepseek.chat(
                    cfg, [{"role": "user", "content": "hi"}], client=client  # type: ignore[arg-type]
                )

        message = asyncio.run(run())
        payload = client.calls[0]["json"]
        assert payload["model"] == "deepseek-reasoner"
        assert payload["temperature"] == 0.7 and payload["max_tokens"] == 512
        assert message["model"] == "deepseek-reasoner"
        assert message["usage"] == {"promptTokens": 10, "completionTokens": 5, "totalTokens": 15}
        assert records == [
            {
                "model": "deepseek-reasoner",
                "provider": "deepseek",
                "promptTokens": 10,
                "completionTokens": 5,
                "totalTokens": 15,
                "estimated": False,
            }
        ]
        # 作用域退出后恢复：没有覆盖、上报不再有接收方
        assert observability.current_model_override() == {}
        observability.report_usage({"totalTokens": 99})
        assert len(records) == 1

    def test_missing_usage_falls_back_to_estimate(self) -> None:
        cfg = deepseek.Settings(deepseek_api_key="sk-test")
        client = _UsageClient(_UsageResponse({"choices": [{"message": {"content": "ok"}}]}))
        records: list[dict[str, Any]] = []

        async def run() -> dict[str, Any]:
            with observability.usage_scope(records.append):
                return await deepseek.chat(
                    cfg, [{"role": "user", "content": "hi"}], client=client  # type: ignore[arg-type]
                )

        message = asyncio.run(run())
        assert message["usage"]["totalTokens"] > 0
        assert records[0]["estimated"] is True
        assert records[0]["totalTokens"] == message["usage"]["totalTokens"]

    def test_mock_reports_estimated_usage_for_chat_and_stream(self) -> None:
        records: list[dict[str, Any]] = []

        async def run_chat() -> dict[str, Any]:
            with observability.usage_scope(records.append):
                return await deepseek.chat(
                    MOCK, [{"role": "user", "content": "你好"}]
                )

        message = asyncio.run(run_chat())
        assert message["model"] == "mock"
        assert message["usage"]["totalTokens"] > 0
        assert records[-1]["model"] == "mock" and records[-1]["estimated"] is True

        async def run_stream() -> list[dict[str, Any]]:
            with observability.usage_scope(records.append):
                return [d async for d in deepseek.stream_chat(MOCK, [{"role": "user", "content": "你好"}])]

        chunks = asyncio.run(run_stream())
        assert chunks and records[-1]["model"] == "mock" and records[-1]["totalTokens"] > 0


# ---------------------------------------------------------------- 运行时任务计量


class _MeterAgent(BaseAgent):
    def __init__(
        self,
        name: str,
        capability: str,
        usage: dict[str, Any],
        seen: list[dict[str, Any]],
        *,
        model: str = "deepseek-reasoner",
        delay: float = 0.0,
    ) -> None:
        self.profile = AgentProfile(
            name=name,
            role="测试",
            description=name,
            capabilities=frozenset({capability}),
            model=model,
            temperature=0.6,
            max_tokens=256,
        )
        self._usage = usage
        self._seen = seen
        self._delay = delay

    async def handle(self, task: Task, board: TaskBoard, context: RunContext) -> AgentOutput:
        self._seen.append(
            {"taskId": task.id, "override": observability.current_model_override()}
        )
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._usage:
            observability.report_usage(self._usage)
        return AgentOutput(summary="完成")


class TestRuntimeMetering:
    def test_usage_and_scope_attributed_to_task_and_agent(self) -> None:
        seen: list[dict[str, Any]] = []
        usage = {
            "model": "deepseek-reasoner",
            "provider": "deepseek",
            "promptTokens": 10,
            "completionTokens": 5,
            "totalTokens": 15,
            "estimated": False,
        }
        agent = _MeterAgent("writer", "compose", usage, seen)
        board = TaskBoard("问题")
        out = asyncio.run(
            run_event_driven(
                board,
                [agent],
                initial_tasks=[{"kind": "write", "capability": "compose", "title": "写"}],
                context=RunContext(question="问题", rules=[]),
            )
        )
        assert out["accepted"] is True
        assert seen[0]["override"] == {
            "model": "deepseek-reasoner", "temperature": 0.6, "maxTokens": 256
        }
        task = board.tasks[0]
        assert task.tokens == 15 and task.model == "deepseek-reasoner"
        assert task.duration_ms >= 0
        assert board.tokens == {"promptTokens": 10, "completionTokens": 5, "totalTokens": 15}
        assert board.usage[0]["taskId"] == task.id and board.usage[0]["agent"] == "writer"
        events = [e for e in board.events if e["type"] == "model.usage"]
        assert len(events) == 1
        assert events[0]["model"] == "deepseek-reasoner" and events[0]["totalTokens"] == 15
        assert events[0]["actor"] == "writer" and events[0]["taskId"] == task.id
        snapshot = out["snapshot"]
        assert snapshot["tokens"] == board.tokens
        assert snapshot["usage"][0]["agent"] == "writer"
        assert snapshot["tasks"][0]["tokens"] == 15
        # 任务结束后的外层上下文没有残留覆盖
        assert observability.current_model_override() == {}

    def test_concurrent_tasks_keep_usage_isolated(self) -> None:
        seen: list[dict[str, Any]] = []
        usage_a = {"model": "m-a", "promptTokens": 3, "completionTokens": 2, "totalTokens": 5}
        usage_b = {"model": "m-b", "promptTokens": 7, "completionTokens": 4, "totalTokens": 11}
        agent_a = _MeterAgent("a", "cap-a", usage_a, seen, model="m-a", delay=0.01)
        agent_b = _MeterAgent("b", "cap-b", usage_b, seen, model="m-b", delay=0.01)
        board = TaskBoard("问题")
        out = asyncio.run(
            run_event_driven(
                board,
                [agent_a, agent_b],
                initial_tasks=[
                    {"kind": "ka", "capability": "cap-a", "title": "A"},
                    {"kind": "kb", "capability": "cap-b", "title": "B"},
                ],
                context=RunContext(question="问题", rules=[]),
            )
        )
        assert out["accepted"] is True
        by_kind = {t.kind: t for t in board.tasks}
        assert by_kind["ka"].tokens == 5 and by_kind["ka"].model == "m-a"
        assert by_kind["kb"].tokens == 11 and by_kind["kb"].model == "m-b"
        assert {u["agent"]: u["totalTokens"] for u in board.usage} == {"a": 5, "b": 11}
        assert board.tokens["totalTokens"] == 16
        # 并发任务各自看到的模型覆盖不串
        overrides = {item["taskId"]: item["override"]["model"] for item in seen}
        assert overrides[by_kind["ka"].id] == "m-a"
        assert overrides[by_kind["kb"].id] == "m-b"


# ---------------------------------------------------------------- JSONL 运行日志


class TestRunLog:
    def test_roundtrip_and_validation(self) -> None:
        runlog.start_run(
            "ma-1", question="你好", runtime="event_driven_multi_agent", model="mock",
            agents=[{"name": "interpreter"}], budget=4, max_rounds=12,
        )
        runlog.append_event("ma-1", {"seq": 1, "type": "task.completed", "actor": "writer"})
        runlog.finish_run(
            "ma-1",
            {
                "accepted": True, "rounds": 2, "tokens": {"totalTokens": 15},
                "usage": [{"agent": "writer", "model": "mock", "totalTokens": 15}],
                "durationMs": 123, "intent": {"kind": "write"},
            },
        )
        record = runlog.load_run("ma-1")
        assert record is not None
        assert record["runId"] == "ma-1" and record["question"] == "你好"
        assert record["budget"] == 4 and record["maxRounds"] == 12
        assert record["events"][0]["type"] == "task.completed"
        assert record["summary"]["accepted"] is True
        assert record["accepted"] is True and record["eventCount"] == 1
        # 落库分列保存：头部 meta、事件 events、汇总 summary
        from api import db, models

        with db.session_scope() as session:
            row = session.get(models.RunLog, "ma-1")
            assert row is not None and row.question == "你好" and row.model == "mock"
            assert row.meta["runId"] == "ma-1"
            assert row.events[0]["type"] == "task.completed"
            assert row.summary is not None and row.summary["accepted"] is True
            assert row.finished_at is not None

        assert runlog.load_run("ma-missing") is None
        with pytest.raises(ValueError):
            runlog.load_run("../evil")
        with pytest.raises(ValueError):
            runlog.append_event("a/b", {"type": "x"})

    def test_missing_meta_row_is_skipped(self) -> None:
        from api import db, models

        with db.session_scope() as session:
            session.add(
                models.RunLog(
                    run_id="ma-corrupt",
                    meta={"runId": "ma-corrupt", "at": 1, "question": ""},
                    events=[{"seq": 1, "type": "run.started"}],
                    event_count=1,
                    started_at=1,
                )
            )
            session.add(models.RunLog(run_id="ma-empty", meta={}, events=[{"seq": 1}], event_count=1))
        record = runlog.load_run("ma-corrupt")
        assert record is not None and record["eventCount"] == 1
        assert record["summary"] is None and record["accepted"] is False
        assert runlog.load_run("ma-empty") is None

    def test_list_order_and_stats_aggregation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        tick = itertools.count(1000, 10)
        monkeypatch.setattr(runlog, "_now_ms", lambda: next(tick))

        runlog.start_run("run-a", question="写", runtime="r", model="m1")
        runlog.append_event("run-a", {"seq": 1, "type": "task.completed"})
        runlog.finish_run(
            "run-a",
            {
                "accepted": True, "rounds": 2, "durationMs": 120,
                "tokens": {"promptTokens": 10, "completionTokens": 5, "totalTokens": 15},
                "usage": [{"agent": "writer", "model": "m1", "promptTokens": 10, "completionTokens": 5, "totalTokens": 15}],
                "intent": {"kind": "write"}, "vetoed": False, "error": None,
            },
        )
        runlog.start_run("run-b", question="聊", runtime="r", model="m1")
        runlog.finish_run(
            "run-b",
            {
                "accepted": False, "error": "上游失败", "vetoed": True, "rounds": 1,
                "durationMs": 60,
                "tokens": {"promptTokens": 4, "completionTokens": 1, "totalTokens": 5},
                "usage": [{"agent": "responder", "model": "m1", "promptTokens": 4, "completionTokens": 1, "totalTokens": 5}],
                "intent": {"kind": "chat"},
            },
        )
        runlog.start_run("run-c", question="未收尾", runtime="r", model="m2")
        runlog.append_event(
            "run-c",
            {
                "seq": 1, "type": "model.usage", "actor": "writer", "model": "m2",
                "promptTokens": 100, "completionTokens": 20, "totalTokens": 120,
            },
        )

        listed = runlog.list_runs(limit=10)
        assert [x["runId"] for x in listed] == ["run-c", "run-b", "run-a"]
        assert listed[0]["accepted"] is False and listed[0]["eventCount"] == 1
        assert listed[2]["intentKind"] == "write" and listed[2]["durationMs"] == 120

        stats = runlog.stats()
        assert stats["totalRuns"] == 3
        assert stats["acceptedRuns"] == 1
        assert stats["acceptanceRate"] == 0.3333
        assert stats["vetoedRuns"] == 1
        assert stats["unfinishedRuns"] == 2  # run-b 报错 + run-c 未收尾
        assert stats["avgRounds"] == 1.0
        assert stats["avgDurationMs"] == 60
        assert stats["eventCount"] == 2
        assert stats["tokens"] == {"promptTokens": 114, "completionTokens": 26, "totalTokens": 140}
        assert stats["byAgent"]["writer"]["calls"] == 2
        assert stats["byAgent"]["writer"]["totalTokens"] == 135
        assert stats["byAgent"]["responder"]["totalTokens"] == 5
        assert stats["byModel"]["m1"]["calls"] == 2
        assert stats["byModel"]["m2"]["totalTokens"] == 120
        assert stats["byIntent"] == {"chat": 1, "unknown": 1, "write": 1}


# ---------------------------------------------------------------- 多 Agent 集成与接口


def _run(question: str, **kwargs: Any) -> dict[str, Any]:
    return asyncio.run(multi_agent.run_multi_agent(question, checker.load_rules()[0], settings=MOCK, **kwargs))


class TestMultiAgentObservability:
    def test_chat_run_records_usage_and_jsonl(self, rules: list[dict[str, Any]]) -> None:
        res = _run("你好，你能做什么")
        assert res["accepted"] is True and res["intent"]["kind"] == "chat"
        assert res["usage"], "自由问答应记录一次模型调用"
        entry = res["usage"][0]
        assert entry["agent"] == "responder" and entry["model"] == "mock"
        assert entry["provider"] == "mock" and entry["estimated"] is True
        assert entry["totalTokens"] > 0
        assert res["tokens"]["totalTokens"] == entry["totalTokens"]
        assert res["durationMs"] >= 0

        task = next(t for t in res["board"]["tasks"] if t["kind"] == "respond")
        assert task["tokens"] == entry["totalTokens"] and task["model"] == "mock"
        assert any(e["type"] == "model.usage" for e in res["board"]["events"])

        record = runlog.load_run(res["runId"])
        assert record is not None
        assert record["question"] == "你好，你能做什么"
        assert record["runtime"] == "event_driven_multi_agent"
        assert record["eventCount"] == len(res["board"]["events"])
        assert record["summary"]["accepted"] is True
        assert record["summary"]["tokens"] == res["tokens"]
        assert record["summary"]["usage"] == res["usage"]
        assert record["summary"]["intent"]["kind"] == "chat"

    def test_runs_api_list_detail_stats_and_errors(self, rules: list[dict[str, Any]]) -> None:
        res = _run("你好，你能做什么")
        run_id = res["runId"]

        client = TestClient(app)
        client.headers["Authorization"] = "Bearer x"
        listed = client.get("/api/runs").json()
        assert listed["total"] == 1
        assert listed["items"][0]["runId"] == run_id
        assert listed["items"][0]["tokens"]["totalTokens"] > 0

        detail = client.get(f"/api/runs/{run_id}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["runId"] == run_id
        assert body["summary"]["accepted"] is True
        assert len(body["events"]) == len(res["board"]["events"])

        stats = client.get("/api/runs/stats").json()
        assert stats["totalRuns"] == 1 and stats["acceptedRuns"] == 1
        assert stats["tokens"] == res["tokens"]
        assert stats["byAgent"]["responder"]["calls"] == 1
        assert stats["byIntent"] == {"chat": 1}

        assert client.get("/api/runs/ma-missing").status_code == 404
        assert client.get("/api/runs/bad.id").status_code == 400

        original = auth.token_email
        auth.token_email = lambda token: None
        try:
            anon = TestClient(app)
            assert anon.get("/api/runs").status_code == 401
            assert anon.get("/api/runs/stats").status_code == 401
            assert anon.get(f"/api/runs/{run_id}").status_code == 401
        finally:
            auth.token_email = original

    def test_agent_model_routing_end_to_end(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAMPUS_AGENT_MODELS", "writer=deepseek-reasoner,responder=deepseek-chat")
        monkeypatch.setenv("CAMPUS_AGENT_TEMPERATURES", "writer=0.8")
        monkeypatch.setenv("CAMPUS_AGENT_MAX_TOKENS", "writer=2000")
        res = _run("你好，你能做什么")
        agents = {a["name"]: a for a in res["agents"]}
        assert agents["writer"]["model"] == "deepseek-reasoner"
        assert agents["writer"]["temperature"] == 0.8 and agents["writer"]["maxTokens"] == 2000
        assert agents["responder"]["model"] == "deepseek-chat"
        assert agents["interpreter"]["model"] == "mock"  # 未配置的 Agent 用默认模型

        reg = multi_agent.registry()
        assert reg["models"]["agents"]["writer"]["model"] == "deepseek-reasoner"
        writer_info = next(a for a in reg["agents"] if a["name"] == "writer")
        assert writer_info["model"] == "deepseek-reasoner"

    def test_exception_finishes_runlog_with_error(
        self, monkeypatch: pytest.MonkeyPatch, rules: list[dict[str, Any]]
    ) -> None:
        async def boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("调度器崩了")

        monkeypatch.setattr(multi_agent, "run_event_driven", boom)
        with pytest.raises(RuntimeError, match="调度器崩了"):
            _run("你好，你能做什么")
        runs = runlog.list_runs(limit=5)
        assert len(runs) == 1
        record = runlog.load_run(runs[0]["runId"])
        assert record is not None
        assert record["summary"]["accepted"] is False
        assert record["summary"]["error"] == "调度器崩了"
        assert record["accepted"] is False
