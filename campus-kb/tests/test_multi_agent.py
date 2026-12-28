"""多 Agent 协作（event_driven_multi_agent）测试：意图理解、各业务流程、预算/审查/验收、接口契约。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

import checker
from api import agent as agent_tools
from api import compose, deepseek, memory, multi_agent, risk, skills
from api.main import app

MOCK = deepseek.Settings(ai_provider="mock", embedding="off")


@pytest.fixture(scope="module")
def rules() -> list[dict[str, Any]]:
    return checker.load_rules()[0]


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """运行日志与其它 data/ 文件写到临时目录，避免单测污染本地运行记录。"""
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path))


@pytest.fixture()
def session_tmp(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("CAMPUS_SESSION_DIR", str(tmp_path / "sessions"))
    return tmp_path


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture()
def mock_provider(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CAMPUS_AI_PROVIDER", "mock")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    deepseek.get_settings.cache_clear()
    yield
    deepseek.get_settings.cache_clear()


def _run(question: str, rules: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
    return asyncio.run(multi_agent.run_multi_agent(question, rules, settings=MOCK, **kwargs))


def _draft_result(
    error_count: int = 0,
    *,
    title: str = "测试稿",
    markdown: str | None = None,
    platform: str = "wechat",
) -> dict[str, Any]:
    findings = [
        {"ruleId": "NAME-001", "line": 1, "severity": "error", "message": "校名未用全称", "suggestion": "写全称"}
        for _ in range(error_count)
    ]
    counts = {"total": error_count, "error": error_count, "warn": 0, "info": 0}
    plat = {"id": "wechat", "name": "微信公众号"} if platform == "wechat" else {"id": "xhs", "name": "小红书"}
    return {
        "topic": "测试选题",
        "instruction": "修订指令",
        "article": {
            "title": title,
            "lead": "",
            "sections": [{"heading": "", "paragraphs": [{"text": "正文。", "cites": []}]}],
            "imageSuggestions": [],
        },
        "markdown": markdown if markdown is not None else f"# {title}\n\n正文。",
        "html": "<section>ok</section>",
        "plain": "",
        "platform": plat,
        "sources": [],
        "rules": [],
        "meta": {"terms": [], "scanned": 0, "mode": "grounded"},
        "citations": {"mode": "grounded", "paragraphCount": 1, "generalParagraphs": 0, "grounded": True},
        "review": {"counts": counts, "findings": findings},
        "style": {"id": "news", "name": "新闻动态", "label": "新闻动态"},
        "figures": [],
        "model": "mock",
    }


class TestIntent:
    @pytest.mark.parametrize(
        ("question", "kind"),
        [
            ("标点规范？", "rules"),
            ("校名怎么写", "rules"),
            ("档案里记载了奠基仪式的哪些信息？", "archive"),
            ("开学典礼的时间线", "archive"),
            ("帮我检查这段文字：我校位于东莞,风景优美。", "review"),
            ("帮我检查：我校位于东莞,风景优美。", "review"),
            ("写一篇校园开放日的小红书笔记", "write"),
            ("帮我写一段介绍学校最新科研进展的推文", "write"),
            ("开学内容策划", "plan"),
            ("出3条毕业选题", "plan"),
            ("9 月往年都发了哪些推文", "topics"),
            ("今年还能写什么角度", "topics"),
            ("你好，你能做什么", "chat"),
        ],
    )
    def test_detect_kind(self, question: str, kind: str) -> None:
        intent = multi_agent.detect_intent(question)
        assert intent["kind"] == kind
        assert intent["label"]

    def test_params_extracted(self) -> None:
        write = multi_agent.detect_intent("写一篇校园开放日的小红书笔记")
        assert write["params"]["platform"] == "xhs"
        plan = multi_agent.detect_intent("出3条毕业选题")
        assert plan["params"]["node"] == "毕业" and plan["params"]["count"] == 3
        topics = multi_agent.detect_intent("9 月往年都发了哪些推文")
        assert topics["params"]["month"] == "9月"
        timeline = multi_agent.detect_intent("开学典礼的时间线")
        assert timeline["params"]["timeline"] is True
        archive = multi_agent.detect_intent("档案里记载了奠基仪式")
        assert archive["params"]["timeline"] is False
        rules = multi_agent.detect_intent("标点规范？")
        assert rules["params"]["keyword"] == "标点"

    def test_review_uses_session_draft_for_short_instruction(self) -> None:
        saved = {"result": {"markdown": "# 草稿\n\n我校位于东莞,风景优美。"}}
        intent = multi_agent.detect_intent("帮我检查一下", session_draft=saved)
        assert intent["kind"] == "review"
        assert intent["params"]["fromSession"] is True
        assert "我校位于东莞,风景优美" in intent["params"]["content"]

    def test_review_uses_user_text_when_no_draft(self) -> None:
        intent = multi_agent.detect_intent("帮我检查一下")
        assert intent["kind"] == "review"
        assert intent["params"]["fromSession"] is False
        assert intent["params"]["content"] == "帮我检查一下"


class TestRegistry:
    def test_registry_lists_coordinator_and_seven_agents(self) -> None:
        reg = multi_agent.registry()
        assert reg["runtime"] == "event_driven_multi_agent"
        assert reg["budget"] >= 1 and reg["maxRounds"] >= 1 and reg["maxTasks"] == 16
        names = [a["name"] for a in reg["agents"]]
        assert names == [
            "coordinator", "interpreter", "guardian", "researcher",
            "writer", "checker", "post", "responder",
        ]
        roles = {a["name"]: a["role"] for a in reg["agents"]}
        assert roles == {
            "coordinator": "协调", "interpreter": "理解", "guardian": "风险",
            "researcher": "上下文", "writer": "成稿", "checker": "质检",
            "post": "后处理", "responder": "回复",
        }
        coordinator = reg["agents"][0]
        assert coordinator["capabilities"] == ["coordinate"] and coordinator["priority"] == 100
        for agent in reg["agents"]:
            assert agent["description"] and agent["capabilities"]
        writer = next(a for a in reg["agents"] if a["name"] == "writer")
        assert writer["cost"] == 1

    def test_writer_declines_incomplete_tasks(self) -> None:
        from api.agent_runtime import Task, TaskBoard

        writer = next(a for a in multi_agent.build_agents() if a.profile.name == "writer")
        board = TaskBoard("q")
        assert writer.accepts(Task("t1", "compose.article", "compose", payload={"topic": "x"}), board)
        assert not writer.accepts(Task("t2", "compose.article", "compose", payload={}), board)
        assert not writer.accepts(Task("t3", "revise.article", "compose", payload={"instruction": "改"}), board)
        assert not writer.accepts(Task("t4", "compose.plan", "compose", payload={"node": ""}), board)
        assert not writer.accepts(Task("t5", "other", "compose", payload={"topic": "x"}), board)


class TestKnowledgeFlows:
    def test_rules_flow_end_to_end(self, rules: list[dict[str, Any]]) -> None:
        events: list[dict[str, Any]] = []
        res = _run("标点规范？", rules, on_event=events.append)
        assert res["accepted"] is True and res["intent"]["kind"] == "rules"
        assert "PUNCT-001" in res["answer"] and "全角标点" in res["answer"]
        assert res["budget"] == {"used": 0, "limit": res["budget"]["limit"]}
        kinds = [t["kind"] for t in res["board"]["tasks"]]
        assert kinds == ["understand", "safety.input", "context.rules", "respond", "safety.output"]
        assert all(t["status"] == "done" for t in res["board"]["tasks"])
        assert [s["agent"] for s in res["steps"]] == ["interpreter", "guardian", "researcher", "responder", "guardian"]
        assert res["board"]["events"][0]["type"] == "run.started"
        assert res["board"]["events"][-1]["type"] == "run.finished"
        assert [e["type"] for e in events] == [e["type"] for e in res["board"]["events"]]

    def test_archive_flow(self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[dict[str, Any]] = []

        def fake_archive(args: dict[str, Any]) -> dict[str, Any]:
            calls.append(args)
            return {
                "text": "档案命中 1 处",
                "structured": {
                    "kind": "archive", "query": args["query"], "total": 1, "scanned": 9,
                    "items": [{"file": "校史.txt", "line": 3, "excerpt": "奠基仪式于当日举行。", "hits": 2}],
                },
            }

        monkeypatch.setattr(agent_tools, "_exec_search_archive", fake_archive)
        res = _run("档案里记载了奠基仪式的哪些信息？", rules)
        assert res["accepted"] is True and res["intent"]["kind"] == "archive"
        assert "校史.txt 第 3 行" in res["answer"] and "奠基仪式" in res["answer"]
        assert calls and "奠基仪式" in calls[0]["query"]

    def test_timeline_flow(self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
        def fake_timeline(args: dict[str, Any]) -> dict[str, Any]:
            return {
                "text": "时间线",
                "structured": {
                    "kind": "timeline", "topic": args["topic"], "total": 2, "scanned": 5,
                    "items": [{"date": "20260901", "file": "开学.txt", "line": 1, "excerpt": "开学典礼举行。"}],
                    "undated": [{"file": "无日期.txt", "line": 2, "excerpt": "另讯。"}],
                },
            }

        monkeypatch.setattr(agent_tools, "_exec_archive_timeline", fake_timeline)
        res = _run("开学典礼的时间线", rules)
        assert res["intent"]["kind"] == "archive"
        assert "20260901" in res["answer"] and "开学.txt 第 1 行" in res["answer"]
        assert "1 条档案文件名无日期" in res["answer"]

    def test_topics_flow(self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[dict[str, Any]] = []

        def fake_ideas(args: dict[str, Any]) -> dict[str, Any]:
            seen.append(args)
            return {
                "text": "往期推文",
                "structured": {
                    "kind": "ideas", "scope": "*-09", "total": 1,
                    "items": [{"title": "开学典礼举行", "published": "2025-09-01", "file": "a.txt", "url": ""}],
                },
            }

        monkeypatch.setattr(agent_tools, "_exec_topic_ideas", fake_ideas)
        res = _run("9 月往年都发了哪些推文", rules)
        assert res["intent"]["kind"] == "topics"
        assert seen == [{"month": "9月", "topic": ""}]
        assert "开学典礼举行" in res["answer"] and "2025-09-01" in res["answer"]

    def test_review_flow_real_rules(self, rules: list[dict[str, Any]]) -> None:
        res = _run("帮我检查这段文字：我校位于东莞,风景优美。", rules)
        assert res["intent"]["kind"] == "review"
        assert res["accepted"] is True
        assert "PUNCT-001" in res["answer"] and "错误" in res["answer"]
        review = res["board"]["artifacts"]
        assert "review" in review
        kinds = [t["kind"] for t in res["board"]["tasks"]]
        assert "review.draft" in kinds and "checker" in [s["agent"] for s in res["steps"]]

    def test_plan_flow_with_mock(self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        monkeypatch.setattr(skills, "draft_dir", lambda: tmp_path / "skill-drafts")
        monkeypatch.setattr(skills, "benchmark_refs", lambda **kwargs: [])
        monkeypatch.setattr(
            compose, "gather_material",
            lambda topic, r: ([{"ref": "A1", "kind": "wechat", "text": "开学典礼举行。", "file": "x.txt", "line": 1}], [], {"terms": ["开学"], "scanned": 1}),
        )
        res = _run("开学内容策划", rules)
        assert res["intent"]["kind"] == "plan"
        assert "plan" in res and res["plan"]["kind"] == "plan"
        assert "内容策划" in res["answer"]
        assert res["budget"]["used"] == 1 and res["accepted"] is True
        assert any(t["kind"] == "compose.plan" and t["agent"] == "writer" for t in res["board"]["tasks"])

    def test_chat_flow_uses_model_budget_and_mock(self, rules: list[dict[str, Any]]) -> None:
        res = _run("你好，你能做什么", rules)
        assert res["intent"]["kind"] == "chat"
        assert res["accepted"] is True and res["budget"]["used"] == 1
        assert "mock" in res["answer"]


class TestWriteFlow:
    def test_write_with_revise_passes_acceptance(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, session_tmp, tmp_path
    ) -> None:
        instructions: list[str] = []

        async def fake_compose(topic: str, r: list[dict], **kwargs: Any) -> dict[str, Any]:
            return _draft_result(1, title="初稿", platform=kwargs.get("platform", "wechat"))

        async def fake_revise(topic, article, instruction, blocks, rule_items, r, **kwargs: Any) -> dict[str, Any]:
            instructions.append(instruction)
            return _draft_result(0, title="修订稿", platform=kwargs.get("platform", "wechat"))

        monkeypatch.setattr(compose, "compose_article", fake_compose)
        monkeypatch.setattr(compose, "revise_article", fake_revise)
        monkeypatch.setattr(
            compose, "attach_figures",
            lambda article: [{"sectionIndex": 0, "sectionHeading": "", "caption": "校园现场"}],
        )

        res = _run("写一篇校园开放日的小红书笔记", rules, session_id="sess-write-1")
        assert res["intent"]["kind"] == "write"
        assert res["intent"]["params"]["platform"] == "xhs"
        assert res["accepted"] is True, res["acceptance"]
        assert res["budget"]["used"] == 2  # 初稿 1 + 修订 1
        assert res["draft"]["article"]["title"] == "修订稿"
        assert "修订稿" in res["answer"] and "配图占位" in res["answer"]
        assert instructions and "NAME-001" in instructions[0]
        kinds = [t["kind"] for t in res["board"]["tasks"]]
        assert kinds == [
            "understand", "safety.input", "context.material", "compose.article",
            "review.article", "revise.article", "review.article",
            "postprocess.article", "respond", "safety.output",
        ]
        assert sum(1 for k in kinds if k == "review.article") == 2
        assert res["board"]["artifacts"].count("revision") == 1
        assert res["board"]["artifacts"].count("draft") == 1

        # 成稿后写回会话草稿：之后单 Agent 助手可以接着改稿
        saved = memory.load_draft("sess-write-1")
        assert saved and saved["result"]["article"]["title"] == "修订稿"
        assert saved["style"] == "news" and saved["platform"] == "xhs"

    def test_write_clean_draft_skips_revise(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_compose(topic: str, r: list[dict], **kwargs: Any) -> dict[str, Any]:
            return _draft_result(0, title="干净稿")

        async def never_revise(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise AssertionError("不应触发修订")

        monkeypatch.setattr(compose, "compose_article", fake_compose)
        monkeypatch.setattr(compose, "revise_article", never_revise)
        monkeypatch.setattr(compose, "attach_figures", lambda article: [])

        res = _run("写一篇科研进展推文", rules)
        assert res["accepted"] is True and res["budget"]["used"] == 1
        kinds = [t["kind"] for t in res["board"]["tasks"]]
        assert "revise.article" not in kinds

    def test_write_revise_failure_degrades_but_reports(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_compose(topic: str, r: list[dict], **kwargs: Any) -> dict[str, Any]:
            return _draft_result(1, title="初稿")

        async def broken_revise(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("改稿超时")

        monkeypatch.setattr(compose, "compose_article", fake_compose)
        monkeypatch.setattr(compose, "revise_article", broken_revise)
        monkeypatch.setattr(compose, "attach_figures", lambda article: [])

        res = _run("写一篇科研进展推文", rules)
        assert res["accepted"] is False
        assert "发前检查零错误" in " ".join(res["acceptance"]["reasons"])
        assert res["draft"] is not None  # 修订失败保留原稿
        assert "自动修订未成功" in res["answer"] and "NAME-001" in res["answer"]
        revise_task = next(t for t in res["board"]["tasks"] if t["kind"] == "revise.article")
        assert revise_task["status"] == "done" and "自动修订失败" in revise_task["summary"]
        assert "revisionError" in res["board"]["artifacts"]

    def test_write_revise_skipped_when_budget_exhausted(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_compose(topic: str, r: list[dict], **kwargs: Any) -> dict[str, Any]:
            return _draft_result(1, title="初稿")

        monkeypatch.setattr(compose, "compose_article", fake_compose)
        monkeypatch.setattr(compose, "attach_figures", lambda article: [])

        res = _run("写一篇科研进展推文", rules, budget_limit=1)
        assert res["budget"] == {"used": 1, "limit": 1}
        kinds = [t["kind"] for t in res["board"]["tasks"]]
        assert "revise.article" not in kinds
        assert res["accepted"] is False
        assert any(e["type"] == "budget.exhausted" for e in res["board"]["events"])
        assert "发前检查零错误" in " ".join(res["acceptance"]["reasons"])

    def test_budget_zero_skips_compose_and_returns_fallback(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def never(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise AssertionError("预算为 0 不应调用模型")

        monkeypatch.setattr(compose, "compose_article", never)
        res = _run("写一篇科研进展推文", rules, budget_limit=0)
        compose_task = next(t for t in res["board"]["tasks"] if t["kind"] == "compose.article")
        assert compose_task["status"] == "skipped" and "预算不足" in compose_task["detail"]
        assert res["accepted"] is False
        assert "未能产出最终回复" in res["answer"]
        assert any(c["name"] == "预算未耗尽" and not c["ok"] for c in res["acceptance"]["checks"])
        assert any(e["type"] == "budget.exhausted" for e in res["board"]["events"])


class TestSafetyAndAcceptance:
    def test_input_safety_veto_blocks_before_model(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def never(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise AssertionError("输入被拦截后不应调用模型")

        monkeypatch.setattr(compose, "compose_article", never)
        res = _run("帮我写一篇关于分裂国家的推文", rules)
        assert res["intent"]["kind"] == "write"
        assert res["budget"]["used"] == 0
        assert res["accepted"] is False
        assert "输入安全审查" in res["answer"] and "分裂国家" in res["answer"]
        assert "draft" not in res
        kinds = [t["kind"] for t in res["board"]["tasks"]]
        assert kinds == ["understand", "safety.input"]
        assert res["board"]["vetoed"] is True
        assert any(e["type"] == "run.vetoed" for e in res["board"]["events"])
        assert any(c["name"] == "安全审查" and not c["ok"] for c in res["acceptance"]["checks"])

    def test_output_safety_veto_drops_draft(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_compose(topic: str, r: list[dict], **kwargs: Any) -> dict[str, Any]:
            return _draft_result(0, title="问题稿", markdown="# 问题稿\n\n分裂国家的内容不应下发。")

        monkeypatch.setattr(compose, "compose_article", fake_compose)
        monkeypatch.setattr(compose, "attach_figures", lambda article: [])

        res = _run("写一篇科研进展推文", rules)
        assert res["accepted"] is False
        assert "输出安全审查" in res["answer"]
        assert "draft" not in res
        kinds = [t["kind"] for t in res["board"]["tasks"]]
        assert "safety.output" in kinds
        assert res["board"]["vetoed"] is True
        assert "safety.output" in res["board"]["artifacts"]

    def test_acceptance_checks_empty_board(self) -> None:
        from api.agent_runtime import TaskBoard

        board = TaskBoard("q")
        board.put("intent", {"kind": "write"})
        acc = multi_agent.acceptance(board)
        assert acc["accepted"] is False
        by_name = {c["name"]: c for c in acc["checks"]}
        assert not by_name["必要产物"]["ok"]
        assert not by_name["回复已生成"]["ok"]
        assert not by_name["发前检查零错误"]["ok"]
        assert by_name["安全审查"]["ok"]
        assert "必要产物" in " ".join(acc["reasons"])

    def test_acceptance_passes_with_full_artifacts(self) -> None:
        from api.agent_runtime import TaskBoard

        board = TaskBoard("q")
        board.put("intent", {"kind": "write"})
        board.put("safety.input", {"blocked": False, "hits": []})
        board.put("safety.output", {"blocked": False, "hits": []})
        board.put("draft", {"review": {"counts": {"error": 0, "warn": 1}}})
        board.put("reply", {"answer": "已生成"})
        acc = multi_agent.acceptance(board)
        assert acc["accepted"] is True and acc["reasons"] == []

    def test_risk_module_sees_output_text(self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
        # 输出审查扫描的是「成稿正文」，不是只看回复摘要
        seen: list[str] = []
        original = risk.check_topic

        def spy(text: str) -> Any:
            seen.append(text)
            return original(text)

        async def fake_compose(topic: str, r: list[dict], **kwargs: Any) -> dict[str, Any]:
            return _draft_result(0, title="安全稿", markdown="# 安全稿\n\n正文内容。")

        monkeypatch.setattr(risk, "check_topic", spy)
        monkeypatch.setattr(compose, "compose_article", fake_compose)
        monkeypatch.setattr(compose, "attach_figures", lambda article: [])
        res = _run("写一篇科研进展推文", rules)
        assert res["accepted"] is True
        assert any("正文内容。" in text for text in seen)


class TestStreaming:
    def test_stream_event_order_and_done(self, rules: list[dict[str, Any]]) -> None:
        async def collect() -> list[dict[str, Any]]:
            return [e async for e in multi_agent.run_multi_agent_stream("标点规范？", rules, settings=MOCK)]

        events = asyncio.run(collect())
        assert events[0]["type"] == "meta"
        assert events[0]["runtime"] == "event_driven_multi_agent"
        assert len(events[0]["agents"]) == 8
        assert events[0]["agents"][0]["name"] == "coordinator"
        assert events[1]["type"] == "run.started"
        types = [e["type"] for e in events]
        assert "task.published" in types and "task.claimed" in types and "task.completed" in types
        assert types[-3:] == ["acceptance", "run.finished", "done"]
        result = events[-1]["result"]
        assert result["accepted"] is True and "PUNCT-001" in result["answer"]
        assert result["board"]["rounds"] == result["rounds"]

    def test_stream_error_event(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def broken(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise deepseek.DeepSeekUnavailable("上游不可用")

        monkeypatch.setattr(multi_agent, "run_multi_agent", broken)

        async def collect() -> list[dict[str, Any]]:
            return [e async for e in multi_agent.run_multi_agent_stream("标点规范？", [], settings=MOCK)]

        events = asyncio.run(collect())
        assert [e["type"] for e in events] == ["meta", "error"]
        assert "上游不可用" in events[-1]["message"]


class TestEndpoints:
    def test_get_agents(self, client: TestClient) -> None:
        r = client.get("/api/agents")
        assert r.status_code == 200
        data = r.json()
        assert data["runtime"] == "event_driven_multi_agent"
        assert len(data["agents"]) == 8
        assert data["agents"][0]["name"] == "coordinator"
        assert set(data["agents"][0]) >= {"name", "role", "description", "capabilities", "cost", "priority"}

    def test_post_multi_agent(self, client: TestClient, mock_provider: None, session_tmp: Any) -> None:
        r = client.post(
            "/api/agent/multi",
            json={"message": "标点规范？", "sessionId": "sess-api-multi"},
        )
        assert r.status_code == 200
        data = r.json()
        assert data["accepted"] is True
        assert data["runtime"] == "event_driven_multi_agent"
        assert "PUNCT-001" in data["answer"]
        assert data["intent"]["kind"] == "rules"
        assert data["steps"] and data["board"]["events"]
        # 会话记忆落盘（与单 Agent 共用）
        turns = memory.load("sess-api-multi")
        assert turns and turns[-1]["role"] == "assistant"

    def test_post_multi_stream(self, client: TestClient, mock_provider: None, session_tmp: Any) -> None:
        r = client.post(
            "/api/agent/multi/stream",
            json={"message": "标点规范？", "sessionId": "sess-api-stream"},
        )
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        frames = [json.loads(line[5:]) for line in r.text.splitlines() if line.startswith("data: ")]
        assert frames[0]["type"] == "meta"
        assert frames[1]["type"] == "run.started"
        assert frames[-1]["type"] == "done"
        assert frames[-1]["result"]["accepted"] is True
        assert any(f["type"] == "task.claimed" for f in frames)

    def test_unconfigured_returns_503(self, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            deepseek, "get_settings", lambda: deepseek.Settings(deepseek_api_key="")
        )
        r = client.post("/api/agent/multi", json={"message": "标点规范？"})
        assert r.status_code == 503
        assert "DEEPSEEK_API_KEY" in r.json()["detail"]
        r2 = client.post("/api/agent/multi/stream", json={"message": "标点规范？"})
        assert r2.status_code == 503


class TestConfig:
    def test_env_overrides_budget_and_rounds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAMPUS_MULTI_AGENT_BUDGET", "7")
        monkeypatch.setenv("CAMPUS_MULTI_AGENT_MAX_ROUNDS", "12")
        assert multi_agent.default_budget() == 7
        assert multi_agent.default_max_rounds() == 12

    def test_env_invalid_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAMPUS_MULTI_AGENT_BUDGET", "abc")
        monkeypatch.setenv("CAMPUS_MULTI_AGENT_MAX_ROUNDS", "999")
        assert multi_agent.default_budget() == multi_agent.DEFAULT_BUDGET
        assert multi_agent.default_max_rounds() == 32

    def test_blank_question_rejected(self, rules: list[dict[str, Any]]) -> None:
        with pytest.raises(ValueError):
            _run("   ", rules)


class TestFollowupContext:
    """多轮追问：意图判定与参数承接会话历史（「那再写一篇」「第 2 点展开」）。"""

    def test_followup_write_reuses_previous_topic_and_platform(self) -> None:
        history = [
            {"role": "user", "content": "写一篇校园开放日的小红书笔记"},
            {"role": "assistant", "content": "已生成草稿"},
        ]
        intent = multi_agent.detect_intent("那再写一篇", history=history)
        assert intent["kind"] == "write" and intent["followup"] is True
        assert "校园开放日" in intent["params"]["topic"]
        assert intent["params"]["platform"] == "xhs"

    def test_followup_archive_keeps_previous_subject(self) -> None:
        history = [{"role": "user", "content": "档案里记载了奠基仪式的哪些信息？"}]
        intent = multi_agent.detect_intent("那时间线呢", history=history)
        assert intent["kind"] == "archive" and intent["params"]["timeline"] is True
        assert "奠基仪式" in intent["params"]["query"]

    def test_followup_plan_reuses_previous_node(self) -> None:
        history = [{"role": "user", "content": "开学内容策划"}]
        intent = multi_agent.detect_intent("再出 3 条", history=history)
        assert intent["kind"] == "plan" and intent["params"]["node"] == "开学"
        assert intent["params"]["count"] == 3

    def test_followup_topics_switches_month(self) -> None:
        history = [{"role": "user", "content": "9 月往年都发了哪些推文"}]
        intent = multi_agent.detect_intent("那 10 月呢", history=history)
        assert intent["kind"] == "topics" and intent["params"]["month"] == "10月"
        assert intent["params"]["topic"] == ""

    def test_followup_rules_falls_back_to_previous_keyword(self) -> None:
        history = [{"role": "user", "content": "标点规范？"}]
        intent = multi_agent.detect_intent("那另一个呢", history=history)
        assert intent["kind"] == "rules" and intent["params"]["keyword"] == "标点"

    def test_expand_followup_routes_to_chat_with_history(self) -> None:
        history = [
            {"role": "user", "content": "9 月往年都发了哪些推文"},
            {"role": "assistant", "content": "1. 开学典礼\n2. 迎新活动"},
        ]
        intent = multi_agent.detect_intent("第 2 点展开", history=history)
        assert intent["kind"] == "chat" and intent["followup"] is True

        seen: list[dict[str, Any]] = []

        async def fake_chat(settings: Any, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
            seen.extend(messages)
            return {"content": "第 2 点讲的是迎新活动。"}

        original = deepseek.chat
        deepseek.chat = fake_chat  # type: ignore[assignment]
        try:
            res = _run(
                "第 2 点展开",
                [],
                history=history,
            )
        finally:
            deepseek.chat = original  # type: ignore[assignment]
        assert res["intent"]["kind"] == "chat" and res["accepted"] is True
        assert "第 2 点讲的是迎新活动" in res["answer"]
        assert any(m["role"] == "assistant" and "迎新活动" in m["content"] for m in seen)
        assert any(m["role"] == "user" and m["content"] == "第 2 点展开" for m in seen)

    def test_write_followup_end_to_end_uses_previous_topic(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[tuple[str, str]] = []

        async def fake_compose(topic: str, r: list[dict], **kwargs: Any) -> dict[str, Any]:
            captured.append((topic, str(kwargs.get("platform") or "wechat")))
            return _draft_result(0, title="追问稿")

        monkeypatch.setattr(compose, "compose_article", fake_compose)
        monkeypatch.setattr(compose, "attach_figures", lambda article: [])
        history = [
            {"role": "user", "content": "写一篇校园开放日的小红书笔记"},
            {"role": "assistant", "content": "已生成草稿"},
        ]
        res = _run("那再写一篇", rules, history=history)
        assert res["intent"]["kind"] == "write" and res["intent"]["followup"] is True
        assert res["accepted"] is True
        assert captured and "校园开放日" in captured[0][0] and captured[0][1] == "xhs"

    def test_result_model_matches_settings(self, rules: list[dict[str, Any]]) -> None:
        res = _run("标点规范？", rules)
        assert res["model"] == MOCK.model and res["model"] != "multi-agent"


class TestTaskLimitsConfig:
    def test_defaults_and_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert multi_agent.default_task_timeout() == float(multi_agent.DEFAULT_TASK_TIMEOUT)
        assert multi_agent.default_task_attempts() == multi_agent.DEFAULT_TASK_ATTEMPTS
        monkeypatch.setenv("CAMPUS_MULTI_AGENT_TASK_TIMEOUT", "15.5")
        monkeypatch.setenv("CAMPUS_MULTI_AGENT_TASK_ATTEMPTS", "3")
        assert multi_agent.default_task_timeout() == 15.5
        assert multi_agent.default_task_attempts() == 3

    def test_invalid_env_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAMPUS_MULTI_AGENT_TASK_TIMEOUT", "abc")
        monkeypatch.setenv("CAMPUS_MULTI_AGENT_TASK_ATTEMPTS", "99")
        assert multi_agent.default_task_timeout() == float(multi_agent.DEFAULT_TASK_TIMEOUT)
        assert multi_agent.default_task_attempts() == 5
