"""Agent 成稿类工具回归：写稿 / 改稿 / 配图 / 导出，以及 async 工具分发。

用假模型与假 compose 函数验证「Agent 一句话出稿」链路，
不依赖网络，也不写真实语料。
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any

import pytest

from api import agent, deepseek


def _fake_result(title: str = "科研进展新突破") -> dict[str, Any]:
    """模拟 compose_article / revise_article 的完整返回值。"""
    return {
        "topic": "写一篇科研进展推文",
        "article": {
            "title": title,
            "lead": "导语",
            "sections": [{
                "heading": "合作成果",
                "paragraphs": [{"text": "双方达成合作，取得新进展。", "cites": ["A1"]}],
            }],
        },
        "markdown": f"# {title}\n\n导语\n\n正文\n",
        "html": f"<section><h1>{title}</h1></section>",
        "sources": [{"ref": "A1", "file": "科研_WX.txt", "line": 3, "text": "素材"}],
        "rules": [],
        "style": {"id": "news", "label": "新闻动态"},
        "platform": {"id": "wechat", "name": "微信公众号"},
        "plain": "",
        "citations": {
            "mode": "grounded", "paragraphCount": 1, "generalParagraphs": 0,
            "cited": [], "invalidCites": [],
        },
        "review": {"counts": {"total": 1, "error": 0, "warn": 1, "info": 0}, "findings": []},
        "figures": [{"sectionIndex": 0, "sectionHeading": "合作成果", "caption": "合影"}],
    }


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    """按轮返回预设 JSON；post 用于非流式 Agent 循环。"""

    def __init__(self, rounds: list[dict]) -> None:
        self._rounds = rounds
        self.calls: list[dict] = []

    async def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append(kwargs["json"])
        idx = min(len(self.calls) - 1, len(self._rounds) - 1)
        return _FakeResponse(self._rounds[idx])

    async def aclose(self) -> None:
        return None


def _settings() -> deepseek.Settings:
    return deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="test-model")


def _tool_call(name: str, args: dict, call_id: str = "call_1") -> dict:
    return {
        "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def test_authoring_tools_declared() -> None:
    names = [tool["function"]["name"] for tool in agent.TOOLS]
    assert {"draft_article", "revise_draft", "recommend_figures", "export_article"} <= set(names)
    # 继续保留规范校验这个质量关卡
    assert "review_draft" in names


class TestDraftArticle:
    def test_generates_and_keeps_draft_in_state(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[dict] = []

        async def fake_compose(topic: str, rules: list[dict], **kwargs: Any) -> dict:
            seen.append({"topic": topic, **kwargs})
            return _fake_result()

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)
        execute = agent.make_executor([])
        result = asyncio.run(execute("draft_article", {"topic": "写一篇科研进展推文", "style": "news"}))

        assert seen == [
            {"topic": "写一篇科研进展推文", "settings": None, "style": "news", "platform": "wechat"}
        ]
        data = result["structured"]
        assert data["kind"] == "draft"
        assert data["title"] == "科研进展新突破"
        assert data["article"]["sections"]
        assert "# 科研进展新突破" in data["markdown"]
        assert data["mode"] == "grounded"
        assert "草稿已生成" in result["text"]
        # 给模型的只是纲要，完整 Markdown 交给前端卡片，避免 token 爆炸
        assert "# 科研进展新突破" not in result["text"]

        # 同一 executor 内，后续工具能拿到这份草稿
        revised = asyncio.run(execute("export_article", {}))
        assert revised["structured"]["kind"] == "export"

    def test_empty_topic_does_not_call_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
        called = False

        async def fake_compose(*_args: Any, **_kwargs: Any) -> dict:
            nonlocal called
            called = True
            return _fake_result()

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)
        result = asyncio.run(agent.make_executor([])("draft_article", {"topic": "  "}))
        assert called is False
        assert result["structured"]["error"] == "empty_topic"

    def test_unknown_style_falls_back_to_auto(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[str] = []

        async def fake_compose(_topic: str, _rules: list[dict], **kwargs: Any) -> dict:
            seen.append(kwargs["style"])
            return _fake_result()

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)
        asyncio.run(agent.make_executor([])("draft_article", {"topic": "选题", "style": "奇怪文体"}))
        assert seen == ["auto"]


class TestReviseDraft:
    def test_without_draft_returns_clear_prompt(self) -> None:
        result = asyncio.run(agent.make_executor([])("revise_draft", {"instruction": "改标题"}))
        assert result["structured"]["error"] == "no_draft"
        assert "先调用 draft_article" in result["text"]

    def test_reuses_original_material_and_style(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_compose(*_args: Any, **_kwargs: Any) -> dict:
            return _fake_result()

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)
        seen: dict[str, Any] = {}

        async def fake_revise(
            topic: str, article: dict, instruction: str, blocks: list, rule_items: list,
            rules: list, **kwargs: Any,
        ) -> dict:
            seen.update({
                "topic": topic, "article": article, "instruction": instruction,
                "blocks": blocks, "style": kwargs.get("style"),
            })
            out = _fake_result("新标题")
            out["article"]["revision"] = True
            return out

        monkeypatch.setattr(agent.compose, "revise_article", fake_revise)
        execute = agent.make_executor([])
        asyncio.run(execute("draft_article", {"topic": "写一篇科研进展推文", "style": "news"}))
        result = asyncio.run(execute("revise_draft", {"instruction": "换标题"}))

        assert seen["instruction"] == "换标题"
        assert seen["topic"] == "写一篇科研进展推文"
        assert seen["style"] == "news"
        assert len(seen["blocks"]) == 1
        assert result["structured"]["kind"] == "revised"
        assert result["structured"]["title"] == "新标题"
        assert result["structured"]["instruction"] == "换标题"
        assert "已按指令" in result["text"]


class TestFiguresAndExport:
    def test_recommend_figures_uses_current_draft(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_compose(*_args: Any, **_kwargs: Any) -> dict:
            return _fake_result()

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)
        seen: list[dict] = []

        def fake_figures(article: dict) -> list[dict]:
            seen.append(article)
            return [{"sectionIndex": 0, "sectionHeading": "合作成果", "caption": "合影", "weak": False}]

        monkeypatch.setattr(agent.compose, "attach_figures", fake_figures)
        execute = agent.make_executor([])
        empty = asyncio.run(agent.make_executor([])("recommend_figures", {}))
        assert empty["structured"]["error"] == "no_draft"

        asyncio.run(execute("draft_article", {"topic": "写一篇科研进展推文"}))
        result = asyncio.run(execute("recommend_figures", {}))
        assert len(seen) == 1
        assert seen[0]["title"] == "科研进展新突破"
        assert result["structured"]["kind"] == "figures"
        assert "合影" in result["text"]

    def test_export_markdown_and_html(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def fake_compose(*_args: Any, **_kwargs: Any) -> dict:
            return _fake_result()

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)
        execute = agent.make_executor([])
        assert asyncio.run(agent.make_executor([])("export_article", {}))["structured"]["error"] == "no_draft"
        asyncio.run(execute("draft_article", {"topic": "写一篇科研进展推文"}))

        md = asyncio.run(execute("export_article", {}))
        assert md["structured"]["format"] == "markdown"
        assert md["structured"]["content"].startswith("# 科研进展新突破")

        html = asyncio.run(execute("export_article", {"format": "html"}))
        assert html["structured"]["format"] == "html"
        assert "<h1" in html["structured"]["content"]

        fallback = asyncio.run(execute("export_article", {"format": "pdf"}))
        assert fallback["structured"]["format"] == "markdown"


class TestAsyncDispatchInAgentLoop:
    def test_run_agent_awaits_authoring_tool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def fake_compose(*_args: Any, **_kwargs: Any) -> dict:
            return _fake_result()

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)
        fake = _FakeClient([
            {"choices": [{"message": {
                "role": "assistant", "content": "",
                "tool_calls": [_tool_call("draft_article", {"topic": "写一篇科研进展推文"})],
            }}]},
            {"choices": [{"message": {"role": "assistant", "content": "已写好，请看成稿卡片。"}}]},
        ])

        result = asyncio.run(agent.run_agent(
            "帮我写一篇科研进展推文", [], settings=_settings(), client=fake
        ))
        assert result["answer"] == "已写好，请看成稿卡片。"
        assert result["usedTools"] == ["draft_article"]
        assert result["steps"][0]["result"]["kind"] == "draft"
        tool_msg = next(m for m in fake.calls[1]["messages"] if m["role"] == "tool")
        assert "草稿已生成" in tool_msg["content"]
        assert "正文\n" not in tool_msg["content"]

    def test_stream_emits_toolstart_before_draft_step(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_compose(*_args: Any, **_kwargs: Any) -> dict:
            return _fake_result()

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)

        class _FakeStreamClient:
            def __init__(self) -> None:
                self.calls = 0

            @staticmethod
            def _line(payload: dict) -> str:
                return "data: " + json.dumps({"choices": [{"delta": payload}]}, ensure_ascii=False)

            @property
            def rounds(self) -> list[list[str]]:
                call = json.dumps({"topic": "写一篇科研进展推文"}, ensure_ascii=False)
                return [[
                    self._line({"tool_calls": [{
                        "index": 0, "id": "call_1", "type": "function",
                        "function": {"name": "draft_article", "arguments": call},
                    }]}),
                    "data: [DONE]",
                ], [
                    self._line({"content": "已写好。"}), "data: [DONE]",
                ]]

            class _Response:
                def __init__(self, lines: list[str]) -> None:
                    self._lines = lines

                def raise_for_status(self) -> None:
                    return None

                async def aiter_lines(self):
                    for line in self._lines:
                        yield line

            @asynccontextmanager
            async def stream(self, method: str, url: str, **kwargs: Any):
                index = self.calls
                self.calls += 1
                yield self._Response(self.rounds[min(index, 1)])

            async def aclose(self) -> None:
                return None

        events = asyncio.run(_collect(agent.run_agent_stream(
            "写一篇科研进展推文", [], settings=_settings(), client=_FakeStreamClient()
        )))
        kinds = [e["type"] for e in events]
        assert kinds.index("toolstart") < kinds.index("step") < kinds.index("done")
        start = next(e for e in events if e["type"] == "toolstart")
        assert start["tool"] == "draft_article"
        step = next(e for e in events if e["type"] == "step")["step"]
        assert step["result"]["kind"] == "draft"
        assert step["result"]["title"] == "科研进展新突破"


async def _collect(gen: Any) -> list[dict]:
    return [event async for event in gen]


def _fake_xhs_result(title: str = "开放日来啦🎉") -> dict[str, Any]:
    """小红书成稿返回：短段、无小标题、带话题标签与纯文本。"""
    base = _fake_result(title)
    base["article"] = {
        "title": title,
        "lead": "今天带你看校园。",
        "sections": [{
            "heading": "",
            "paragraphs": [{"text": "逾千名高中生到访。", "cites": ["A1"]}],
        }],
        "imageSuggestions": [],
        "tags": ["#校园开放日", "#港城莞"],
    }
    base["markdown"] = f"{title}\n\n逾千名高中生到访。 [A1]\n\n#校园开放日 #港城莞"
    base["html"] = ""
    base["plain"] = f"{title}\n\n今天带你看校园。\n\n逾千名高中生到访。\n\n#校园开放日 #港城莞"
    base["platform"] = {"id": "xhs", "name": "小红书"}
    base["style"] = {"id": "note", "name": "校园笔记", "auto": True, "platform": "xhs"}
    return base


class TestDraftArticlePlatform:
    def test_xhs_platform_passed_and_plain_exposed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[dict] = []

        async def fake_compose(topic: str, rules: list[dict], **kwargs: Any) -> dict:
            seen.append({"topic": topic, **kwargs})
            return _fake_xhs_result()

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)
        execute = agent.make_executor([])
        result = asyncio.run(
            execute("draft_article", {"topic": "写一篇开放日笔记", "platform": "xhs"})
        )

        assert seen == [
            {"topic": "写一篇开放日笔记", "settings": None, "style": "auto", "platform": "xhs"}
        ]
        data = result["structured"]
        assert data["platform"] == {"id": "xhs", "name": "小红书"}
        assert data["tags"] == ["#校园开放日", "#港城莞"]
        assert data["plain"].startswith("开放日来啦")
        # 小红书提示里要带平台名，模型据此说明
        assert "小红书" in result["text"]

    def test_cross_platform_style_falls_back_to_auto(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """小红书请求带公众号文体 speech，不能把致辞骨架带过去。"""
        seen: list[dict] = []

        async def fake_compose(topic: str, rules: list[dict], **kwargs: Any) -> dict:
            seen.append({"topic": topic, **kwargs})
            return _fake_xhs_result()

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)
        execute = agent.make_executor([])
        asyncio.run(execute("draft_article", {"topic": "开放日", "platform": "xhs", "style": "speech"}))

        assert seen[0]["style"] == "auto"
        assert seen[0]["platform"] == "xhs"

    def test_unknown_platform_falls_back_to_wechat(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[dict] = []

        async def fake_compose(topic: str, rules: list[dict], **kwargs: Any) -> dict:
            seen.append({"topic": topic, **kwargs})
            return _fake_result()

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)
        execute = agent.make_executor([])
        asyncio.run(execute("draft_article", {"topic": "科研进展", "platform": "weibo"}))

        assert seen[0]["platform"] == "wechat"

    def test_default_platform_is_wechat(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[dict] = []

        async def fake_compose(topic: str, rules: list[dict], **kwargs: Any) -> dict:
            seen.append({"topic": topic, **kwargs})
            return _fake_result()

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)
        execute = agent.make_executor([])
        asyncio.run(execute("draft_article", {"topic": "科研进展"}))

        assert seen[0]["platform"] == "wechat"


class TestExportPlatform:
    def _prepare(self, monkeypatch: pytest.MonkeyPatch, payload: dict) -> Any:
        async def fake_compose(topic: str, rules: list[dict], **kwargs: Any) -> dict:
            return payload

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)
        execute = agent.make_executor([])
        asyncio.run(execute("draft_article", {"topic": "选题", "platform": payload["platform"]["id"]}))
        return execute

    def test_xhs_export_defaults_to_plain(self, monkeypatch: pytest.MonkeyPatch) -> None:
        execute = self._prepare(monkeypatch, _fake_xhs_result())
        result = asyncio.run(execute("export_article", {}))
        assert result["structured"]["format"] == "plain"
        assert "#校园开放日" in result["structured"]["content"]

    def test_xhs_html_request_degrades_to_plain(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """小红书没有公众号版式，要 html 也不该返回空字符串。"""
        execute = self._prepare(monkeypatch, _fake_xhs_result())
        result = asyncio.run(execute("export_article", {"format": "html"}))
        assert result["structured"]["format"] == "plain"
        assert result["structured"]["content"]

    def test_wechat_export_still_markdown_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        execute = self._prepare(monkeypatch, _fake_result())
        result = asyncio.run(execute("export_article", {}))
        assert result["structured"]["format"] == "markdown"
        assert "# 科研进展新突破" in result["structured"]["content"]

    def test_revise_keeps_platform(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: list[dict] = []

        async def fake_revise(*args: Any, **kwargs: Any) -> dict:
            seen.append(kwargs)
            return _fake_xhs_result("改后的标题")

        execute = self._prepare(monkeypatch, _fake_xhs_result())
        monkeypatch.setattr(agent.compose, "revise_article", fake_revise)
        asyncio.run(execute("revise_draft", {"instruction": "标题再短一点"}))

        assert seen[0]["platform"] == "xhs"
        assert seen[0]["style"] == "auto"


class TestCrossTurnDraft:
    """跨轮续稿：上一轮成稿落盘，下一轮新 executor 能直接改稿/导出，不用重新成稿。"""

    def _run(self, monkeypatch: pytest.MonkeyPatch, session: str = "s1") -> tuple:
        async def fake_compose(topic: str, rules: list[dict], **kwargs: Any) -> dict:
            return _fake_result()

        async def fake_revise(*args: Any, **kwargs: Any) -> dict:
            return _fake_result("改后的标题")

        monkeypatch.setattr(agent.compose, "compose_article", fake_compose)
        monkeypatch.setattr(agent.compose, "revise_article", fake_revise)
        return agent

    def test_draft_then_new_executor_can_revise(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        monkeypatch.setenv("CAMPUS_SESSION_DIR", str(tmp_path / "sessions"))
        self._run(monkeypatch)

        # 第一轮：成稿
        first = agent.make_executor([], session_id="s1")
        drafted = asyncio.run(first("draft_article", {"topic": "写一篇科研进展推文"}))
        assert drafted["structured"]["kind"] == "draft"

        # 第二轮：全新 executor（模拟下一次请求），直接改稿
        second = agent.make_executor([], session_id="s1")
        revised = asyncio.run(second("revise_draft", {"instruction": "标题再短一点"}))
        assert revised["structured"]["kind"] == "revised"
        assert revised["structured"]["title"] == "改后的标题"

    def test_new_executor_can_export_without_redrafting(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        monkeypatch.setenv("CAMPUS_SESSION_DIR", str(tmp_path / "sessions"))
        self._run(monkeypatch)

        asyncio.run(
            agent.make_executor([], session_id="s2")("draft_article", {"topic": "写一篇推文"})
        )
        exported = asyncio.run(agent.make_executor([], session_id="s2")("export_article", {}))
        assert exported["structured"]["kind"] == "export"
        assert exported["structured"]["format"] == "markdown"

    def test_no_session_keeps_single_turn_behavior(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """不带 session_id 时不会跨轮恢复草稿，仍然需要先成稿。"""
        self._run(monkeypatch)
        result = asyncio.run(agent.make_executor([])("revise_draft", {"instruction": "改标题"}))
        assert result["structured"]["error"] == "no_draft"

    def test_other_session_cannot_see_draft(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        monkeypatch.setenv("CAMPUS_SESSION_DIR", str(tmp_path / "sessions"))
        self._run(monkeypatch)

        asyncio.run(
            agent.make_executor([], session_id="s3")("draft_article", {"topic": "写一篇推文"})
        )
        other = asyncio.run(
            agent.make_executor([], session_id="other")("export_article", {})
        )
        assert other["structured"]["error"] == "no_draft"
