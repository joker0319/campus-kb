"""MCP 工具服务测试：工具清单、只读工具、mock 成稿类工具与 stdio 握手。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from api import deepseek, mcp_server, skill_registry, skills

KB_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_TOOLS = {
    "search_rules",
    "search_archive",
    "compare_rule_versions",
    "archive_timeline",
    "topic_ideas",
    "review_draft",
    "draft_article",
    "recommend_figures",
    "list_skills",
    "submit_article_job",
    "submit_skill_job",
    "get_job",
    "retry_job",
    "list_kb_docs",
    "read_kb_doc",
    "save_kb_doc",
    "delete_kb_doc",
    "rebuild_kb_index",
    "list_kb_snapshots",
    "create_kb_snapshot",
    "rollback_kb_snapshot",
    "content_plan",
    "news_release",
    "principal_speech",
}


def _text(result: Any) -> str:
    """取 CallToolResult 的文本内容。"""
    return "\n".join(getattr(item, "text", str(item)) for item in result.content)


@pytest.fixture()
def mock_cfg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> deepseek.Settings:
    cfg = deepseek.Settings(ai_provider="mock")
    monkeypatch.setattr(mcp_server, "_settings", lambda: cfg)
    monkeypatch.setattr(skills, "draft_dir", lambda: tmp_path / "skill-drafts")
    return cfg


def test_lists_all_tools() -> None:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    names = {t.name for t in tools}
    assert names == EXPECTED_TOOLS
    for tool in tools:
        assert tool.description, f"工具 {tool.name} 缺少说明"


def test_search_rules_returns_hits() -> None:
    result = asyncio.run(mcp_server.mcp.call_tool("search_rules", {"keyword": "校名"}))
    text = _text(result)
    assert "规则库命中" in text or "校名" in text


def test_review_draft_reports_findings() -> None:
    result = asyncio.run(
        mcp_server.mcp.call_tool("review_draft", {"content": "本校今年排名第一。"})
    )
    text = _text(result)
    assert "规则引擎校验完成" in text


def test_draft_article_mock_writes_draft_file(mock_cfg: deepseek.Settings) -> None:
    result = asyncio.run(
        mcp_server.mcp.call_tool(
            "draft_article", {"topic": "写一篇5月1日校园开放日的报道", "platform": "wechat"}
        )
    )
    text = _text(result)
    assert "草稿文件：" in text
    assert "---" in text
    draft_line = next(line for line in text.splitlines() if line.startswith("草稿文件："))
    path = Path(draft_line.split("：", 1)[1].strip())
    assert path.exists()
    assert "5月1日校园开放日" in path.read_text(encoding="utf-8")


def test_content_plan_skill(mock_cfg: deepseek.Settings) -> None:
    result = asyncio.run(
        mcp_server.mcp.call_tool("content_plan", {"node": "开学", "count": 2})
    )
    text = _text(result)
    assert "草稿文件：" in text
    assert "内容策划" in text


def test_news_release_skill(mock_cfg: deepseek.Settings) -> None:
    result = asyncio.run(
        mcp_server.mcp.call_tool(
            "news_release",
            {"who": "香港城市大学（东莞）", "what": "举行校园开放日活动", "when": "2026年12月"},
        )
    )
    text = _text(result)
    assert "发前规范检查：" in text
    assert "草稿文件：" in text


def test_principal_speech_skill(mock_cfg: deepseek.Settings) -> None:
    result = asyncio.run(
        mcp_server.mcp.call_tool(
            "principal_speech", {"occasion": "开学典礼", "event": "2027年开学典礼"}
        )
    )
    text = _text(result)
    assert "草稿文件：" in text
    assert "致辞" in text or "离线演示" in text


def test_recommend_figures_parses_markdown(mock_cfg: deepseek.Settings) -> None:
    markdown = "## 活动亮点\n\n香港城市大学（东莞）举办校园开放日活动。\n\n## 现场交流\n\n师生与家长面对面交流。"
    result = asyncio.run(mcp_server.mcp.call_tool("recommend_figures", {"markdown": markdown}))
    text = _text(result)
    assert text.strip()  # 有索引给配图占位，无匹配给提示语，都不能是空串
    assert "配图占位" in text or "未找到" in text or "错误" in text


def test_draft_article_reports_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = deepseek.Settings(ai_provider="deepseek", deepseek_api_key="")
    monkeypatch.setattr(mcp_server, "_settings", lambda: cfg)
    result = asyncio.run(
        mcp_server.mcp.call_tool("draft_article", {"topic": "写一篇开放日报道"})
    )
    text = _text(result)
    assert text.startswith("错误：")
    assert "DEEPSEEK_API_KEY" in text


def test_stdio_server_handshake_and_call() -> None:
    """真实子进程走 stdio：initialize → list_tools → call_tool。"""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = os.environ.copy()
    env["CAMPUS_AI_PROVIDER"] = "mock"
    env["CAMPUS_EMBEDDING"] = "off"

    async def scenario() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(KB_ROOT / "tools" / "mcp_server.py")],
            env=env,
            # 故意在非项目目录启动，验证启动脚本不依赖当前工作目录
            cwd=tempfile.gettempdir(),
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                assert {t.name for t in listed.tools} == EXPECTED_TOOLS
                called = await session.call_tool(
                    "review_draft", {"content": "香港城市大学（东莞）举行开放日。"}
                )
                assert "规则引擎校验完成" in _text(called)

    asyncio.run(scenario())


def test_list_skills_tool_exposes_registry() -> None:
    result = asyncio.run(mcp_server.mcp.call_tool("list_skills", {}))
    data = json.loads(_text(result))
    names = {m["name"] for m in data["items"]}
    assert {"campus-content-plan", "campus-news-release", "campus-principal-speech"} <= names
    plan = next(m for m in data["items"] if m["name"] == "campus-content-plan")
    assert plan["mcpTool"] == "content_plan" and plan["hasInstructions"] is True
    assert plan["version"] == "1.0.0"


def test_mcp_async_skill_job_flow(
    mock_cfg: deepseek.Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """submit_skill_job → 后台执行 → get_job 查到结果；同幂等键重放不重复建单。"""
    from api import jobs as jobs_store

    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path / "data"))
    skill_registry.reset_cache()

    async def scenario() -> None:
        first = await mcp_server.mcp.call_tool(
            "submit_skill_job",
            {
                "skill": "content_plan",  # 可传 mcpTool 别名
                "params": {"node": "开学", "count": 1},
                "idempotency_key": "mcp-skill-1",
            },
        )
        data = json.loads(_text(first))
        assert data["replayed"] is False and data["status"] == "pending"
        assert data["kind"] == "skill" and data["skill"] == "campus-content-plan"
        job_id = data["id"]

        job: dict[str, Any] = {}
        for _ in range(300):
            job = json.loads(_text(await mcp_server.mcp.call_tool("get_job", {"job_id": job_id})))
            if job.get("status") == "done":
                break
            await asyncio.sleep(0.01)
        assert job["status"] == "done"
        item = job["items"][0]
        assert item["status"] == "done"
        assert item["result"]["markdown"]
        assert Path(item["draftPath"]).exists()

        replay = json.loads(
            _text(
                await mcp_server.mcp.call_tool(
                    "submit_skill_job",
                    {
                        "skill": "content_plan",
                        "params": {"node": "开学", "count": 1},
                        "idempotency_key": "mcp-skill-1",
                    },
                )
            )
        )
        assert replay["replayed"] is True and replay["id"] == job_id
        assert len(jobs_store.list_jobs(limit=100)) == 1

    asyncio.run(scenario())


def test_mcp_async_article_job_and_retry(
    mock_cfg: deepseek.Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """submit_article_job 后台失败进死信，retry_job 重排后成功。"""
    from api import pipeline

    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CAMPUS_JOB_RETRY_BASE_DELAY", "0")
    state = {"fail": True}

    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        if state["fail"]:
            raise RuntimeError("模型故障")
        yield {"type": "done", "result": {"article": {"title": f"标题：{topic}"}, "review": {"counts": {}}}}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)

    async def scenario() -> None:
        submit = json.loads(
            _text(
                await mcp_server.mcp.call_tool(
                    "submit_article_job",
                    {"topics": ["写一篇开放日推文"], "idempotency_key": "mcp-article-1"},
                )
            )
        )
        job_id = submit["id"]
        job: dict[str, Any] = {}
        for _ in range(400):
            job = json.loads(_text(await mcp_server.mcp.call_tool("get_job", {"job_id": job_id})))
            if job.get("status") == "done":
                break
            await asyncio.sleep(0.01)
        assert job["items"][0]["status"] == "dead"
        assert job["items"][0]["attempts"] == 3

        state["fail"] = False
        retried = json.loads(_text(await mcp_server.mcp.call_tool("retry_job", {"job_id": job_id})))
        assert retried["requeued"] == 1 and retried["restarted"] is True
        for _ in range(300):
            job = json.loads(_text(await mcp_server.mcp.call_tool("get_job", {"job_id": job_id})))
            if job.get("status") == "done":
                break
            await asyncio.sleep(0.01)
        assert job["items"][0]["status"] == "done"
        assert job["items"][0]["attempts"] == 1
        assert job["items"][0]["title"] == "标题：写一篇开放日推文"

    asyncio.run(scenario())


def test_skill_tools_sync_with_registry(
    mock_cfg: deepseek.Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SKILL.md 增删改 → MCP 工具随之增减（禁用 content-plan 摘掉 content_plan，新 skill 自动出现）。"""
    root = tmp_path / "skills"
    files = {
        "campus-content-plan": (
            "---\nname: campus-content-plan\ndescription: 停用\nhandler: plan_content\n"
            "enabled: false\nmcp_tool: content_plan\n---\n## 执行指令\n\nx\n"
        ),
        "demo-plan": (
            "---\nname: demo-plan\ndescription: 演示 skill\nhandler: plan_content\n"
            "mcp_tool: demo_plan\n---\n## 执行指令\n\n演示指令\n"
        ),
    }
    for folder, body in files.items():
        target = root / folder / "SKILL.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    monkeypatch.setenv("CAMPUS_SKILLS_DIR", str(root))
    skill_registry.reset_cache()
    try:
        added = mcp_server.sync_skill_tools()
        assert "demo_plan" in added and "content_plan" not in added
        names = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
        assert "demo_plan" in names and "content_plan" not in names
        assert {"news_release", "principal_speech", "list_skills"} <= names
        # 动态注册的工具可直接调用（走 run_skill → plan_content）
        result = asyncio.run(mcp_server.mcp.call_tool("demo_plan", {"node": "开学", "count": 1}))
        assert "草稿文件：" in _text(result)
    finally:
        monkeypatch.delenv("CAMPUS_SKILLS_DIR", raising=False)
        skill_registry.reset_cache()
        mcp_server.sync_skill_tools()
    assert "content_plan" in {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
