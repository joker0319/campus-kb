"""MCP 工具风险分级与角色授权测试（T1.1）。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.shared.exceptions import MCPError

from api import mcp_guard, mcp_server, skill_registry, tool_risk

KB_ROOT = Path(__file__).resolve().parent.parent

WRITE_TOOLS = {
    "draft_article",
    "submit_article_job",
    "submit_skill_job",
    "retry_job",
    "save_kb_doc",
    "rebuild_kb_index",
    "create_kb_snapshot",
}
DESTRUCTIVE_TOOLS = {"delete_kb_doc", "rollback_kb_snapshot"}
READ_TOOLS = {
    "search_rules",
    "search_archive",
    "compare_rule_versions",
    "archive_timeline",
    "topic_ideas",
    "review_draft",
    "recommend_figures",
    "list_skills",
    "get_job",
    "list_kb_docs",
    "read_kb_doc",
    "list_kb_snapshots",
}


class _Headers:
    def __init__(self, values: dict[str, str]) -> None:
        self._values = {k.lower(): v for k, v in values.items()}

    def get(self, key: str, default: str = "") -> str:
        return self._values.get(key.lower(), default)

    def items(self):  # noqa: ANN201
        return self._values.items()


def _http_ctx(method: str = "tools/call", params=None, headers: dict[str, str] | None = None):
    request = SimpleNamespace(headers=_Headers(headers or {}))
    return SimpleNamespace(method=method, params=params, request=request)


def _stdio_ctx(method: str = "tools/call", params=None):
    return SimpleNamespace(method=method, params=params, request=None)


def _run_middleware(ctx, call_next=None):
    calls: list[Any] = []

    async def _next(c):  # noqa: ANN001
        calls.append(c)
        return "ok"

    async def _main():
        return await mcp_guard.guard_middleware(ctx, call_next or _next)

    return asyncio.run(_main()), calls


def _payload(result: dict[str, Any]) -> dict[str, Any]:
    assert result["isError"] is True
    return json.loads(result["content"][0]["text"])


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "CAMPUS_MCP_API_KEY",
        "CAMPUS_MCP_API_KEYS",
        "CAMPUS_MCP_RATE_LIMIT",
        "CAMPUS_MCP_RATE_WINDOW",
        "CAMPUS_MCP_KEY_ROLES",
        "CAMPUS_SKILLS_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    mcp_guard.reset_rate_limits()
    skill_registry.reset_cache()
    yield
    skill_registry.reset_cache()


def test_tool_catalog_and_metadata_match_risk_levels() -> None:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    names = {t.name for t in tools}
    assert set(tool_risk.BASE_TOOL_RISKS) == READ_TOOLS | WRITE_TOOLS | DESTRUCTIVE_TOOLS
    assert {i["name"] for i in tool_risk.catalog()} == names
    for tool in tools:
        risk = tool_risk.risk_of(tool.name)
        assert risk in tool_risk.RISK_LEVELS
        meta = getattr(tool, "meta", None) or getattr(tool, "_meta", None)
        assert meta and meta["risk"] == risk, tool.name
        props = (tool.input_schema or {}).get("properties", {})
        if risk == tool_risk.READ:
            assert "confirm" not in props, tool.name
            assert tool.annotations.read_only_hint is True
        else:
            assert "confirm" in props, tool.name
            assert tool.annotations.read_only_hint is False
        if risk == tool_risk.DESTRUCTIVE:
            assert "approval_id" in props, tool.name
            assert tool.annotations.destructive_hint is True
    for name in READ_TOOLS:
        assert tool_risk.risk_of(name) == tool_risk.READ
    for name in WRITE_TOOLS:
        assert tool_risk.risk_of(name) == tool_risk.WRITE
    for name in DESTRUCTIVE_TOOLS:
        assert tool_risk.risk_of(name) == tool_risk.DESTRUCTIVE
    for skill_tool in ("content_plan", "news_release", "principal_speech"):
        assert tool_risk.risk_of(skill_tool) == tool_risk.WRITE


def test_unknown_tool_fails_closed_as_destructive() -> None:
    assert tool_risk.risk_of("drop_database") == tool_risk.DESTRUCTIVE
    assert tool_risk.authorize("drop_database", "editor", {"confirm": True})["error"]["code"] == "forbidden"
    denied = tool_risk.authorize("drop_database", "admin", {})
    assert denied is not None and denied["error"]["code"] == "confirmation_required"
    assert tool_risk.authorize("drop_database", "admin", {"confirm": True}) is None


def test_skill_risk_from_skill_md(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "skills"
    files = {
        "demo-read": (
            "---\nname: demo-read\ndescription: 只读 skill\nhandler: plan_content\n"
            "risk: read\nmcp_tool: demo_read\n---\n## 执行指令\n\nx\n"
        ),
        "demo-bad": (
            "---\nname: demo-bad\ndescription: 非法风险声明\nhandler: plan_content\n"
            "risk: whatever\nmcp_tool: demo_bad\n---\n## 执行指令\n\nx\n"
        ),
    }
    for folder, body in files.items():
        target = root / folder / "SKILL.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    monkeypatch.setenv("CAMPUS_SKILLS_DIR", str(root))
    skill_registry.reset_cache()
    assert tool_risk.risk_of("demo_read") == tool_risk.READ
    assert tool_risk.risk_of("demo_bad") == tool_risk.DESTRUCTIVE
    meta = {m["name"]: m for m in skill_registry.list_skills()}
    assert meta["demo-read"]["risk"] == "read"
    assert meta["demo-bad"]["risk"] == "destructive"

    try:
        mcp_server.sync_skill_tools()
        tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
        assert tools["demo_read"].meta["risk"] == "read"
        assert "confirm" not in (tools["demo_read"].input_schema or {}).get("properties", {})
        assert "confirm" in (tools["demo_bad"].input_schema or {}).get("properties", {})
        assert tools["demo_read"].annotations.read_only_hint is True
        assert tools["demo_bad"].annotations.destructive_hint is True
    finally:
        monkeypatch.delenv("CAMPUS_SKILLS_DIR", raising=False)
        skill_registry.reset_cache()
        mcp_server.sync_skill_tools()


def test_role_matrix_and_allowed_tools() -> None:
    assert [tool_risk.role_allows("viewer", r) for r in ("read", "write", "destructive")] == [
        True,
        False,
        False,
    ]
    assert [tool_risk.role_allows("editor", r) for r in ("read", "write", "destructive")] == [
        True,
        True,
        False,
    ]
    assert [tool_risk.role_allows("admin", r) for r in ("read", "write", "destructive")] == [
        True,
        True,
        True,
    ]
    assert not any(tool_risk.role_allows("nobody", r) for r in tool_risk.RISK_LEVELS)
    viewer = tool_risk.allowed_tools("viewer")
    assert viewer <= READ_TOOLS
    assert not (viewer & WRITE_TOOLS)
    editor = tool_risk.allowed_tools("editor")
    assert WRITE_TOOLS <= editor and READ_TOOLS <= editor
    assert tool_risk.allowed_tools("admin") >= editor


def test_principal_role_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    assert tool_risk.principal_role("stdio") == "admin"
    assert tool_risk.principal_role("unlisted") == "editor"
    monkeypatch.setenv(
        "CAMPUS_MCP_KEY_ROLES",
        "claude:viewer, cursor:admin, broken:nonsense, noColon",
    )
    assert tool_risk.key_roles() == {
        "claude": "viewer",
        "cursor": "admin",
        "broken": "viewer",
    }
    assert tool_risk.principal_role("claude") == "viewer"
    assert tool_risk.principal_role("cursor") == "admin"
    assert tool_risk.principal_role("broken") == "viewer"
    assert tool_risk.principal_role("unlisted") == "editor"
    assert tool_risk.principal_role("stdio") == "admin"


def test_authorize_matrix() -> None:
    assert tool_risk.authorize("search_rules", "viewer", {}) is None

    denied = tool_risk.authorize("draft_article", "viewer", {"confirm": True})
    assert denied is not None and denied["ok"] is False
    err = denied["error"]
    assert err["code"] == "forbidden"
    assert err["tool"] == "draft_article" and err["risk"] == "write" and err["role"] == "viewer"
    assert set(err["required_roles"]) == {"admin", "editor"}

    need_confirm = tool_risk.authorize("draft_article", "editor", {})
    assert need_confirm is not None
    assert need_confirm["error"]["code"] == "confirmation_required"
    assert need_confirm["error"]["confirm_required"] is True
    assert tool_risk.authorize("draft_article", "editor", {"confirm": "true"}) is not None
    assert tool_risk.authorize("draft_article", "editor", {"confirm": 1}) is not None
    assert tool_risk.authorize("draft_article", "editor", {"confirm": True}) is None
    assert tool_risk.authorize("content_plan", "editor", {"confirm": True}) is None

    denied_destructive = tool_risk.authorize("drop_database", "editor", {"confirm": True})
    assert denied_destructive is not None and denied_destructive["error"]["code"] == "forbidden"
    assert tool_risk.authorize("drop_database", "admin", {})["error"]["code"] == "confirmation_required"
    assert tool_risk.authorize("drop_database", "admin", {"confirm": True}) is None


def test_middleware_returns_structured_refusal_without_calling_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CAMPUS_MCP_API_KEYS", "reader:key-r,writer:key-w")
    monkeypatch.setenv("CAMPUS_MCP_KEY_ROLES", "reader:viewer,writer:editor")

    result, calls = _run_middleware(
        _http_ctx(
            params={"name": "draft_article", "arguments": {"topic": "x"}},
            headers={"X-API-Key": "key-r"},
        )
    )
    assert calls == []
    payload = _payload(result)
    assert payload["ok"] is False and payload["error"]["code"] == "forbidden"
    assert payload["error"]["role"] == "viewer"

    # 写角色未确认 → 仍被拦下，不进入工具
    result, calls = _run_middleware(
        _http_ctx(
            params={"name": "draft_article", "arguments": {"topic": "x"}},
            headers={"X-API-Key": "key-w"},
        )
    )
    assert calls == []
    payload = _payload(result)
    assert payload["error"]["code"] == "confirmation_required"
    assert payload["error"]["risk"] == "write"

    # 显式 confirm=true 才放行
    result, calls = _run_middleware(
        _http_ctx(
            params={"name": "draft_article", "arguments": {"topic": "x", "confirm": True}},
            headers={"X-API-Key": "key-w"},
        )
    )
    assert result == "ok" and len(calls) == 1

    # 只读工具对 viewer 直接放行，不需要确认
    result, calls = _run_middleware(
        _http_ctx(
            params={"name": "search_rules", "arguments": {"keyword": "校名"}},
            headers={"X-API-Key": "key-r"},
        )
    )
    assert result == "ok" and len(calls) == 1


def test_middleware_tools_list_filtered_by_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_MCP_API_KEYS", "reader:key-r,writer:key-w,boss:key-a")
    monkeypatch.setenv(
        "CAMPUS_MCP_KEY_ROLES", "reader:viewer,writer:editor,boss:admin"
    )
    all_tools = [{"name": name} for name in sorted(tool_risk.BASE_TOOL_RISKS)] + [
        {"name": "delete_everything"}
    ]

    async def _next(_ctx):  # noqa: ANN001
        return {"tools": all_tools}

    def listed(headers: dict[str, str] | None, primary=None):
        ctx = _http_ctx(method="tools/list", params={}, headers=headers) if primary is None else primary
        result, _ = _run_middleware(ctx, _next)
        return {item["name"] for item in result["tools"]}

    viewer_names = listed({"X-API-Key": "key-r"})
    assert viewer_names and viewer_names <= READ_TOOLS
    assert not (viewer_names & WRITE_TOOLS)
    assert not (viewer_names & DESTRUCTIVE_TOOLS)

    editor_names = listed({"X-API-Key": "key-w"})
    assert WRITE_TOOLS <= editor_names and READ_TOOLS <= editor_names
    assert "delete_everything" not in editor_names
    assert not (editor_names & DESTRUCTIVE_TOOLS)

    admin_names = listed({"X-API-Key": "key-a"})
    assert "delete_everything" in admin_names and WRITE_TOOLS <= admin_names
    assert DESTRUCTIVE_TOOLS <= admin_names

    # stdio 视为 admin
    stdio_names = listed(None, primary=_stdio_ctx(method="tools/list", params={}))
    assert "delete_everything" in stdio_names


def test_stdio_write_tool_requires_confirm_end_to_end(tmp_path: Path) -> None:
    """真实子进程走 stdio：无 confirm 的写工具得到结构化拒绝，带 confirm 正常执行。"""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = os.environ.copy()
    env["CAMPUS_AI_PROVIDER"] = "mock"
    env["CAMPUS_EMBEDDING"] = "off"
    env["CAMPUS_DATA_DIR"] = str(tmp_path / "data")
    env["CAMPUS_DATABASE_URL"] = f"sqlite:///{(tmp_path / 'e2e.db').as_posix()}"

    async def scenario() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(KB_ROOT / "tools" / "mcp_server.py")],
            env=env,
            cwd=tempfile.gettempdir(),
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                by_name = {t.name: t for t in listed.tools}
                assert by_name["draft_article"].meta["risk"] == "write"
                assert by_name["search_rules"].meta["risk"] == "read"
                assert "confirm" in by_name["draft_article"].input_schema["properties"]

                denied = await session.call_tool(
                    "draft_article", {"topic": "写一篇开放日报道"}
                )
                assert denied.is_error is True
                payload = json.loads(denied.content[0].text)
                assert payload["error"]["code"] == "confirmation_required"

                ok = await session.call_tool(
                    "draft_article",
                    {"topic": "写一篇开放日报道", "confirm": True},
                )
                assert not ok.is_error
                assert "草稿文件：" in ok.content[0].text

    asyncio.run(scenario())
