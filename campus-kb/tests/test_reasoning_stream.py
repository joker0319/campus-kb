"""推理链补全 + 流式：闲聊 RAG 兜底、写稿素材上板、逐 token SSE、协调器入注册表。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import checker
from api import artifacts, compose, deepseek, multi_agent

MOCK = deepseek.Settings(ai_provider="mock", embedding="off")


@pytest.fixture(scope="module")
def rules() -> list[dict[str, Any]]:
    return checker.load_rules()[0]


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path))


def _run(question: str, rules: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
    return asyncio.run(multi_agent.run_multi_agent(question, rules, settings=MOCK, **kwargs))


def _collect_stream(
    question: str, rules: list[dict[str, Any]], **kwargs: Any
) -> list[dict[str, Any]]:
    async def collect() -> list[dict[str, Any]]:
        return [
            e async for e in multi_agent.run_multi_agent_stream(
                question, rules, settings=MOCK, **kwargs
            )
        ]

    return asyncio.run(collect())


def _clean_draft() -> dict[str, Any]:
    counts = {"total": 0, "error": 0, "warn": 0, "info": 0}
    return {
        "topic": "测试选题",
        "article": {
            "title": "测试稿",
            "lead": "",
            "sections": [{"heading": "", "paragraphs": [{"text": "正文。", "cites": []}]}],
            "imageSuggestions": [],
        },
        "markdown": "# 测试稿\n\n正文。",
        "html": "",
        "plain": "",
        "platform": {"id": "wechat", "name": "微信公众号"},
        "sources": [],
        "rules": [],
        "meta": {"terms": [], "scanned": 0, "mode": "grounded"},
        "citations": {"mode": "grounded", "paragraphCount": 1, "generalParagraphs": 0, "grounded": True},
        "review": {"counts": counts, "findings": []},
        "style": {"id": "news", "name": "新闻动态", "label": "新闻动态"},
        "figures": [],
        "model": "mock",
    }


class TestChatRagFallback:
    def test_low_threshold_hit_injected_into_prompt_and_sources(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            multi_agent.corpus_search,
            "search",
            lambda query, **kwargs: {
                "results": [
                    {
                        "file": "校训档案.txt",
                        "line": 3,
                        "excerpt": "校训是「博学笃行」",
                        "text": "香港城市大学（东莞）校训是「博学笃行」",
                        "score": 0.02,
                        "matchedBy": "hybrid",
                    }
                ]
            },
        )
        captured: list[dict[str, Any]] = []

        async def fake_chat(cfg: Any, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
            captured.extend(messages)
            return {"content": "校训是博学笃行 [S1]。"}

        monkeypatch.setattr(deepseek, "chat", fake_chat)
        res = _run("学校的校训是什么意思", rules)
        assert res["intent"]["kind"] == "chat" and res["accepted"] is True
        kinds = [t["kind"] for t in res["board"]["tasks"]]
        assert "context.chat" in kinds
        assert "evidence" in res["board"]["artifacts"]
        system = captured[0]["content"]
        assert "校训是「博学笃行」" in system and "[S1]" in system
        assert "参考来源：" in res["answer"] and "校训档案.txt 第 3 行" in res["answer"]

    def test_pure_chitchat_skips_search(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def never(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise AssertionError("没有有效检索词时不应检索")

        monkeypatch.setattr(multi_agent.corpus_search, "search", never)
        res = _run("你好，你能做什么", rules)
        assert res["accepted"] is True
        evidence = next(
            t for t in res["board"]["tasks"] if t["kind"] == "context.chat"
        )
        assert evidence["status"] == "done"
        assert "参考来源" not in res["answer"]

    def test_unrelated_results_are_dropped(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            multi_agent.corpus_search,
            "search",
            lambda query, **kwargs: {
                "results": [
                    {"file": "食堂.txt", "line": 1, "text": "食堂菜单与营业时间", "excerpt": "食堂菜单", "score": 0.01}
                ]
            },
        )
        captured: list[dict[str, Any]] = []

        async def fake_chat(cfg: Any, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
            captured.extend(messages)
            return {"content": "校训是博学笃行。"}

        monkeypatch.setattr(deepseek, "chat", fake_chat)
        res = _run("学校的校训是什么意思", rules)
        assert res["accepted"] is True
        assert "食堂菜单" not in captured[0]["content"]
        assert "参考来源" not in res["answer"]


class TestWriteMaterialOnBoard:
    def test_researcher_puts_material_on_board_and_writer_consumes_it(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[dict[str, Any]] = []
        blocks = [
            {"ref": "A1", "kind": "wechat", "text": "科研平台建设取得进展。", "file": "x.txt", "line": 1}
        ]

        def fake_gather(topic: str, r: list[dict]) -> tuple[list[dict], list[dict], dict]:
            seen.append({"topic": topic, "rules": len(r)})
            return blocks, [], {"terms": ["科研"], "scanned": 1}

        writer_kwargs: list[dict[str, Any]] = []

        async def fake_compose(topic: str, r: list[dict], **kwargs: Any) -> dict[str, Any]:
            writer_kwargs.append(kwargs)
            return _clean_draft()

        monkeypatch.setattr(compose, "gather_material", fake_gather)
        monkeypatch.setattr(compose, "compose_article", fake_compose)
        monkeypatch.setattr(compose, "attach_figures", lambda article: [])

        res = _run("写一篇科研进展推文", rules)
        assert res["intent"]["kind"] == "write" and res["accepted"] is True
        tasks = res["board"]["tasks"]
        kinds = [t["kind"] for t in tasks]
        assert kinds.index("context.material") < kinds.index("compose.article")
        material_task = next(t for t in tasks if t["kind"] == "context.material")
        assert material_task["agent"] == "researcher" and material_task["status"] == "done"
        assert "material" in res["board"]["artifacts"]
        assert seen and seen[0]["topic"] == "写一篇科研进展推文"
        assert writer_kwargs and writer_kwargs[0]["material"]["blocks"] == blocks

    def test_material_artifact_contract(self) -> None:
        artifacts.validate_artifacts({"material": {"topic": "x", "blocks": [], "ruleItems": []}})
        with pytest.raises(artifacts.ArtifactContractError) as exc:
            artifacts.validate_artifacts({"material": {"blocks": "not-a-list"}})
        assert "material" in str(exc.value)


class TestTokenStreaming:
    def test_chat_stream_emits_token_events_before_done(
        self, rules: list[dict[str, Any]]
    ) -> None:
        events = _collect_stream("你好，你能做什么", rules)
        types = [e["type"] for e in events]
        assert "token" in types and types[-1] == "done"
        tokens = [e["text"] for e in events if e["type"] == "token"]
        result = events[-1]["result"]
        assert tokens and "".join(tokens) == result["answer"]
        assert types.index("token") < types.index("acceptance")
        assert result["accepted"] is True and result["budget"]["used"] == 1

    def test_token_stream_prefix_with_rag_sources(
        self, rules: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            multi_agent.corpus_search,
            "search",
            lambda query, **kwargs: {
                "results": [
                    {"file": "校训档案.txt", "line": 3, "text": "校训是「博学笃行」", "excerpt": "校训是「博学笃行」", "score": 0.02}
                ]
            },
        )
        events = _collect_stream("学校的校训是什么意思", rules)
        tokens = "".join(e["text"] for e in events if e["type"] == "token")
        answer = events[-1]["result"]["answer"]
        assert tokens and answer.startswith(tokens)
        assert "参考来源：" in answer

    def test_non_chat_stream_has_no_token_events(self, rules: list[dict[str, Any]]) -> None:
        events = _collect_stream("标点规范？", rules)
        types = [e["type"] for e in events]
        assert "token" not in types and types[-1] == "done"


class TestCoordinatorRegistry:
    def test_coordinator_in_stream_meta_and_result_agents(
        self, rules: list[dict[str, Any]]
    ) -> None:
        events = _collect_stream("标点规范？", rules)
        meta_agents = events[0]["agents"]
        assert [a["name"] for a in meta_agents][0] == "coordinator"
        result_agents = events[-1]["result"]["agents"]
        assert result_agents[0]["name"] == "coordinator"
        assert result_agents[0]["role"] == "协调"
        assert len(result_agents) == 8
