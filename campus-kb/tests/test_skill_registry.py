"""动态 Skill 注册表：SKILL.md 元数据解析、扫描合并、热加载与按名分发。"""

from __future__ import annotations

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
