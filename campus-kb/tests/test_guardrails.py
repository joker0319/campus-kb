"""安全与契约加固测试：产物契约、输出安全扩面、PII 脱敏、token 预算。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

import checker
from api import artifacts, compose, deepseek, multi_agent, observability, privacy, runlog
from api.agent_runtime import (
    AgentOutput,
    AgentProfile,
    BaseAgent,
    RunContext,
    Task,
    TaskBoard,
    run_event_driven,
)

MOCK = deepseek.Settings(ai_provider="mock", embedding="off")


@pytest.fixture(scope="module")
def rules() -> list[dict[str, Any]]:
    return checker.load_rules()[0]


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path))


def _run(question: str, rules: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
    return asyncio.run(multi_agent.run_multi_agent(question, rules, settings=MOCK, **kwargs))


def _draft_result(
    error_count: int = 0,
    *,
    title: str = "测试稿",
    markdown: str | None = None,
) -> dict[str, Any]:
    findings = [
        {"ruleId": "NAME-001", "line": 1, "severity": "error", "message": "校名未用全称", "suggestion": "写全称"}
        for _ in range(error_count)
    ]
    counts = {"total": error_count, "error": error_count, "warn": 0, "info": 0}
    return {
        "topic": "测试选题",
        "article": {
            "title": title,
            "lead": "",
            "sections": [{"heading": "", "paragraphs": [{"text": "正文。", "cites": []}]}],
            "imageSuggestions": [],
        },
        "markdown": markdown if markdown is not None else f"# {title}\n\n正文。",
        "html": "",
        "plain": "",
        "platform": {"id": "wechat", "name": "微信公众号"},
        "sources": [],
        "rules": [],
        "meta": {"terms": [], "scanned": 0, "mode": "grounded"},
        "citations": {"mode": "grounded", "paragraphCount": 1, "generalParagraphs": 0, "grounded": True},
        "review": {"counts": counts, "findings": findings},
        "style": {"id": "news", "name": "新闻动态", "label": "新闻动态"},
        "figures": [],
        "model": "mock",
    }


# ---------------------------------------------------------------- 产物契约


class TestArtifactContracts:
    def test_valid_artifacts_pass(self) -> None:
        payload = {
            "intent": {
                "kind": "rules", "label": "规范查询", "reason": "命中",
                "confidence": 1.0, "params": {"keyword": "标点"}, "followup": False,
            },
            "safety.input": {"blocked": False, "hits": []},
            "safety.output": {"blocked": True, "hits": [{"category": "sensitivity", "rule": "x", "message": "y"}]},
            "evidence": {"kind": "rules", "taskKind": "context.rules", "structured": {"items": []}, "text": "ok"},
            "draft": _draft_result(0),
            "review": {"counts": {"total": 0, "error": 0, "warn": 0, "info": 0}, "items": []},
            "reply": {"answer": "已生成", "kind": "write"},
            "plan": {"kind": "plan", "title": "策划", "markdown": "# 策划"},
            "revision": {"before": {"error": 1}, "after": {"error": 0}, "instruction": "修订"},
            "figures": [{"caption": "校园现场"}],
            "revisionError": "改稿超时",
            "customFuture": {"anything": 1},  # 未登记产物不拦，向后兼容
        }
        artifacts.validate_artifacts(payload)
        artifacts.validate_artifacts(None)

    @pytest.mark.parametrize(
        ("name", "value", "needle"),
        [
            ("intent", {"label": "缺 kind", "reason": "x"}, "kind"),
            ("intent", {"kind": "nope", "label": "x", "reason": "y"}, "kind"),
            ("safety.input", {"hits": []}, "blocked"),
            ("evidence", {"text": "缺 structured"}, "structured"),
            ("draft", {"markdown": "# 只有 markdown"}, "article"),
            ("review", {"findings": []}, "counts"),
            ("reply", {"kind": "chat"}, "answer"),
            ("plan", {"title": "缺 markdown"}, "markdown"),
            ("revision", {"before": []}, "before"),
            ("figures", "not-a-list", "figures"),
            ("figures", ["not-a-dict"], "figures"),
            ("revisionError", 123, "revisionError"),
        ],
    )
    def test_invalid_artifact_rejected(self, name: str, value: Any, needle: str) -> None:
        with pytest.raises(artifacts.ArtifactContractError) as exc:
            artifacts.validate_artifacts({name: value})
        message = str(exc.value)
        assert name in message and "不符合契约" in message and needle in message

    def test_runtime_fails_task_and_retries_on_contract_violation(self) -> None:
        class BadAgent(BaseAgent):
            profile = AgentProfile(
                name="bad", role="测试", description="", capabilities=frozenset({"x"})
            )

            def __init__(self) -> None:
                self.calls = 0

            async def handle(self, task: Task, board: TaskBoard, context: RunContext) -> AgentOutput:
                self.calls += 1
                return AgentOutput(summary="完成", artifacts={"intent": {"kind": "unknown"}})

        board = TaskBoard("q", artifact_validator=artifacts.validate_artifacts)
        agent = BadAgent()
        out = asyncio.run(
            run_event_driven(
                board,
                [agent],
                initial_tasks=[{"kind": "understand", "capability": "x", "title": "理解"}],
                max_attempts=2,
            )
        )
        task = board.tasks[0]
        assert task.status == "failed"
        assert "不符合契约" in task.error and "intent" in task.error
        assert task.attempts == 2 and agent.calls == 2
        assert out["accepted"] is False
        assert any(e["type"] == "task.retry" for e in board.events)

    def test_runtime_without_validator_keeps_legacy_behavior(self) -> None:
        class LooseAgent(BaseAgent):
            profile = AgentProfile(
                name="loose", role="测试", description="", capabilities=frozenset({"x"})
            )

            async def handle(self, task: Task, board: TaskBoard, context: RunContext) -> AgentOutput:
                return AgentOutput(summary="完成", artifacts={"intent": {"kind": "legacy-dict"}})

        board = TaskBoard("q")
        asyncio.run(
            run_event_driven(
                board,
                [LooseAgent()],
                initial_tasks=[{"kind": "understand", "capability": "x", "title": "理解"}],
            )
        )
        assert board.tasks[0].status == "done"

    def test_multi_agent_broken_draft_fails_at_source(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def broken_compose(topic: str, r: list[dict], **kwargs: Any) -> dict[str, Any]:
            return {"topic": topic, "markdown": "# 缺 article 的坏稿"}

        monkeypatch.setattr(compose, "compose_article", broken_compose)
        res = _run("写一篇科研进展推文", rules)
        assert res["accepted"] is False
        assert "draft" not in res
        task = next(t for t in res["board"]["tasks"] if t["kind"] == "compose.article")
        assert task["status"] == "failed"
        assert "不符合契约" in task["error"] and "draft" in task["error"]
        assert task["attempts"] == 2


# ---------------------------------------------------------------- 输出安全扩面


class TestOutputSafetyScanScope:
    def test_output_text_collects_sources_figures_reply_and_history(self) -> None:
        board = TaskBoard("q")
        board.history = [
            {"role": "user", "content": "用户此前说过的话"},
            {"role": "assistant", "content": "助手上一轮的回复"},
        ]
        board.put("draft", {
            "markdown": "成稿正文",
            "sources": [{"text": "素材原文"}],
            "figures": [{"caption": "草稿图注"}],
        })
        board.put("figures", [{"caption": "配图图注"}])
        board.put("plan", {"markdown": "策划内容"})
        board.put("reply", {"answer": "回复内容"})
        text = multi_agent._output_text(board)
        for needle in ("成稿正文", "素材原文", "草稿图注", "配图图注", "策划内容", "回复内容", "助手上一轮的回复"):
            assert needle in text
        assert "用户此前说过的话" not in text

    def test_output_safety_blocks_unsafe_source_text(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_compose(topic: str, r: list[dict], **kwargs: Any) -> dict[str, Any]:
            res = _draft_result(0, markdown="# 安全稿\n\n正文干净。")
            res["sources"] = [{"ref": "A1", "text": "素材里出现分裂国家表述", "file": "x.txt", "line": 1}]
            return res

        monkeypatch.setattr(compose, "compose_article", fake_compose)
        monkeypatch.setattr(compose, "attach_figures", lambda article: [])
        res = _run("写一篇科研进展推文", rules)
        assert res["accepted"] is False
        assert "输出安全审查" in res["answer"]
        assert "draft" not in res
        safety = (res["board"].get("events") or [])
        assert any(e["type"] == "run.vetoed" for e in safety)

    def test_output_safety_blocks_unsafe_figure_caption(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_compose(topic: str, r: list[dict], **kwargs: Any) -> dict[str, Any]:
            return _draft_result(0, markdown="# 安全稿\n\n正文干净。")

        monkeypatch.setattr(compose, "compose_article", fake_compose)
        monkeypatch.setattr(
            compose, "attach_figures",
            lambda article: [{"sectionIndex": 0, "sectionHeading": "", "caption": "图注含分裂国家字样"}],
        )
        res = _run("写一篇科研进展推文", rules)
        assert res["accepted"] is False and "输出安全审查" in res["answer"]

    def test_output_safety_blocks_unsafe_history_reply(
        self, rules: list[dict[str, Any]]
    ) -> None:
        history = [
            {"role": "user", "content": "标点规范？"},
            {"role": "assistant", "content": "上一轮回复里带了分裂国家字样"},
        ]
        res = _run("标点规范？", rules, history=history)
        assert res["accepted"] is False
        assert "safety.output" in res["board"]["artifacts"]
        assert "safety.output" in res["answer"] or "输出安全审查" in res["answer"]


# ---------------------------------------------------------------- PII 脱敏


class TestPrivacy:
    def test_masks_phone_email_id_and_bank_card(self) -> None:
        text = (
            "手机 13812345678，邮箱 zhangsan@example.com，"
            "身份证 110105199003071234，银行卡 6222021234567890123。"
        )
        out = privacy.sanitize_text(text)
        assert "138****5678" in out and "13812345678" not in out
        assert "z***@example.com" in out and "zhangsan@example.com" not in out
        assert "[身份证已脱敏]" in out and "110105199003071234" not in out
        assert "6222********0123" in out and "6222021234567890123" not in out

    def test_keeps_normal_numbers_and_text(self) -> None:
        text = "2026-12-28 17:30 发布 3 条选题，规则 PUNCT-001，编号 2023123456789。"
        assert privacy.sanitize_text(text) == text
        assert privacy.has_pii(text) is False
        assert privacy.has_pii("电话 13812345678")

    def test_switch_off_returns_original(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAMPUS_PRIVACY_SANITIZE", "0")
        assert privacy.enabled() is False
        assert privacy.sanitize_text("13812345678") == "13812345678"
        monkeypatch.delenv("CAMPUS_PRIVACY_SANITIZE")
        assert privacy.enabled() is True

    def test_sanitize_obj_nested(self) -> None:
        payload = {"a": "13812345678", "b": ["a@b.com", 3], "c": {"d": "110105199003071234"}}
        out = privacy.sanitize_obj(payload)
        assert out == {
            "a": "138****5678",
            "b": ["a***@b.com", 3],
            "c": {"d": "[身份证已脱敏]"},
        }
        assert payload["a"] == "13812345678"  # 不修改原对象

    def test_runlog_sanitizes_question_events_and_summary(self, tmp_path) -> None:
        runlog.start_run(
            "ma-pii",
            question="联系 13812345678 或 zhangsan@example.com",
            runtime="r",
            model="m",
        )
        runlog.append_event(
            "ma-pii",
            {"seq": 1, "type": "task.completed", "message": "核对证件 110105199003071234 通过"},
        )
        runlog.finish_run(
            "ma-pii",
            {"accepted": False, "veto": {"reason": "卡号 6222021234567890123 需脱敏"}},
        )
        import json

        from api import db, models

        with db.session_scope() as session:
            row = session.get(models.RunLog, "ma-pii")
            assert row is not None
            raw = json.dumps(
                {"meta": row.meta, "events": row.events, "summary": row.summary}, ensure_ascii=False
            )
        for secret in ("13812345678", "zhangsan@example.com", "110105199003071234", "6222021234567890123"):
            assert secret not in raw
        record = runlog.load_run("ma-pii")
        assert "138****5678" in record["question"] and "z***@example.com" in record["question"]
        assert "[身份证已脱敏]" in record["events"][0]["message"]
        assert "6222********0123" in record["summary"]["veto"]["reason"]

    def test_chat_history_and_brief_sanitized_before_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[dict[str, Any]] = []

        async def fake_chat(cfg: Any, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
            captured.extend(messages)
            return {"content": "好的"}

        monkeypatch.setattr(deepseek, "chat", fake_chat)
        history = [
            {"role": "user", "content": "联系人 13812345678"},
            {"role": "assistant", "content": "邮箱 a@b.com"},
        ]
        res = _run(
            "第 2 点展开",
            [],
            history=history,
            brief="摘要里提到证件 110105199003071234",
        )
        assert res["accepted"] is True
        joined = json.dumps(captured, ensure_ascii=False)
        assert "13812345678" not in joined and "138****5678" in joined
        assert "a@b.com" not in joined and "a***@b.com" in joined
        assert "110105199003071234" not in joined and "[身份证已脱敏]" in joined

    def test_current_question_not_modified(
        self, rules: list[dict[str, Any]]
    ) -> None:
        # 脱敏只作用于落盘与历史注入；用户当前提问与最终回复不改写
        res = _run("标点规范？", rules, session_id="sess-privacy")
        assert res["answer"]
        assert "13812345678" not in json.dumps(res, ensure_ascii=False)


# ---------------------------------------------------------------- token 预算


class TestTokenBudget:
    def test_default_token_budget_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CAMPUS_MULTI_AGENT_TOKEN_BUDGET", raising=False)
        assert multi_agent.default_token_budget() == 0
        monkeypatch.setenv("CAMPUS_MULTI_AGENT_TOKEN_BUDGET", "2000")
        assert multi_agent.default_token_budget() == 2000
        monkeypatch.setenv("CAMPUS_MULTI_AGENT_TOKEN_BUDGET", "abc")
        assert multi_agent.default_token_budget() == 0

    def test_record_usage_marks_token_shortfall_once(self) -> None:
        board = TaskBoard("q", token_budget=100)
        agent = multi_agent.ResponderAgent()
        task = Task(id="t1", kind="respond", capability="respond")
        board.record_usage(
            task, agent,
            {"model": "m", "promptTokens": 60, "completionTokens": 60, "totalTokens": 120},
        )
        assert board.tokens["totalTokens"] == 120
        assert board.token_shortfall is True and board.token_exhausted() is True
        events = [e for e in board.events if e["type"] == "budget.exhausted"]
        assert len(events) == 1 and events[0]["unit"] == "token"
        assert events[0]["used"] == 120 and events[0]["limit"] == 100
        board.record_usage(
            task, agent,
            {"model": "m", "promptTokens": 10, "completionTokens": 10, "totalTokens": 20},
        )
        assert len([e for e in board.events if e["type"] == "budget.exhausted"]) == 1

    def test_token_budget_disabled_by_default(self) -> None:
        board = TaskBoard("q")
        agent = multi_agent.ResponderAgent()
        task = Task(id="t1", kind="respond", capability="respond")
        board.record_usage(task, agent, {"model": "m", "totalTokens": 999999})
        assert board.token_shortfall is False and board.token_exhausted() is False

    def test_token_budget_skips_further_model_tasks(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_compose(topic: str, r: list[dict], **kwargs: Any) -> dict[str, Any]:
            observability.report_usage(
                {"model": "mock", "promptTokens": 60, "completionTokens": 60, "totalTokens": 120, "estimated": True}
            )
            return _draft_result(1, title="初稿")

        monkeypatch.setattr(compose, "compose_article", fake_compose)
        monkeypatch.setattr(compose, "attach_figures", lambda article: [])
        res = _run("写一篇科研进展推文", rules, token_budget=100)
        assert res["tokenBudget"] == {"used": 120, "limit": 100}
        revise = next(t for t in res["board"]["tasks"] if t["kind"] == "revise.article")
        assert revise["status"] == "skipped" and "token" in revise["detail"]
        assert res["accepted"] is False
        assert any(
            e["type"] == "budget.exhausted" and e.get("unit") == "token"
            for e in res["board"]["events"]
        )
        by_name = {c["name"]: c for c in res["acceptance"]["checks"]}
        assert by_name["预算未耗尽"]["ok"] is False
        assert "token" in by_name["预算未耗尽"]["detail"]

    def test_chat_flow_with_tiny_token_budget_rejected(
        self, rules: list[dict[str, Any]]
    ) -> None:
        res = _run("你好，你能做什么", rules, token_budget=1)
        assert res["tokenBudget"]["limit"] == 1
        assert res["tokenBudget"]["used"] > 1
        assert res["accepted"] is False
        assert any(
            c["name"] == "预算未耗尽" and not c["ok"] for c in res["acceptance"]["checks"]
        )

    def test_default_run_reports_token_budget_zero(
        self, rules: list[dict[str, Any]]
    ) -> None:
        res = _run("标点规范？", rules)
        assert res["tokenBudget"]["limit"] == 0
        assert res["accepted"] is True
