"""邮箱验证码登录：验证码、token、受保护接口。"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from api import auth, db
from api.main import app


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch, tmp_path):
    auth.clear_codes()
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "1")
    monkeypatch.setenv("CAMPUS_AUTH_SECRET", "test-secret")
    monkeypatch.delenv("CAMPUS_ADMIN_EMAILS", raising=False)
    # 登录会写 users 表：每个用例用独立临时库，避免碰真实 data/campus.db
    monkeypatch.setenv("CAMPUS_DATABASE_URL", f"sqlite:///{(tmp_path / 'auth.db').resolve().as_posix()}")
    db.init_db()
    yield
    auth.clear_codes()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _login(client: TestClient, email: str = "editor@example.com") -> str:
    code = client.post("/api/auth/code", json={"email": email}).json()["dev_code"]
    r = client.post("/api/auth/verify", json={"email": email, "code": code})
    assert r.status_code == 200
    return r.json()["token"]


def test_request_code_normalizes_email_and_returns_dev_code(client: TestClient) -> None:
    r = client.post("/api/auth/code", json={"email": "  Editor@Example.COM "})
    assert r.status_code == 200
    body = r.json()
    assert body["sent"] is True
    assert body["cooldown"] == 60
    assert body["dev_code"].isdigit() and len(body["dev_code"]) == 6


def test_invalid_email_rejected(client: TestClient) -> None:
    r = client.post("/api/auth/code", json={"email": "not-an-email"})
    assert r.status_code == 400
    assert "邮箱" in r.json()["detail"]


def test_resend_cooldown(client: TestClient) -> None:
    client.post("/api/auth/code", json={"email": "a@b.com"})
    r = client.post("/api/auth/code", json={"email": "a@b.com"})
    assert r.status_code == 429


def test_verify_issues_token_and_me(client: TestClient) -> None:
    code = client.post("/api/auth/code", json={"email": "a@b.com"}).json()["dev_code"]
    r = client.post("/api/auth/verify", json={"email": "A@B.com", "code": code})
    assert r.status_code == 200
    body = r.json()
    assert body["email"] == "a@b.com"
    assert body["role"] == "editor"
    assert body["expiresAt"] > time.time()
    assert auth.token_claims(body["token"])["role"] == "editor"
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {body['token']}"})
    assert me.status_code == 200 and me.json() == {"email": "a@b.com", "role": "editor"}


def test_wrong_code_and_attempt_limit(client: TestClient) -> None:
    code = client.post("/api/auth/code", json={"email": "a@b.com"}).json()["dev_code"]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(auth.MAX_ATTEMPTS):
        r = client.post("/api/auth/verify", json={"email": "a@b.com", "code": wrong})
        assert r.status_code == 400
    r = client.post("/api/auth/verify", json={"email": "a@b.com", "code": code})
    assert r.status_code == 400
    assert "次数过多" in r.json()["detail"]


def test_expired_code_rejected(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    code = client.post("/api/auth/code", json={"email": "a@b.com"}).json()["dev_code"]
    entry = auth._codes["a@b.com"]
    entry["exp"] = time.time() - 1
    r = client.post("/api/auth/verify", json={"email": "a@b.com", "code": code})
    assert r.status_code == 400 and "过期" in r.json()["detail"]


def test_token_tampering_rejected(client: TestClient) -> None:
    token = _login(client)
    bad = token[:-2] + ("aa" if not token.endswith("aa") else "bb")
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {bad}"}).status_code == 401
    assert client.get("/api/auth/me").status_code == 401
    assert auth.token_email("garbage") is None


def test_dev_code_hidden_in_prod(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "0")
    r = client.post("/api/auth/code", json={"email": "a@b.com"})
    assert r.status_code == 200
    assert r.json().get("dev_code") is None


@pytest.mark.parametrize(
    "path",
    [
        "/api/chat",
        "/api/agent",
        "/api/agent/stream",
        "/api/compose",
        "/api/compose/stream",
        "/api/pipeline/stream",
        "/api/compose/revise",
    ],
)
def test_authoring_endpoints_require_login(client: TestClient, path: str) -> None:
    r = client.post(path, json={"message": "hi", "topic": "测试选题", "article": {}, "sources": []})
    assert r.status_code == 401


def test_memory_delete_requires_login(client: TestClient) -> None:
    assert client.delete("/api/agent/memory/s-1").status_code == 401


def test_public_endpoints_stay_open(client: TestClient) -> None:
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/rules").status_code == 200

def test_ensure_secret_persisted_writes_once(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """本地未配密钥时生成长密钥写进 .env；已配置则不再重复写。"""
    env = tmp_path / ".env"
    env.write_text("DEEPSEEK_API_KEY=sk-x\n", encoding="utf-8")
    monkeypatch.delenv("CAMPUS_AUTH_SECRET", raising=False)
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "1")
    monkeypatch.setattr(auth, "_fallback_secret", auth.secrets.token_bytes(32))

    first = auth.ensure_secret_persisted(env)
    assert first is True
    text = env.read_text(encoding="utf-8")
    assert "CAMPUS_AUTH_SECRET=" in text
    assert "DEEPSEEK_API_KEY=sk-x" in text  # 原内容保留

    # 已经在 env 变量里了：不再写第二份
    second = auth.ensure_secret_persisted(env)
    assert second is False
    assert text.count("CAMPUS_AUTH_SECRET=") == 1


def test_ensure_secret_skipped_in_prod(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / ".env"
    env.write_text("", encoding="utf-8")
    monkeypatch.delenv("CAMPUS_AUTH_SECRET", raising=False)
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "0")
    assert auth.ensure_secret_persisted(env) is False
    assert env.read_text(encoding="utf-8") == ""

def test_ensure_secret_persisted_writes_once(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """本地未配密钥时生成长密钥写进 .env；已配置则不再重复写。"""
    env = tmp_path / ".env"
    env.write_text("DEEPSEEK_API_KEY=sk-x\n", encoding="utf-8")
    monkeypatch.delenv("CAMPUS_AUTH_SECRET", raising=False)
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "1")
    monkeypatch.setattr(auth, "_fallback_secret", auth.secrets.token_bytes(32))

    first = auth.ensure_secret_persisted(env)
    assert first is True
    text = env.read_text(encoding="utf-8")
    assert "CAMPUS_AUTH_SECRET=" in text
    assert "DEEPSEEK_API_KEY=sk-x" in text  # 原内容保留

    # 已经在 env 变量里了：不再写第二份
    second = auth.ensure_secret_persisted(env)
    assert second is False
    assert text.count("CAMPUS_AUTH_SECRET=") == 1


def test_ensure_secret_skipped_in_prod(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / ".env"
    env.write_text("", encoding="utf-8")
    monkeypatch.delenv("CAMPUS_AUTH_SECRET", raising=False)
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "0")
    assert auth.ensure_secret_persisted(env) is False
    assert env.read_text(encoding="utf-8") == ""
