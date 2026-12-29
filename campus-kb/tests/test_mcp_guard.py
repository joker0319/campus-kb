"""MCP 鉴权与限流中间件测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from mcp.shared.exceptions import MCPError

from api import mcp_guard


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


def _run(ctx, call_next=None):
    calls: list[object] = []

    async def _next(c):  # noqa: ANN001
        calls.append(c)
        return "ok"

    async def _main():
        return await mcp_guard.guard_middleware(ctx, call_next or _next)

    result = asyncio.run(_main())
    return result, calls


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "CAMPUS_MCP_API_KEY",
        "CAMPUS_MCP_API_KEYS",
        "CAMPUS_MCP_RATE_LIMIT",
        "CAMPUS_MCP_RATE_WINDOW",
        "CAMPUS_MCP_KEY_ROLES",
    ):
        monkeypatch.delenv(name, raising=False)
    mcp_guard.reset_rate_limits()


def test_configured_keys_single_and_multi(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_MCP_API_KEY", "secret-1")
    assert mcp_guard.configured_keys() == {"default": "secret-1"}

    monkeypatch.delenv("CAMPUS_MCP_API_KEY")
    monkeypatch.setenv("CAMPUS_MCP_API_KEYS", "claude:key-a, cursor:key-b")
    assert mcp_guard.configured_keys() == {"claude": "key-a", "cursor": "key-b"}


def test_authenticate_accepts_x_api_key_and_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_MCP_API_KEYS", "claude:key-a,cursor:key-b")
    assert mcp_guard.authenticate({"X-API-Key": "key-a"}) == "claude"
    assert mcp_guard.authenticate({"Authorization": "Bearer key-b"}) == "cursor"
    assert mcp_guard.authenticate(_Headers({"authorization": "bearer key-a"})) == "claude"


def test_authenticate_rejects_missing_bad_and_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(MCPError) as exc:
        mcp_guard.authenticate({"X-API-Key": "anything"})
    assert exc.value.code == mcp_guard.UNAUTHORIZED
    assert "未配置" in exc.value.message

    monkeypatch.setenv("CAMPUS_MCP_API_KEY", "secret-1")
    with pytest.raises(MCPError) as exc2:
        mcp_guard.authenticate({})
    assert exc2.value.code == mcp_guard.UNAUTHORIZED
    assert "缺少" in exc2.value.message

    with pytest.raises(MCPError) as exc3:
        mcp_guard.authenticate({"X-API-Key": "wrong"})
    assert exc3.value.code == mcp_guard.UNAUTHORIZED
    assert "无效" in exc3.value.message


def test_http_middleware_requires_valid_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_MCP_API_KEY", "secret-1")
    result, calls = _run(_http_ctx(headers={"X-API-Key": "secret-1"}))
    assert result == "ok" and len(calls) == 1

    with pytest.raises(MCPError):
        _run(_http_ctx(headers={"X-API-Key": "bad"}))
    with pytest.raises(MCPError):
        _run(_http_ctx(headers={}))


def test_stdio_middleware_does_not_require_key(monkeypatch: pytest.MonkeyPatch) -> None:
    # 即使未配置任何 HTTP key，stdio 本地通道也应放行
    result, calls = _run(_stdio_ctx(method="tools/call", params={"name": "list_skills"}))
    assert result == "ok" and len(calls) == 1


def test_rate_limit_sliding_window_per_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_MCP_API_KEYS", "a:key-a,b:key-b")
    monkeypatch.setenv("CAMPUS_MCP_RATE_LIMIT", "2")
    monkeypatch.setenv("CAMPUS_MCP_RATE_WINDOW", "60")
    ctx_a = _http_ctx(params={"name": "search_rules"}, headers={"X-API-Key": "key-a"})
    assert _run(ctx_a)[0] == "ok"
    assert _run(ctx_a)[0] == "ok"
    with pytest.raises(MCPError) as exc:
        _run(ctx_a)
    assert exc.value.code == mcp_guard.RATE_LIMITED
    assert "限流" in exc.value.message

    # 另一个主体独立计数
    ctx_b = _http_ctx(params={"name": "search_rules"}, headers={"X-API-Key": "key-b"})
    assert _run(ctx_b)[0] == "ok"


def test_rate_limit_only_counts_tools_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_MCP_API_KEY", "secret-1")
    monkeypatch.setenv("CAMPUS_MCP_RATE_LIMIT", "1")
    headers = {"X-API-Key": "secret-1"}
    init = _http_ctx(method="initialize", params={}, headers=headers)
    listed = _http_ctx(method="tools/list", params={}, headers=headers)
    assert _run(init)[0] == "ok"
    assert _run(listed)[0] == "ok"
    assert _run(listed)[0] == "ok"  # 发现类请求不占用工具调用额度
    assert _run(_http_ctx(method="tools/call", params={"name": "list_skills"}, headers=headers))[0] == "ok"
    with pytest.raises(MCPError):
        _run(_http_ctx(method="tools/call", params={"name": "list_skills"}, headers=headers))


def test_guard_middleware_registered_on_server() -> None:
    from api import mcp_server

    assert mcp_guard.guard_middleware in mcp_server.mcp.middleware
