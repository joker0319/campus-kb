"""动态 Skill 注册表：SKILL.md 元数据解析、扫描合并、热加载与按名分发。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from api import skill_registry, skills


def _write_skill(root: Path, folder: str, body: str) -> Path:
    target = root / folder / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    return target


@pytest.fixture(autouse=True)
def _clean_registry(monkeypatch: pytest.MonkeyPatch) -> Any:
    skill_registry.reset_cache()
    yield
    skill_registry.reset_cache()


class TestFrontmatter:
    def test_parse_basic_and_quotes(self) -> None:
        meta = skill_registry.parse_frontmatter(
            '---\nname: demo\ndescription: "带: 冒号 的说明"\nhandler: plan_content\nversion: 2\n---\n正文'
        )
        assert meta["name"] == "demo"
        assert meta["description"] == "带: 冒号 的说明"
        assert meta["handler"] == "plan_content" and meta["version"] == "2"

    def test_no_frontmatter_returns_empty(self) -> None:
        assert skill_registry.parse_frontmatter("# 只有正文\nname: x") == {}

    def test_repo_skills_are_discovered(self) -> None:
        names = {m["name"] for m in skill_registry.list_skills()}
        assert {"campus-content-plan", "campus-news-release", "campus-principal-speech"} <= names
        meta = skill_registry.get_skill("campus-content-plan")
        assert meta is not None and meta["handler"] == "plan_content"
        assert meta["version"] == "1.0.0" and meta["enabled"] is True
        assert meta["source"].endswith("campus-content-plan/SKILL.md")
        assert meta["description"]


class TestDynamicLoading:
    def test_scan_enabled_disabled_and_hot_reload(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CAMPUS_SKILLS_DIR", str(tmp_path / "empty"))  # 不影响默认根合并
        root = tmp_path / "skills"
        monkeypatch.setenv("CAMPUS_SKILLS_DIR", str(root) + ":" + str(tmp_path / "empty"))
        md = _write_skill(
            root,
            "alpha",
            "---\nname: alpha\ndescription: 甲\nhandler: plan_content\nversion: 1\ndescription: 甲\n---\n正文",
        )
        _write_skill(
            root,
            "beta",
            "---\nname: beta\ndescription: 乙\nhandler: write_news\nenabled: false\n---\n正文",
        )
        listed = {m["name"]: m for m in skill_registry.list_skills()}
        assert "alpha" in listed and "beta" not in listed
        all_items = {m["name"]: m for m in skill_registry.list_skills(include_disabled=True)}
        assert all_items["beta"]["enabled"] is False

        # 改 SKILL.md 停用 alpha → 签名变化自动重读，无需重启
        md.write_text(
            "---\nname: alpha\ndescription: 甲\nhandler: plan_content\nenabled: false\n---\n正文",
            encoding="utf-8",
        )
        assert skill_registry.get_skill("alpha")["enabled"] is False
        assert "alpha" not in {m["name"] for m in skill_registry.list_skills()}

    def test_same_name_first_root_wins(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        first, second = tmp_path / "one", tmp_path / "two"
        _write_skill(first, "dup", "---\nname: same\ndescription: 先\n---\n")
        _write_skill(second, "dup", "---\nname: same\ndescription: 后\n---\n")
        monkeypatch.setenv("CAMPUS_SKILLS_DIR", f"{first}:{second}")
        assert skill_registry.get_skill("same")["description"] == "先"


class TestDispatch:
    def test_run_dispatches_and_filters_params(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, Any] = {}

        async def fake_plan(
            node: str, *, count: int = 5, platform: str = "wechat",
            rules: Any = None, settings: Any = None, client: Any = None,
        ) -> dict:
            captured.update(node=node, count=count, platform=platform, rules=rules)
            return {"kind": "plan", "node": node, "count": count}

        monkeypatch.setattr(skills, "plan_content", fake_plan)
        out = __import__("asyncio").run(
            skill_registry.run_skill(
                "campus-content-plan",
                {"node": "圣诞", "count": 3, "unknownField": "x"},
                rules=[{"id": "r1"}],
            )
        )
        assert out == {"kind": "plan", "node": "圣诞", "count": 3}
        assert captured["node"] == "圣诞" and captured["count"] == 3
        assert captured["rules"] == [{"id": "r1"}]

    def test_missing_required_param_rejected(self) -> None:
        with pytest.raises(ValueError, match="缺少必填参数：node"):
            __import__("asyncio").run(
                skill_registry.run_skill("campus-content-plan", {"count": 3})
            )

    def test_unknown_or_disabled_or_bad_handler(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio

        with pytest.raises(ValueError, match="未注册"):
            asyncio.run(skill_registry.run_skill("nope", {}))

        root = tmp_path / "skills"
        _write_skill(root, "off", "---\nname: off\ndescription: x\nhandler: plan_content\nenabled: false\n---\n")
        _write_skill(root, "bad", "---\nname: bad\ndescription: x\nhandler: not_a_function\n---\n")
        monkeypatch.setenv("CAMPUS_SKILLS_DIR", str(root))
        with pytest.raises(ValueError, match="已停用"):
            asyncio.run(skill_registry.run_skill("off", {"node": "开学"}))
        with pytest.raises(ValueError, match="handler 不存在"):
            asyncio.run(skill_registry.run_skill("bad", {}))


class TestApi:
    def test_list_skills_endpoint(self, signed_in_client: Any) -> None:
        res = signed_in_client.get("/api/skills")
        assert res.status_code == 200
        body = res.json()
        names = {m["name"] for m in body["items"]}
        assert body["total"] == len(body["items"]) >= 3
        assert "campus-news-release" in names

    def test_run_skill_endpoint_and_422(self, signed_in_client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        async def fake_plan(node: str, **kwargs: Any) -> dict:
            return {"kind": "plan", "title": f"策划｜{node}", "markdown": "# x", "draftPath": "/tmp/p.md", "references": []}

        monkeypatch.setattr(skills, "plan_content", fake_plan)
        res = signed_in_client.post("/api/skills/run", json={"skill": "campus-content-plan", "params": {"node": "圣诞"}})
        assert res.status_code == 200
        assert res.json()["title"] == "策划｜圣诞"

        bad = signed_in_client.post("/api/skills/run", json={"skill": "campus-content-plan", "params": {}})
        assert bad.status_code == 422
        unknown = signed_in_client.post("/api/skills/run", json={"skill": "ghost", "params": {}})
        assert unknown.status_code == 422


class TestAgentBrief:
    def test_build_messages_injects_brief_and_limits_recent(self) -> None:
        from api import agent

        history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(20)]
        msgs = agent._build_messages("现在的问题", history, brief="- 问：旧问题｜答：旧回答")
        assert "【早前对话摘要】" in msgs[0]["content"]
        assert "旧问题" in msgs[0]["content"]
        # 最近 RECENT_TURNS 轮原文（12 条）+ 本轮提问，更早的不再整段进 prompt
        assert len(msgs) == 1 + agent.RECENT_TURNS * 2 + 1
        assert msgs[1]["content"] == "m8" and msgs[-1]["content"] == "现在的问题"

    def test_build_messages_without_brief_keeps_system_clean(self) -> None:
        from api import agent

        msgs = agent._build_messages("你好", [], brief="")
        assert msgs[0]["content"] == agent.SYSTEM_PROMPT
        assert len(msgs) == 2


class TestInstructions:
    """SKILL.md 的 `## 执行指令` 就是执行提示词：解析、热加载、驱动真实执行。"""

    def test_parse_keeps_numbered_subheading_and_stops_at_next_section(self) -> None:
        text = (
            "---\nname: x\n---\n\n## 用途\n说明\n\n"
            "## 执行指令\n\n规则：\n## 1. 小节\n- 版本1要点\n\n## 边界\n尾部说明"
        )
        assert skill_registry.parse_instructions(text) == "规则：\n## 1. 小节\n- 版本1要点"

    def test_parse_returns_empty_without_section(self) -> None:
        assert skill_registry.parse_instructions("---\nname: x\n---\n\n# 标题\n正文") == ""

    def test_repo_skills_have_instructions_and_mcp_tool(self) -> None:
        meta = skill_registry.get_skill("campus-content-plan")
        assert meta is not None
        assert meta["hasInstructions"] is True and meta["mcpTool"] == "content_plan"
        text = skill_registry.instructions("campus-content-plan")
        assert "选题清单" in text and "借鉴要点" in text
        assert skill_registry.get_skill("campus-principal-speech")["mcpTool"] == "principal_speech"

    def test_instructions_hot_reload(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = tmp_path / "skills"
        md = _write_skill(
            root,
            "campus-content-plan",
            "---\nname: campus-content-plan\ndescription: 甲\nhandler: plan_content\n---\n"
            "## 执行指令\n\n旧指令\n",
        )
        monkeypatch.setenv("CAMPUS_SKILLS_DIR", str(root))
        assert skill_registry.instructions("campus-content-plan") == "旧指令"
        md.write_text(
            "---\nname: campus-content-plan\ndescription: 甲\nhandler: plan_content\n---\n"
            "## 执行指令\n\n热更新后的新指令（更长一些）\n",
            encoding="utf-8",
        )
        assert "热更新后的新指令" in skill_registry.instructions("campus-content-plan")


class TestSkillMdDrivesExecution:
    def test_plan_content_uses_instructions_from_skill_md(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "skills"
        _write_skill(
            root,
            "campus-content-plan",
            "---\nname: campus-content-plan\ndescription: 覆盖\nhandler: plan_content\n---\n"
            "## 执行指令\n\n【自定义执行指令】只按这段执行 SENTINEL-PLAN\n",
        )
        monkeypatch.setenv("CAMPUS_SKILLS_DIR", str(root))
        captured: dict[str, str] = {}

        async def fake_call(system_prompt: str, user_prompt: str, settings=None, client=None) -> str:
            captured["system"] = system_prompt
            return "# 内容策划｜开学｜公众号\n"

        monkeypatch.setattr(skills, "_call_text", fake_call)
        asyncio.run(skills.plan_content("开学", count=1))
        assert "SENTINEL-PLAN" in captured["system"]
        # 代码里的默认策划提示词没有生效；事实红线仍由代码追加
        assert "你是香港城市大学（东莞）媒体传讯处的内容策划编辑" not in captured["system"]
        assert "【事实与引用红线" in captured["system"]

    def test_speech_uses_instructions_from_skill_md(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "skills"
        _write_skill(
            root,
            "campus-principal-speech",
            "---\nname: campus-principal-speech\ndescription: 覆盖\nhandler: write_speech\n---\n"
            "## 执行指令\n\n【自定义致辞指令】SENTINEL-SPEECH\n",
        )
        monkeypatch.setenv("CAMPUS_SKILLS_DIR", str(root))
        captured: dict[str, str] = {}

        async def fake_call(system_prompt: str, user_prompt: str, settings=None, client=None) -> str:
            captured["system"] = system_prompt
            return "# 在开学典礼上的致辞\n\n各位来宾：\n"

        monkeypatch.setattr(skills, "_call_text", fake_call)
        asyncio.run(skills.write_speech("开学典礼", event="2027年开学典礼"))
        assert "SENTINEL-SPEECH" in captured["system"]
        assert "【事实与引用红线" in captured["system"]
        # 文风档仍由代码拼接在后面
        assert "致辞" in captured["system"]

    def test_news_uses_instructions_from_skill_md(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "skills"
        _write_skill(
            root,
            "campus-news-release",
            "---\nname: campus-news-release\ndescription: 覆盖\nhandler: write_news\n---\n"
            "## 执行指令\n\n【自定义新闻指令】SENTINEL-NEWS\n",
        )
        monkeypatch.setenv("CAMPUS_SKILLS_DIR", str(root))
        seen: dict[str, str] = {}

        async def fake_compose(topic, rules, **kwargs):
            seen["extra"] = kwargs.get("extra_instructions", "")
            return {"article": {"title": "标题"}, "markdown": "# 标题\n\n正文"}

        monkeypatch.setattr(skills.compose, "compose_article", fake_compose)
        asyncio.run(skills.write_news("我校", "举行签约仪式", rules=[]))
        assert "SENTINEL-NEWS" in seen["extra"]
        assert "【事实与引用红线" in seen["extra"]


class TestInstructions:
    """SKILL.md 的 `## 执行指令` 就是执行提示词：解析、热加载、驱动真实执行。"""

    def test_parse_keeps_numbered_subheading_and_stops_at_next_section(self) -> None:
        text = (
            "---\nname: x\n---\n\n## 用途\n说明\n\n"
            "## 执行指令\n\n规则：\n## 1. 小节\n- 版本1要点\n\n## 边界\n尾部说明"
        )
        assert skill_registry.parse_instructions(text) == "规则：\n## 1. 小节\n- 版本1要点"

    def test_parse_returns_empty_without_section(self) -> None:
        assert skill_registry.parse_instructions("---\nname: x\n---\n\n# 标题\n正文") == ""

    def test_repo_skills_have_instructions_and_mcp_tool(self) -> None:
        meta = skill_registry.get_skill("campus-content-plan")
        assert meta is not None
        assert meta["hasInstructions"] is True and meta["mcpTool"] == "content_plan"
        text = skill_registry.instructions("campus-content-plan")
        assert "选题清单" in text and "借鉴要点" in text
        assert skill_registry.get_skill("campus-principal-speech")["mcpTool"] == "principal_speech"

    def test_instructions_hot_reload(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = tmp_path / "skills"
        md = _write_skill(
            root,
            "campus-content-plan",
            "---\nname: campus-content-plan\ndescription: 甲\nhandler: plan_content\n---\n"
            "## 执行指令\n\n旧指令\n",
        )
        monkeypatch.setenv("CAMPUS_SKILLS_DIR", str(root))
        assert skill_registry.instructions("campus-content-plan") == "旧指令"
        md.write_text(
            "---\nname: campus-content-plan\ndescription: 甲\nhandler: plan_content\n---\n"
            "## 执行指令\n\n热更新后的新指令（更长一些）\n",
            encoding="utf-8",
        )
        assert "热更新后的新指令" in skill_registry.instructions("campus-content-plan")


class TestSkillMdDrivesExecution:
    def test_plan_content_uses_instructions_from_skill_md(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "skills"
        _write_skill(
            root,
            "campus-content-plan",
            "---\nname: campus-content-plan\ndescription: 覆盖\nhandler: plan_content\n---\n"
            "## 执行指令\n\n【自定义执行指令】只按这段执行 SENTINEL-PLAN\n",
        )
        monkeypatch.setenv("CAMPUS_SKILLS_DIR", str(root))
        captured: dict[str, str] = {}

        async def fake_call(system_prompt: str, user_prompt: str, settings=None, client=None) -> str:
            captured["system"] = system_prompt
            return "# 内容策划｜开学｜公众号\n"

        monkeypatch.setattr(skills, "_call_text", fake_call)
        asyncio.run(skills.plan_content("开学", count=1))
        assert "SENTINEL-PLAN" in captured["system"]
        # 代码里的默认策划提示词没有生效；事实红线仍由代码追加
        assert "你是香港城市大学（东莞）媒体传讯处的内容策划编辑" not in captured["system"]
        assert "【事实与引用红线" in captured["system"]

    def test_speech_uses_instructions_from_skill_md(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "skills"
        _write_skill(
            root,
            "campus-principal-speech",
            "---\nname: campus-principal-speech\ndescription: 覆盖\nhandler: write_speech\n---\n"
            "## 执行指令\n\n【自定义致辞指令】SENTINEL-SPEECH\n",
        )
        monkeypatch.setenv("CAMPUS_SKILLS_DIR", str(root))
        captured: dict[str, str] = {}

        async def fake_call(system_prompt: str, user_prompt: str, settings=None, client=None) -> str:
            captured["system"] = system_prompt
            return "# 在开学典礼上的致辞\n\n各位来宾：\n"

        monkeypatch.setattr(skills, "_call_text", fake_call)
        asyncio.run(skills.write_speech("开学典礼", event="2027年开学典礼"))
        assert "SENTINEL-SPEECH" in captured["system"]
        assert "【事实与引用红线" in captured["system"]
        # 文风档仍由代码拼接在后面
        assert "致辞" in captured["system"]

    def test_news_uses_instructions_from_skill_md(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "skills"
        _write_skill(
            root,
            "campus-news-release",
            "---\nname: campus-news-release\ndescription: 覆盖\nhandler: write_news\n---\n"
            "## 执行指令\n\n【自定义新闻指令】SENTINEL-NEWS\n",
        )
        monkeypatch.setenv("CAMPUS_SKILLS_DIR", str(root))
        seen: dict[str, str] = {}

        async def fake_compose(topic, rules, **kwargs):
            seen["extra"] = kwargs.get("extra_instructions", "")
            return {"article": {"title": "标题"}, "markdown": "# 标题\n\n正文"}

        monkeypatch.setattr(skills.compose, "compose_article", fake_compose)
        asyncio.run(skills.write_news("我校", "举行签约仪式", rules=[]))
        assert "SENTINEL-NEWS" in seen["extra"]
        assert "【事实与引用红线" in seen["extra"]
