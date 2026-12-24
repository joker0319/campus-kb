"""模型 provider 抽象与离线 mock 模型：配置解析、请求路由、mock 全链路可跑通。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

import checker
from api import agent, compose, deepseek, mock_llm

from test_api import _FakeAgentClient


def _settings(**kwargs: Any) -> deepseek.Settings:
    defaults: dict[str, Any] = {"deepseek_api_key": "", "deepseek_model": "deepseek-chat"}
    defaults.update(kwargs)
    return deepseek.Settings(**defaults)


class TestProviderSettings:
    def test_default_provider_is_deepseek(self) -> None:
        cfg = _settings(deepseek_api_key="sk-test")
        assert cfg.provider == "deepseek"
        assert cfg.model == "deepseek-chat"
        assert cfg.configured is True

    def test_env_switch_provider_to_mock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAMPUS_AI_PROVIDER", "mock")
        cfg = deepseek.Settings()
        assert cfg.provider == "mock"
        assert cfg.model == "mock"
        assert cfg.configured is True

    def test_mock_needs_no_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAMPUS_AI_PROVIDER", "mock")
        cfg = deepseek.Settings(deepseek_api_key="")
        assert cfg.configured is True

    def test_ollama_needs_no_key(self) -> None:
        cfg = _settings(ai_provider="ollama", ollama_model="qwen-test")
        assert cfg.provider == "ollama"
        assert cfg.configured is True
        assert cfg.model == "qwen-test"

    def test_openai_requires_its_own_key(self) -> None:
        without = _settings(ai_provider="openai", deepseek_api_key="sk-deepseek")
        assert without.configured is False
        with_key = _settings(ai_provider="openai", openai_api_key="sk-openai", openai_model="gpt-x")
        assert with_key.configured is True
        assert with_key.model == "gpt-x"

    def test_unknown_provider_not_configured(self) -> None:
        cfg = _settings(ai_provider="mystery", deepseek_api_key="sk-test")
        assert cfg.configured is False
        with pytest.raises(deepseek.DeepSeekNotConfigured, match="不支持的 CAMPUS_AI_PROVIDER"):
            asyncio.run(deepseek.chat(cfg, [{"role": "user", "content": "hi"}]))

    def test_env_aliases_for_openai_and_judge(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CAMPUS_AI_PROVIDER", "openai")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
        monkeypatch.setenv("OPENAI_MODEL", "gpt-test")
        monkeypatch.setenv("JUDGE_MODEL", "judge-test")
        cfg = deepseek.Settings()
        assert cfg.provider == "openai"
        assert cfg.openai_api_key == "sk-openai"
        assert cfg.model == "gpt-test"
        assert cfg.judge_model == "judge-test"


class _RecordingResponse:
    def __init__(self, content: str) -> None:
        self._content = content

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return {"choices": [{"message": {"content": self._content}}]}


class _RecordingClient:
    """同步记录请求的 fake client（非流式）。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def post(self, url: str, **kwargs: Any) -> _RecordingResponse:
        self.calls.append({"url": url, "headers": kwargs.get("headers"), "json": kwargs.get("json")})
        return _RecordingResponse('{"ok": true}')


