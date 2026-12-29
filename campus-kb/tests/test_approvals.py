"""destructive 级 MCP 工具人工审批测试（T1.3）。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from api import approvals, auth, db, mcp_guard, models, skill_registry, users
from api.main import app

KB_ROOT = Path(__file__).resolve().parent.parent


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
    monkeypatch.setenv("CAMPUS_AUTH_SECRET", "test-secret-approvals")
    monkeypatch.delenv("CAMPUS_ADMIN_EMAILS", raising=False)
    url = f"sqlite:///{(tmp_path / 'approvals.db').resolve().as_posix()}"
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


@pytest.fixture
def admin_token(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("CAMPUS_ADMIN_EMAILS", "admin@campus.local")
    token = _login(client, "admin@campus.local")
    monkeypatch.delenv("CAMPUS_ADMIN_EMAILS", raising=False)
    return token


@pytest.fixture
def admin_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_MCP_API_KEYS", "boss:key-a,writer:key-w,ops:key-o")
    monkeypatch.setenv("CAMPUS_MCP_KEY_ROLES", "boss:admin,writer:editor,ops:admin")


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


def _audit_rows(action: str | None = None) -> list[models.AuditRecord]:
    with db.session_scope() as session:
        stmt = select(models.AuditRecord).order_by(models.AuditRecord.at)
        if action is not None:
            stmt = stmt.where(models.AuditRecord.action == action)
        return list(session.scalars(stmt).all())


# ---------------------------------------------------------------- 状态机


def test_approval_state_machine_pending_approved_consumed() -> None:
    rec = approvals.request_approval("wipe_drafts", "stdio", "admin", {"target": "x"})
    assert rec["id"].startswith("ap-") and rec["status"] == "pending"

    rows = _audit_rows(approvals.ACTION_REQUEST)
    assert len(rows) == 1
    assert rows[0].id == rec["id"] and rows[0].actor == "stdio"
    assert rows[0].target_type == "tool" and rows[0].target_id == "wipe_drafts"
    assert rows[0].risk == "destructive" and rows[0].status == "pending"

    with pytest.raises(approvals.ApprovalNotFound):
        approvals.approve("ap-missing", "admin@campus.local")

    approved = approvals.approve(rec["id"], "Admin@Campus.local", reason="确认清理")
    assert approved["status"] == "approved"
    assert approved["decidedBy"] == "admin@campus.local"
    assert approved["decidedAt"]
    assert approved["reason"] == "确认清理"

    decisions = _audit_rows(approvals.ACTION_DECISION)
    assert len(decisions) == 1
    assert decisions[0].actor == "admin@campus.local"
    assert decisions[0].target_id == rec["id"] and decisions[0].status == "approved"
    assert decisions[0].detail["decision"] == "approved"

    ok = approvals.consume_approval(
        "wipe_drafts", "stdio", "admin", {"target": "x"}, approval_id=rec["id"]
    )
    assert ok is None
    done = approvals.get_approval(rec["id"])
    assert done is not None and done["status"] == "consumed" and done["consumedAt"]
    consumed = _audit_rows(approvals.ACTION_CONSUMED)
    assert len(consumed) == 1
    assert consumed[0].actor == "stdio" and consumed[0].target_id == rec["id"]

    replay = approvals.consume_approval(
        "wipe_drafts", "stdio", "admin", {"target": "x"}, approval_id=rec["id"]
    )
    assert replay is not None and replay["error"]["code"] == "approval_used"
    with pytest.raises(approvals.ApprovalConflict):
        approvals.approve(rec["id"], "admin@campus.local")


def test_reject_state_machine_and_transition_guards() -> None:
    rec = approvals.request_approval("wipe_drafts", "stdio", "admin", {"target": "y"})
    rejected = approvals.reject(rec["id"], "admin@campus.local", reason="参数不明确")
    assert rejected["status"] == "rejected" and rejected["reason"] == "参数不明确"
    assert rejected["decidedBy"] == "admin@campus.local"

    err = approvals.consume_approval(
        "wipe_drafts", "stdio", "admin", {"target": "y"}, approval_id=rec["id"]
    )
    assert err is not None and err["error"]["code"] == "approval_rejected"
    assert "参数不明确" in err["error"]["message"]

    with pytest.raises(approvals.ApprovalConflict):
        approvals.approve(rec["id"], "admin@campus.local")
    with pytest.raises(approvals.ApprovalConflict):
        approvals.reject(rec["id"], "admin@campus.local")

    assert approvals.list_approvals(status="pending") == []
    listed = approvals.list_approvals(status="rejected")
    assert [item["id"] for item in listed] == [rec["id"]]
    decisions = _audit_rows(approvals.ACTION_DECISION)
    assert decisions[0].status == "rejected" and decisions[0].detail["reason"] == "参数不明确"


def test_expired_approval_cannot_be_approved_or_consumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": datetime.now(timezone.utc)}
    monkeypatch.setattr(approvals, "_now", lambda: clock["now"])

    rec = approvals.request_approval("wipe", "stdio", "admin", {"target": "a"})
    clock["now"] += timedelta(hours=2)
    err = approvals.consume_approval("wipe", "stdio", "admin", {"target": "a"}, approval_id=rec["id"])
    assert err is not None and err["error"]["code"] == "approval_expired"
    assert approvals.get_approval(rec["id"])["status"] == "expired"

    rec2 = approvals.request_approval("wipe", "stdio", "admin", {"target": "b"})
    clock["now"] += timedelta(hours=2)
    with pytest.raises(approvals.ApprovalConflict):
        approvals.approve(rec2["id"], "admin@campus.local")
    assert approvals.get_approval(rec2["id"])["status"] == "expired"


# ---------------------------------------------------------------- 中间件接入


def test_middleware_destructive_requires_approval_without_side_effect(
    admin_key: None,
) -> None:
    args = {"target": "draft-1", "confirm": True}
    ctx = _http_ctx("delete_everything", args, {"X-API-Key": "key-a"})
    result, calls = _run_middleware(ctx)
    assert calls == []
    payload = _payload(result)
    assert payload["ok"] is False
    error = payload["error"]
    assert error["code"] == "approval_required"
    assert error["tool"] == "delete_everything" and error["risk"] == "destructive"
    assert error["status"] == "pending" and error["approval_id"].startswith("ap-")
    assert error["expires_at"]

    rows = _audit_rows(approvals.ACTION_REQUEST)
    assert len(rows) == 1
    assert rows[0].actor == "boss" and rows[0].status == "pending"
    assert rows[0].target_id == "delete_everything"

    # 未审批时重复调用复用同一张 pending 审批单，不会刷出一堆审批
    result2, calls2 = _run_middleware(ctx)
    assert calls2 == []
    assert _payload(result2)["error"]["approval_id"] == error["approval_id"]
    assert len(_audit_rows(approvals.ACTION_REQUEST)) == 1

    # 缺少 confirm=true：先被 T1.1 拒绝，不创建审批单
    result3, calls3 = _run_middleware(
        _http_ctx("delete_everything", {"target": "draft-1"}, {"X-API-Key": "key-a"})
    )
    assert calls3 == []
    assert _payload(result3)["error"]["code"] == "confirmation_required"
    assert len(_audit_rows(approvals.ACTION_REQUEST)) == 1

    # editor 无权调用 destructive，不创建审批单
    result4, calls4 = _run_middleware(
        _http_ctx("delete_everything", {"target": "z", "confirm": True}, {"X-API-Key": "key-w"})
    )
    assert calls4 == []
    assert _payload(result4)["error"]["code"] == "forbidden"
    assert len(_audit_rows(approvals.ACTION_REQUEST)) == 1


def test_middleware_approved_call_executes_once_and_is_bound(admin_key: None) -> None:
    args = {"target": "draft-2", "confirm": True}
    ctx = _http_ctx("delete_everything", args, {"X-API-Key": "key-a"})

    first = _payload(_run_middleware(ctx)[0])
    aid = first["error"]["approval_id"]

    # 未审批带 approval_id 重调：仍然 pending，不执行
    res_pending, calls_pending = _run_middleware(
        _http_ctx(
            "delete_everything", {**args, "approval_id": aid}, {"X-API-Key": "key-a"}
        )
    )
    assert calls_pending == []
    assert _payload(res_pending)["error"]["code"] == "approval_pending"

    approvals.approve(aid, "admin@campus.local")

    # 不同调用主体不能复用同一张审批单
    res_ops, calls_ops = _run_middleware(
        _http_ctx(
            "delete_everything", {**args, "approval_id": aid}, {"X-API-Key": "key-o"}
        )
    )
    assert calls_ops == []
    assert _payload(res_ops)["error"]["code"] == "approval_mismatch"

    # 不同参数 / 不同工具不能复用
    res_bad_args, calls_bad_args = _run_middleware(
        _http_ctx(
            "delete_everything",
            {"target": "other", "confirm": True, "approval_id": aid},
            {"X-API-Key": "key-a"},
        )
    )
    assert calls_bad_args == []
    assert _payload(res_bad_args)["error"]["code"] == "approval_mismatch"
    res_bad_tool, calls_bad_tool = _run_middleware(
        _http_ctx("other_destructive", {**args, "approval_id": aid}, {"X-API-Key": "key-a"})
    )
    assert calls_bad_tool == []
    assert _payload(res_bad_tool)["error"]["code"] == "approval_mismatch"

    # 审批通过后，原主体同参数重调（不带 approval_id）自动消费并执行一次
    res_ok, calls_ok = _run_middleware(ctx)
    assert res_ok == "executed" and len(calls_ok) == 1
    assert approvals.get_approval(aid)["status"] == "consumed"

    # 再次调用：审批单已用掉，创建新 pending，不执行
    res_again, calls_again = _run_middleware(ctx)
    assert calls_again == []
    aid2 = _payload(res_again)["error"]["approval_id"]
    assert aid2 != aid

    # 显式带 approval_id 路径
    approvals.approve(aid2, "admin@campus.local")
    res_explicit, calls_explicit = _run_middleware(
        _http_ctx(
            "delete_everything", {**args, "approval_id": aid2}, {"X-API-Key": "key-a"}
        )
    )
    assert res_explicit == "executed" and len(calls_explicit) == 1
    assert approvals.get_approval(aid2)["status"] == "consumed"

    res_reused, calls_reused = _run_middleware(
        _http_ctx(
            "delete_everything", {**args, "approval_id": aid2}, {"X-API-Key": "key-a"}
        )
    )
    assert calls_reused == []
    assert _payload(res_reused)["error"]["code"] == "approval_used"


def test_rejected_approval_blocks_execution(admin_key: None) -> None:
    args = {"target": "draft-3", "confirm": True}
    ctx = _http_ctx("delete_everything", args, {"X-API-Key": "key-a"})
    aid = _payload(_run_middleware(ctx)[0])["error"]["approval_id"]
    approvals.reject(aid, "admin@campus.local", reason="不允许删除")

    res, calls = _run_middleware(
        _http_ctx(
            "delete_everything", {**args, "approval_id": aid}, {"X-API-Key": "key-a"}
        )
    )
    assert calls == []
    error = _payload(res)["error"]
    assert error["code"] == "approval_rejected" and "不允许删除" in error["message"]

    # 被驳回的审批单不会再被复用：同参数重新调用生成新的 pending
    res2, calls2 = _run_middleware(ctx)
    assert calls2 == []
    new_aid = _payload(res2)["error"]["approval_id"]
    assert new_aid != aid


# ---------------------------------------------------------------- 管理接口


def test_admin_approval_http_endpoints(
    client: TestClient, admin_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = _auth(admin_token)
    monkeypatch.setenv("CAMPUS_MCP_APPROVAL_TTL", "600")
    rec = approvals.request_approval("wipe", "stdio", "admin", {"target": "d1"})

    listing = client.get("/api/admin/approvals?status=pending", headers=headers)
    assert listing.status_code == 200
    data = listing.json()
    assert data["total"] == 1
    item = data["items"][0]
    assert item["id"] == rec["id"] and item["status"] == "pending"
    assert item["principal"] == "stdio" and item["tool"] == "wipe"
    assert item["argsSummary"] == {"target": "d1"}
    assert item["expiresAt"]

    approved = client.post(
        f"/api/admin/approvals/{rec['id']}/approve", json={"reason": "可以"}, headers=headers
    )
    assert approved.status_code == 200
    body = approved.json()
    assert body["status"] == "approved"
    assert body["decidedBy"] == "admin@campus.local" and body["reason"] == "可以"

    # 重复审批 409；未知审批单 404
    again = client.post(f"/api/admin/approvals/{rec['id']}/approve", json={}, headers=headers)
    assert again.status_code == 409
    assert (
        client.post("/api/admin/approvals/ap-nope/reject", json={}, headers=headers).status_code
        == 404
    )

    rec2 = approvals.request_approval("wipe", "stdio", "admin", {"target": "d2"})
    rejected = client.post(
        f"/api/admin/approvals/{rec2['id']}/reject", json={"reason": "不行"}, headers=headers
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"

    all_list = client.get("/api/admin/approvals?limit=10", headers=headers).json()
    assert {item["id"]: item["status"] for item in all_list["items"]} == {
        rec["id"]: "approved",
        rec2["id"]: "rejected",
    }
    rejected_only = client.get("/api/admin/approvals?status=rejected", headers=headers).json()
    assert [item["id"] for item in rejected_only["items"]] == [rec2["id"]]
    assert client.get("/api/admin/approvals?status=bad", headers=headers).status_code == 422


def test_admin_approval_http_requires_admin(client: TestClient) -> None:
    rec = approvals.request_approval("wipe", "stdio", "admin", {"target": "d1"})

    anon = TestClient(app)
    assert anon.get("/api/admin/approvals").status_code == 401
    assert anon.post(f"/api/admin/approvals/{rec['id']}/approve", json={}).status_code == 401

    editor_token = _login(client, "editor@campus.local")
    assert client.get("/api/admin/approvals", headers=_auth(editor_token)).status_code == 403
    assert (
        client.post(
            f"/api/admin/approvals/{rec['id']}/approve", json={}, headers=_auth(editor_token)
        ).status_code
        == 403
    )

    users.set_role("viewer@campus.local", "viewer", create=True)
    viewer_token = _login(client, "viewer@campus.local")
    assert client.get("/api/admin/approvals", headers=_auth(viewer_token)).status_code == 403
    assert (
        client.post(
            f"/api/admin/approvals/{rec['id']}/reject", json={}, headers=_auth(viewer_token)
        ).status_code
        == 403
    )
    # 未授权请求不改动审批单状态
    assert approvals.get_approval(rec["id"])["status"] == "pending"


def test_audit_args_summary_redacts_secrets_and_truncates() -> None:
    secret = "sk-super-secret-123"
    rec = approvals.request_approval(
        "wipe",
        "stdio",
        "admin",
        {
            "api_key": secret,
            "password": "pw-secret",
            "note": "x" * 500,
            "nested": {"token": secret},
            "confirm": True,
            "approval_id": "ignored",
        },
    )
    rows = _audit_rows(approvals.ACTION_REQUEST)
    assert len(rows) == 1
    raw = json.dumps({"detail": rows[0].detail}, ensure_ascii=False)
    assert secret not in raw and "pw-secret" not in raw

    summary = rec["argsSummary"]
    assert summary["api_key"] == "***" and summary["password"] == "***"
    assert summary["nested"]["token"] == "***"
    assert "confirm" not in summary and "approval_id" not in summary
    assert len(summary["note"]) <= 201 and summary["note"].endswith("…")


# ---------------------------------------------------------------- stdio 端到端


def test_stdio_destructive_skill_requires_approval_end_to_end(
    tmp_path: Path, _db: str
) -> None:
    """真实子进程走 stdio：破坏级 skill 需 confirm + 管理员审批，审批前不执行。"""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    skills_root = tmp_path / "skills"
    skill_dir = skills_root / "demo-destructive"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: demo-destructive\n"
        "description: 破坏级演示技能（测试用）\n"
        "handler: plan_content\n"
        "risk: destructive\n"
        "mcp_tool: wipe_demo\n"
        "---\n"
        "## 执行指令\n\n"
        "按节点输出选题演示。\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["CAMPUS_AI_PROVIDER"] = "mock"
    env["CAMPUS_EMBEDDING"] = "off"
    env["CAMPUS_DATA_DIR"] = str(tmp_path / "data")
    env["CAMPUS_SKILLS_DIR"] = str(skills_root)
    env["CAMPUS_DATABASE_URL"] = _db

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
                tool = by_name["wipe_demo"]
                assert tool.meta["risk"] == "destructive"
                props = tool.input_schema["properties"]
                assert "confirm" in props and "approval_id" in props

                # 1) 未确认：T1.1 直接拒绝
                r = await session.call_tool("wipe_demo", {"node": "开学", "count": 1})
                assert r.is_error is True
                payload = json.loads(r.content[0].text)
                assert payload["error"]["code"] == "confirmation_required"

                # 2) confirm=true：进入 pending，不执行工具（不产生草稿文件）
                r = await session.call_tool(
                    "wipe_demo", {"node": "开学", "count": 1, "confirm": True}
                )
                assert r.is_error is True
                payload = json.loads(r.content[0].text)
                assert payload["error"]["code"] == "approval_required"
                aid = payload["error"]["approval_id"]
                assert approvals.get_approval(aid)["status"] == "pending"
                drafts_dir = tmp_path / "data" / "skill-drafts"
                assert not drafts_dir.exists() or not list(drafts_dir.glob("*"))

                # 3) 管理员审批通过后，相同参数重调才执行一次
                approvals.approve(aid, "admin@campus.local", reason="e2e")
                r = await session.call_tool(
                    "wipe_demo", {"node": "开学", "count": 1, "confirm": True}
                )
                assert not r.is_error, r.content[0].text
                assert "草稿文件：" in r.content[0].text
                assert approvals.get_approval(aid)["status"] == "consumed"

                # 4) 再次调用：审批单已消费，需重新审批
                r = await session.call_tool(
                    "wipe_demo", {"node": "开学", "count": 1, "confirm": True}
                )
                assert r.is_error is True
                payload = json.loads(r.content[0].text)
                assert payload["error"]["code"] == "approval_required"
                aid2 = payload["error"]["approval_id"]
                assert aid2 != aid

                # 5) 显式带 approval_id 也能被 schema 接受并在消费后执行
                approvals.approve(aid2, "admin@campus.local")
                r = await session.call_tool(
                    "wipe_demo",
                    {"node": "开学", "count": 1, "confirm": True, "approval_id": aid2},
                )
                assert not r.is_error, r.content[0].text
                assert approvals.get_approval(aid2)["status"] == "consumed"

    asyncio.run(scenario())
