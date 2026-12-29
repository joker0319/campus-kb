"""用户与角色鉴权：token 带 role、users 表、admin 接口 403/200、角色即时生效。"""

from __future__ import annotations

import base64
import json
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from api import auth, db, models, users
from api.main import app
from tools import set_role as set_role_cli


@pytest.fixture(autouse=True)
def db_url(monkeypatch: pytest.MonkeyPatch, tmp_path) -> str:
    auth.clear_codes()
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "1")
    monkeypatch.setenv("CAMPUS_AUTH_SECRET", "test-secret-roles")
    monkeypatch.delenv("CAMPUS_ADMIN_EMAILS", raising=False)
    url = f"sqlite:///{(tmp_path / 'roles.db').resolve().as_posix()}"
    monkeypatch.setenv("CAMPUS_DATABASE_URL", url)
    db.init_db()
    yield url
    auth.clear_codes()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _login(client: TestClient, email: str) -> dict:
    auth.clear_codes()  # 绕开 60 秒重发冷却
    code = client.post("/api/auth/code", json={"email": email}).json()["dev_code"]
    r = client.post("/api/auth/verify", json={"email": email, "code": code})
    assert r.status_code == 200
    return r.json()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_login_issues_role_claim_and_me_returns_role(client: TestClient) -> None:
    body = _login(client, "Alice@Example.com")
    assert body["email"] == "alice@example.com"
    assert body["role"] == "editor"

    claims = auth.token_claims(body["token"])
    assert claims is not None
    assert claims["sub"] == "alice@example.com"
    assert claims["role"] == "editor"

    me = client.get("/api/auth/me", headers=_auth(body["token"]))
    assert me.status_code == 200
    assert me.json() == {"email": "alice@example.com", "role": "editor"}

    with db.session_scope() as session:
        row = session.get(models.User, "alice@example.com")
        assert row is not None and row.role == "editor" and row.last_login_at is not None


def test_bootstrap_admin_emails_grant_admin_on_login(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAMPUS_ADMIN_EMAILS", " Boss@Campus.edu , ops@campus.edu ")
    boss = _login(client, "boss@campus.edu")
    assert boss["role"] == "admin"

    other = _login(client, "someone@campus.edu")
    assert other["role"] == "editor"

    # 环境变量后加上的邮箱，下次登录会被提升为 admin
    monkeypatch.setenv("CAMPUS_ADMIN_EMAILS", "someone@campus.edu")
    again = _login(client, "someone@campus.edu")
    assert again["role"] == "admin"


def test_admin_endpoints_forbid_non_admin_and_anonymous(client: TestClient) -> None:
    editor = _login(client, "editor@example.com")["token"]
    assert client.get("/api/admin/users", headers=_auth(editor)).status_code == 403
    assert (
        client.post(
            "/api/admin/users/editor@example.com/role",
            json={"role": "admin"},
            headers=_auth(editor),
        ).status_code
        == 403
    )

    users.set_role("viewer@example.com", "viewer", create=True)
    viewer = _login(client, "viewer@example.com")["token"]
    assert client.get("/api/admin/users", headers=_auth(viewer)).status_code == 403

    assert client.get("/api/admin/users").status_code == 401
    assert (
        client.post("/api/admin/users/editor@example.com/role", json={"role": "viewer"}).status_code
        == 401
    )


def test_admin_lists_users_and_role_change_takes_effect_immediately(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAMPUS_ADMIN_EMAILS", "admin@example.com")
    admin = _login(client, "admin@example.com")["token"]
    bob = _login(client, "bob@example.com")["token"]  # 签发时 claim 是 editor

    listing = client.get("/api/admin/users", headers=_auth(admin))
    assert listing.status_code == 200
    data = listing.json()
    assert data["total"] == 2
    assert {u["email"]: u["role"] for u in data["users"]} == {
        "admin@example.com": "admin",
        "bob@example.com": "editor",
    }

    # 升级：bob 手里还是旧 token（claim=editor），但鉴权按 users 表当前角色，立即通过
    promoted = client.post(
        "/api/admin/users/bob@example.com/role", json={"role": "admin"}, headers=_auth(admin)
    )
    assert promoted.status_code == 200 and promoted.json()["role"] == "admin"
    assert client.get("/api/admin/users", headers=_auth(bob)).status_code == 200

    # 降级：立即 403，/api/auth/me 也反映数据库里的最新角色
    demoted = client.post(
        "/api/admin/users/bob@example.com/role", json={"role": "viewer"}, headers=_auth(admin)
    )
    assert demoted.status_code == 200 and demoted.json()["role"] == "viewer"
    assert client.get("/api/admin/users", headers=_auth(bob)).status_code == 403
    me = client.get("/api/auth/me", headers=_auth(bob))
    assert me.json() == {"email": "bob@example.com", "role": "viewer"}


def test_last_admin_cannot_be_demoted(client: TestClient) -> None:
    users.set_role("root@example.com", "admin", create=True)
    token = _login(client, "root@example.com")["token"]

    blocked = client.post(
        "/api/admin/users/root@example.com/role", json={"role": "editor"}, headers=_auth(token)
    )
    assert blocked.status_code == 400
    assert "最后一名管理员" in blocked.json()["detail"]
    assert users.get_role("root@example.com") == "admin"

    # 有第二名管理员后即可降级
    users.set_role("second@example.com", "admin", create=True)
    allowed = client.post(
        "/api/admin/users/root@example.com/role", json={"role": "editor"}, headers=_auth(token)
    )
    assert allowed.status_code == 200
    assert users.get_role("root@example.com") == "editor"


def test_invalid_role_and_unknown_user(client: TestClient) -> None:
    users.set_role("admin@example.com", "admin", create=True)
    token = _login(client, "admin@example.com")["token"]

    bad_role = client.post(
        "/api/admin/users/admin@example.com/role", json={"role": "owner"}, headers=_auth(token)
    )
    assert bad_role.status_code == 400
    assert "admin / editor / viewer" in bad_role.json()["detail"]

    missing = client.post(
        "/api/admin/users/nobody@example.com/role", json={"role": "editor"}, headers=_auth(token)
    )
    assert missing.status_code == 404


def test_legacy_token_without_role_claim_still_authenticates(client: TestClient) -> None:
    """T0.4 之前签发的 token 只有 sub/exp：仍可登录，角色按 users 表默认（editor）处理。"""
    payload = json.dumps(
        {"sub": "legacy@example.com", "exp": int(time.time()) + 3600}, separators=(",", ":")
    ).encode("utf-8")
    body = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    legacy = f"{body}.{auth._sign(payload)}"
    assert auth.token_role(legacy) is None

    me = client.get("/api/auth/me", headers=_auth(legacy))
    assert me.status_code == 200
    assert me.json() == {"email": "legacy@example.com", "role": "editor"}


def test_cli_set_role_creates_missing_user(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert set_role_cli.main(["First@Campus.edu", "admin", "--database-url", db_url]) == 0
    assert "first@campus.edu -> admin" in capsys.readouterr().out
    assert users.get_role("first@campus.edu") == "admin"

    # 已存在的普通用户可被升级，且库中只有一条记录
    users.set_role("second@campus.edu", "editor", create=True)
    assert set_role_cli.main(["second@campus.edu", "viewer", "--database-url", db_url]) == 0
    with db.session_scope() as session:
        rows = session.scalars(select(models.User).where(models.User.email == "second@campus.edu")).all()
        assert len(rows) == 1 and rows[0].role == "viewer"