class TestChatRouting:
    def test_deepseek_uses_deepseek_url_and_key(self) -> None:
        cfg = _settings(deepseek_api_key="sk-test", deepseek_model="test-model")
        client = _RecordingClient()
        message = asyncio.run(
            deepseek.chat(cfg, [{"role": "user", "content": "hi"}], json_mode=True, client=client)  # type: ignore[arg-type]
        )
        call = client.calls[0]
        assert call["url"] == "https://api.deepseek.com/chat/completions"
        assert call["headers"]["Authorization"] == "Bearer sk-test"
        assert call["json"]["model"] == "test-model"
        assert call["json"]["response_format"] == {"type": "json_object"}
        assert message["content"] == '{"ok": true}'
        assert message["tool_calls"] == []

    def test_openai_provider_uses_openai_url_and_key(self) -> None:
        cfg = _settings(
            ai_provider="openai", openai_api_key="sk-openai", openai_model="gpt-test",
            openai_base_url="https://llm.internal/v1",
        )
        client = _RecordingClient()
        asyncio.run(deepseek.chat(cfg, [{"role": "user", "content": "hi"}], client=client))  # type: ignore[arg-type]
        call = client.calls[0]
        assert call["url"] == "https://llm.internal/v1/chat/completions"
        assert call["headers"]["Authorization"] == "Bearer sk-openai"
        assert call["json"]["model"] == "gpt-test"

    def test_ollama_uses_v1_route_without_auth_header(self) -> None:
        cfg = _settings(ai_provider="ollama", ollama_base_url="http://127.0.0.1:11434", ollama_model="qwen-test")
        client = _RecordingClient()
        asyncio.run(deepseek.chat(cfg, [{"role": "user", "content": "hi"}], client=client))  # type: ignore[arg-type]
        call = client.calls[0]
        assert call["url"] == "http://127.0.0.1:11434/v1/chat/completions"
        assert "Authorization" not in call["headers"]
        assert call["json"]["model"] == "qwen-test"

    def test_ollama_does_not_double_v1(self) -> None:
        cfg = _settings(ai_provider="ollama", ollama_base_url="http://127.0.0.1:11434/v1")
        assert deepseek.chat_url(cfg) == "http://127.0.0.1:11434/v1/chat/completions"

    def test_tools_payload_passed_through(self) -> None:
        cfg = _settings(deepseek_api_key="sk-test")
        client = _RecordingClient()
        asyncio.run(deepseek.chat(
            cfg, [{"role": "user", "content": "hi"}],
            tools=[{"type": "function", "function": {"name": "search_rules"}}],
            client=client,  # type: ignore[arg-type]
        ))
        call = client.calls[0]["json"]
        assert call["tools"][0]["function"]["name"] == "search_rules"
        assert call["tool_choice"] == "auto"

    def test_mock_does_not_touch_network(self) -> None:
        cfg = _settings(ai_provider="mock")
        client = _RecordingClient()
        message = asyncio.run(deepseek.chat(cfg, [{"role": "user", "content": "hi"}], client=client))  # type: ignore[arg-type]
        assert client.calls == []
        assert "离线演示" in message["content"]


class TestMockOutputs:
    """mock 按提示词结构产出可用文本：结构可解析、带真实素材编号。"""

    def test_article_json_with_cited_materials(self) -> None:
        system = "【输出结构】公众号文章\n" + compose.COMPOSE_SYSTEM_PROMPT
        user = (
            "请围绕选题写公众号文章草稿。\n选题：写一篇 5 月 1 日校园开放日的报道\n\n"
            "【素材库】（每条的编号用于正文引用）\n"
            "- [A1] 学校举办校园开放日活动，师生与家长走进校园。（来源：x_WX 第 3 行）\n"
            "- [A2] 开放日设置多个咨询展位，介绍招生与培养安排。（来源：y_WX 第 8 行）\n"
        )
        msg = mock_llm.reply(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            json_mode=True,
        )
        data = json.loads(msg["content"])
        assert data["title"] == "5 月 1 日校园开放日"
        cites = [c for sec in data["sections"] for p in sec["paragraphs"] for c in p["cites"]]
        assert cites and set(cites) <= {"A1", "A2"}

    def test_xhs_output_follows_note_shape(self) -> None:
        system = "【输出结构】小红书笔记\n" + compose.COMPOSE_SYSTEM_PROMPT
        user = "选题：写一篇校园开放日的小红书笔记\n\n【素材库】\n- [A1] 开放日现场人气很旺。（来源：x_WX 第 3 行）\n"
        data = json.loads(mock_llm.reply(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            json_mode=True,
        )["content"])
        assert data["sections"][0]["heading"] == ""
        assert len(data["sections"][0]["paragraphs"]) >= 4
        assert data["tags"]

    def test_outline_json_has_sections_and_src(self) -> None:
        system = compose._PLAN_SYSTEM
        user = "选题：写一篇校园开放日的报道\n\n【素材库】\n- [A1] 开放日活动。（来源：x_WX 第 3 行）\n"
        data = json.loads(mock_llm.reply(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            json_mode=True,
        )["content"])
        assert len(data["sections"]) >= 1
        assert all("points" in s and "src" in s for s in data["sections"])

    def test_plan_text_is_markdown_with_requested_count(self) -> None:
        from api.skills import PLAN_SYSTEM

        user = "【本次需求】\n节点：开学\n档期：2027-09\n平台：公众号\n选题数量：3\n侧重方向：无\n"
        text = mock_llm.reply(
            [{"role": "system", "content": PLAN_SYSTEM}, {"role": "user", "content": user}]
        )["content"]
        assert text.startswith("# 内容策划｜开学｜公众号")
        assert text.count("\n## ") == 3
        assert "离线演示模型（mock）" in text


