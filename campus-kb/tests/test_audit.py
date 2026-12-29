"""MCP 工具调用审计测试（T1.2）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from api import audit, auth, db, mcp_guard, models, skill_registry
from api.main import app


class _Headers:
    def __init__(self, values: dict[str, str]) -> None:
        self._values = {k.lower(): v for k, v in values.items()}

    def get(self, key: str, default: str = "") -> str:
        return self._values.get(key.lower(), default)

    def items(self):  # noqa: ANN201
        return self._values.items()


@pytest.fixture(autouse=True)
def _db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    auth.clear_codes()
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "1")
    monkeypatch.setenv("CAMPUS_AUTH_SECRET", "test-secret-audit")
    monkeypatch.delenv("CAMPUS_ADMIN_EMAILS", raising=False)
    url = f"sqlite:///{(tmp_path / 'audit.db').resolve().as_posix()}"
    monkeypatch.setenv("CAMPUS_DATABASE_URL", url)
    db.init_db()
    yield url
    auth.clear_codes()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "CAMPUS_MCP_API_KEY",
        "CAMPUS_MCP_API_KEYS",
        "CAMPUS_MCP_RATE_LIMIT",
        "CAMPUS_MCP_RATE_WINDOW",
        "CAMPUS_MCP_KEY_ROLES",
        "CAMPUS_MCP_APPROVAL_TTL",
        "CAMPUS_SKILLS_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    mcp_guard.reset_rate_limits()
    skill_registry.reset_cache()
    yield
    skill_registry.reset_cache()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _login(client: TestClient, email: str) -> str:
    auth.clear_codes()
    code = client.post("/api/auth/code", json={"email": email}).json()["dev_code"]
    resp = client.post("/api/auth/verify", json={"email": email, "code": code})
    assert resp.status_code == 200
    return resp.json()["token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _http_ctx(tool: str, arguments: Any, headers: dict[str, str] | None = None):
    request = SimpleNamespace(headers=_Headers(headers or {}))
    return SimpleNamespace(
        method="tools/call",
        params={"name": tool, "arguments": arguments},
        request=request,
    )


def _stdio_ctx(tool: str, arguments: Any):
    return SimpleNamespace(
        method="tools/call",
        params={"name": tool, "arguments": arguments},
        request=None,
    )


def _run_middleware(ctx: Any, call_next: Any = None):
    calls: list[Any] = []

    async def _next(c):  # noqa: ANN001
        calls.append(c)
        return "executed"

    async def _main():
        return await mcp_guard.guard_middleware(ctx, call_next or _next)

    return asyncio.run(_main()), calls


def _payload(result: dict[str, Any]) -> dict[str, Any]:
    assert result["isError"] is True
    return json.loads(result["content"][0]["text"])


def _rows(action: str = audit.ACTION_TOOL_CALL) -> list[models.AuditRecord]:
    with db.session_scope() as session:
        return list(
            session.scalars(
                select(models.AuditRecord)
                .where(models.AuditRecord.action == action)
                .order_by(models.AuditRecord.at, models.AuditRecord.id)
            ).all()
        )


# ---------------------------------------------------------------- 拒绝路径审计


def test_denied_call_is_audited_with_redacted_args(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_MCP_API_KEYS", "claude:key-v")
    monkeypatch.setenv("CAMPUS_MCP_KEY_ROLES", "claude:viewer")
    long_text = "x" * 500
    arguments = {
        "title": "测试标题",
        "api_key": "sk-secret-123",
        "token": "tok-secret",
        "password": "p@ss",
        "Authorization": "Bearer abc",
        "cookie": "sid=1",
        "body": long_text,
        "nested": {"access_secret": "nested-secret", "keep": "ok"},
    }
    result, calls = _run_middleware(
        _http_ctx("draft_article", arguments, headers={"X-API-Key": "key-v"})
    )
    assert calls == []
    body = _payload(result)
    assert body["error"]["code"] == "forbidden"

    rows = _rows()
    assert len(rows) == 1
    row = rows[0]
    assert row.actor == "claude" and row.target_id == "draft_article"
    assert row.target_type == "tool" and row.action == audit.ACTION_TOOL_CALL
    assert row.risk == "write" and row.status == audit.STATUS_DENIED
    detail = row.detail
    assert detail["role"] == "viewer" and detail["transport"] == "http"
    assert detail["code"] == "forbidden"
    assert "无权调用" in detail["message"]
    assert len(detail["argsDigest"]) == 64
    assert detail["durationMs"] >= 0
    summary = detail["argsSummary"]
    assert summary["title"] == "测试标题"
    for key in ("api_key", "token", "password", "Authorization", "cookie"):
        assert summary[key] == "***"
    assert summary["nested"]["access_secret"] == "***"
    assert summary["nested"]["keep"] == "ok"
    assert summary["body"].endswith("…") and len(summary["body"]) == 201
    dumped = json.dumps(detail, ensure_ascii=False)
    for secret in ("sk-secret-123", "tok-secret", "p@ss", "Bearer abc", "sid=1", "nested-secret"):
        assert secret not in dumped


def test_confirmation_required_and_approval_required_are_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CAMPUS_MCP_API_KEYS", "writer:key-w")
    monkeypatch.setenv("CAMPUS_MCP_KEY_ROLES", "writer:editor")

    # editor 调 write 工具未带 confirm
    result, calls = _run_middleware(
        _http_ctx("draft_article", {"topic": "迎新"}, headers={"X-API-Key": "key-w"})
    )
    assert calls == [] and _payload(result)["error"]["code"] == "confirmation_required"

    # 带 confirm=true 放行到下游
    result2, calls2 = _run_middleware(
        _http_ctx(
            "draft_article",
            {"topic": "迎新", "confirm": True},
            headers={"X-API-Key": "key-w"},
        )
    )
    assert calls2 and result2 == "executed"

    # stdio admin 调 destructive 工具（未登记 → 兜底 destructive）：带 confirm 也要审批
    result3, calls3 = _run_middleware(
        _stdio_ctx("wipe_drafts", {"scope": "all", "confirm": True})
    )
    assert calls3 == []
    body3 = _payload(result3)
    assert body3["error"]["code"] == "approval_required"
    approval_id = body3["error"]["approval_id"]
    assert approval_id.startswith("ap-")

    rows = _rows()
    assert len(rows) == 3
    first, second, third = rows
    assert (first.status, first.detail["code"], first.risk) == ("denied", "confirmation_required", "write")
    assert (second.status, second.risk) == ("ok", "write")
    assert "confirm" not in second.detail["argsSummary"]  # 确认标记不进参数摘要
    assert (third.status, third.detail["code"], third.risk) == (
        "denied",
        "approval_required",
        "destructive",
    )
    assert third.actor == "stdio" and third.detail["role"] == "admin"
    assert third.detail["transport"] == "stdio"
    assert third.detail["approvalId"] == approval_id
    # 审批单本身也写进 audit 表（tool.approval），与调用审计按 action 区分
    assert len(_rows("tool.approval")) == 1


def test_tool_error_result_and_exception_are_audited_as_error() -> None:
    error_result = {
        "content": [
            {"type": "text", "text": json.dumps({"ok": False, "error": {"code": "boom", "message": "生成失败"}})}
        ],
        "isError": True,
    }
    result, _ = _run_middleware(_stdio_ctx("search_rules", {"keyword": "x"}), lambda c: _async(error_result))
    assert result is error_result

    def _raise(c):  # noqa: ANN001
        raise RuntimeError("下游炸了")

    with pytest.raises(RuntimeError):
        _run_middleware(_stdio_ctx("search_rules", {"keyword": "y"}), _raise)

    rows = _rows()
    assert len(rows) == 2
    assert rows[0].status == "error" and rows[0].risk == "read"
    assert rows[0].detail["code"] == "boom" and rows[0].detail["message"] == "生成失败"
    assert rows[1].status == "error"
    assert rows[1].detail["code"] == "exception"
    assert "下游炸了" in rows[1].detail["message"]


async def _async(value: Any) -> Any:
    return value


def test_rate_limited_call_is_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_MCP_API_KEY", "secret-1")
    monkeypatch.setenv("CAMPUS_MCP_RATE_LIMIT", "1")
    monkeypatch.setenv("CAMPUS_MCP_RATE_WINDOW", "60")
    ctx = _http_ctx("search_rules", {"keyword": "a"}, headers={"X-API-Key": "secret-1"})
    _run_middleware(ctx)
    with pytest.raises(Exception) as exc:
        _run_middleware(ctx)
    assert getattr(exc.value, "code", None) == mcp_guard.RATE_LIMITED

    rows = _rows()
    assert [r.status for r in rows] == ["ok", "denied"]
    assert rows[1].detail["code"] == "rate_limited"
    assert "触发限流" in rows[1].detail["message"]


def test_audit_failure_does_not_block_tool_call(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: Any, **_kwargs: Any):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "session_scope", _boom)
    result, calls = _run_middleware(_stdio_ctx("search_rules", {"keyword": "a"}))
    assert result == "executed" and len(calls) == 1

    # record_call 自身也必须吞掉异常
    audit.record_call(
        principal="stdio",
        role="admin",
        tool="search_rules",
        risk="read",
        status="ok",
    )


def test_args_summary_unit_rules() -> None:
    summary = audit.args_summary(
        {
            "confirm": True,
            "approval_id": "ap-1",
            "secret_key": "s",
            "items": [{"passwd": "p", "n": 1}, "y" * 250],
        }
    )
    assert "confirm" not in summary and "approval_id" not in summary
    assert summary["secret_key"] == "***"
    assert summary["items"][0] == {"passwd": "***", "n": 1}
    assert summary["items"][1].endswith("…")
    # 参数摘要不依赖 confirm，同一调用确认前后 digest 一致
    assert audit.args_digest({"a": 1, "confirm": True}) == audit.args_digest({"a": 1})


# ---------------------------------------------------------------- 管理查询接口


def test_admin_audit_api_permissions_filters_and_paging(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAMPUS_MCP_API_KEYS", "boss:key-a,writer:key-w,viewer:key-v")
    monkeypatch.setenv("CAMPUS_MCP_KEY_ROLES", "boss:admin,writer:editor,viewer:viewer")
    # 造数据：一条 ok、一条 denied(forbidden)、一条 destructive 审批待审
    _run_middleware(_http_ctx("draft_article", {"topic": "a", "confirm": True}, headers={"X-API-Key": "key-w"}))
    _run_middleware(_http_ctx("draft_article", {"topic": "b"}, headers={"X-API-Key": "key-v"}))
    _run_middleware(_stdio_ctx("wipe_drafts", {"scope": "all", "confirm": True}))

    # 未登录 401
    assert client.get("/api/admin/audit").status_code == 401

    # 普通登录用户 403
    user_token = _login(client, "user@campus.local")
    assert client.get("/api/admin/audit", headers=_auth(user_token)).status_code == 403

    # admin 查询
    monkeypatch.setenv("CAMPUS_ADMIN_EMAILS", "admin@campus.local")
    admin_token = _login(client, "admin@campus.local")
    monkeypatch.delenv("CAMPUS_ADMIN_EMAILS", raising=False)
    headers = _auth(admin_token)

    all_resp = client.get("/api/admin/audit", params={"action": "tool.call"}, headers=headers)
    assert all_resp.status_code == 200
    data = all_resp.json()
    assert data["total"] == 3 and len(data["items"]) == 3
    assert data["items"][0]["action"] == "tool.call"
    assert data["items"][0]["at"] and data["items"][0]["id"].startswith("ev-")

    denied = client.get("/api/admin/audit", params={"status": "denied"}, headers=headers).json()
    assert denied["total"] == 2
    assert {item["status"] for item in denied["items"]} == {"denied"}

    by_actor = client.get("/api/admin/audit", params={"actor": "writer"}, headers=headers).json()
    assert by_actor["total"] == 1 and by_actor["items"][0]["actor"] == "writer"
    assert by_actor["items"][0]["status"] == "ok"
    assert "code" not in by_actor["items"][0]["detail"]

    # 不传 action 时也会看到审批请求行（同一 target_id 为工具名）；限定 action=tool.call 后只剩调用
    assert client.get("/api/admin/audit", params={"tool": "wipe"}, headers=headers).json()["total"] == 2
    by_tool = client.get(
        "/api/admin/audit", params={"action": "tool.call", "tool": "wipe"}, headers=headers
    ).json()
    assert by_tool["total"] == 1 and by_tool["items"][0]["risk"] == "destructive"

    by_risk = client.get("/api/admin/audit", params={"risk": "write"}, headers=headers).json()
    assert by_risk["total"] == 2

    # 分页
    page = client.get(
        "/api/admin/audit",
        params={"action": "tool.call", "limit": 1, "offset": 1},
        headers=headers,
    ).json()
    assert page["total"] == 3 and len(page["items"]) == 1

    # 非法枚举 422
    assert client.get("/api/admin/audit", params={"status": "bogus"}, headers=headers).status_code == 422
    assert client.get("/api/admin/audit", params={"risk": "bogus"}, headers=headers).status_code == 422