class TestMockPipeline:
    """provider=mock 时成稿 / 流式 / Agent / 问答整条链路不联网即可跑通。"""

    def test_compose_article_offline(self) -> None:
        rules, _ = checker.load_rules()
        cfg = _settings(ai_provider="mock")
        result = asyncio.run(compose.compose_article("写一篇学校科研进展的推文", rules, settings=cfg))
        assert result["model"] == "mock"
        assert result["article"]["title"]
        assert result["article"]["sections"]
        assert result["review"]["counts"]["error"] == 0
        assert result["markdown"]

    def test_compose_stream_offline(self) -> None:
        rules, _ = checker.load_rules()
        cfg = _settings(ai_provider="mock")

        async def collect() -> list[dict[str, Any]]:
            return [ev async for ev in compose.compose_article_stream("写一篇校园活动推文", rules, settings=cfg)]

        events = asyncio.run(collect())
        types = [e["type"] for e in events]
        assert types[0] == "meta" and types[-1] == "done"
        assert "delta" in types
        raw = "".join(e["text"] for e in events if e["type"] == "delta")
        assert raw and len([e for e in events if e["type"] == "delta"]) > 1  # 分片而非整块
        assert json.loads(raw)["title"]
        done = events[-1]["result"]
        assert done["review"]["counts"]["error"] == 0

    def test_agent_offline_no_tool_loop(self) -> None:
        rules, _ = checker.load_rules()
        cfg = _settings(ai_provider="mock")
        result = asyncio.run(agent.run_agent("写一篇开放日推文", rules, settings=cfg))
        assert result["model"] == "mock"
        assert result["steps"] == []
        assert "离线演示" in result["answer"]

    def test_ask_offline(self) -> None:
        rules, _ = checker.load_rules()
        cfg = _settings(ai_provider="mock")
        result = asyncio.run(deepseek.ask("校名首次出现要用全称吗？", rules, settings=cfg))
        assert result["model"] == "mock"
        assert "离线演示" in result["answer"]

    def test_mock_bad_agent_client_is_not_called(self) -> None:
        """mock 分支不建连接：即使传入会报错的 client 也不触发。"""
        rules, _ = checker.load_rules()
        cfg = _settings(ai_provider="mock")

        class _Boom:
            async def post(self, *_a: Any, **_k: Any) -> Any:
                raise AssertionError("mock 不应发网络请求")

        result = asyncio.run(agent.run_agent("hi", rules, settings=cfg, client=_Boom()))
        assert result["model"] == "mock"

    def test_non_mock_still_calls_provided_client(self) -> None:
        """不破坏既有测试注入路径：deepseek 仍把请求发给传入 client。"""
        rules, _ = checker.load_rules()
        cfg = _settings(deepseek_api_key="sk-test")
        fake = _FakeAgentClient(responses=[
            {"choices": [{"message": {"content": "你好"}}]},
        ])
        result = asyncio.run(agent.run_agent("hi", rules, settings=cfg, client=fake))
        assert result["answer"] == "你好"
        assert fake.calls and fake.calls[0]["json"]["model"] == "deepseek-chat"
