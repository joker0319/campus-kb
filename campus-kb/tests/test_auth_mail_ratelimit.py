"""登录邮件通道与接口限流（T0.6）：noop / smtp / sso、本地 SMTP 捕获、429 滑动窗口。"""

from __future__ import annotations

import email
import re
import socketserver
import threading
import time
from email import policy
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api import auth, db, mail, ratelimit
from api.main import app


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch, tmp_path):
    auth.clear_codes()
    ratelimit.reset()
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "1")
    monkeypatch.setenv("CAMPUS_AUTH_SECRET", "test-secret-mail")
    monkeypatch.delenv("CAMPUS_ADMIN_EMAILS", raising=False)
    monkeypatch.setenv("CAMPUS_MAIL_PROVIDER", "noop")
    monkeypatch.setenv("CAMPUS_DATABASE_URL", f"sqlite:///{(tmp_path / 'mail.db').as_posix()}")
    db.init_db()
    yield
    auth.clear_codes()
    ratelimit.reset()


class _SMTPHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.wfile.write(b"220 test-smtp ready\r\n")
        rcpt: list[str] = []
        sender = ""
        while True:
            line = self.rfile.readline()
            if not line:
                break
            cmd = line.decode("utf-8", "replace").strip()
            upper = cmd.upper()
            if upper.startswith("EHLO") or upper.startswith("HELO"):
                self.wfile.write(b"250-test-smtp\r\n250 OK\r\n")
            elif upper.startswith("MAIL FROM"):
                sender = cmd
                self.wfile.write(b"250 OK\r\n")
            elif upper.startswith("RCPT TO"):
                rcpt.append(cmd)
                self.wfile.write(b"250 OK\r\n")
            elif upper == "DATA":
                self.wfile.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                chunks: list[bytes] = []
                while True:
                    data_line = self.rfile.readline()
                    if not data_line or data_line == b".\r\n":
                        break
                    if data_line.startswith(b".."):
                        data_line = data_line[1:]
                    chunks.append(data_line)
                self.server.messages.append(
                    {"from": sender, "rcpt": list(rcpt), "data": b"".join(chunks).decode("utf-8", "replace")}
                )
                self.wfile.write(b"250 OK\r\n")
            elif upper == "QUIT":
                self.wfile.write(b"221 Bye\r\n")
                break
            elif upper == "RSET":
                sender = ""
                rcpt = []
                self.wfile.write(b"250 OK\r\n")
            else:
                self.wfile.write(b"250 OK\r\n")


class _SMTPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


@pytest.fixture
def smtp_server():
    server = _SMTPServer(("127.0.0.1", 0), _SMTPHandler)
    server.messages = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def test_noop_provider_is_default_and_keeps_dev_code() -> None:
    assert mail.provider_name() == "noop"
    assert isinstance(mail.get_provider(), mail.NoopProvider)
    client = TestClient(app)
    r = client.post("/api/auth/code", json={"email": "a@b.com"})
    assert r.status_code == 200
    assert r.json()["dev_code"].isdigit() and len(r.json()["dev_code"]) == 6


def test_smtp_provider_delivers_code_end_to_end(smtp_server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "0")
    monkeypatch.setenv("CAMPUS_MAIL_PROVIDER", "smtp")
    monkeypatch.setenv("CAMPUS_SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("CAMPUS_SMTP_PORT", str(smtp_server.server_address[1]))
    monkeypatch.setenv("CAMPUS_SMTP_STARTTLS", "0")
    monkeypatch.setenv("CAMPUS_SMTP_SSL", "0")
    monkeypatch.setenv("CAMPUS_SMTP_FROM", "noreply@campus.test")
    client = TestClient(app)

    r = client.post("/api/auth/code", json={"email": "User@Example.com"})
    assert r.status_code == 200, r.text
    assert r.json().get("dev_code") is None
    assert len(smtp_server.messages) == 1

    msg = email.message_from_string(smtp_server.messages[0]["data"], policy=policy.default)
    assert msg["To"] == "user@example.com"
    assert msg["From"] == "noreply@campus.test"
    assert "验证码" in str(msg["Subject"])
    body = msg.get_content()
    match = re.search(r"\b(\d{6})\b", body)
    assert match, body

    v = client.post("/api/auth/verify", json={"email": "user@example.com", "code": match.group(1)})
    assert v.status_code == 200, v.text
    assert v.json()["email"] == "user@example.com"


def test_smtp_config_error_returns_503_and_rolls_back_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_MAIL_PROVIDER", "smtp")
    monkeypatch.delenv("CAMPUS_SMTP_HOST", raising=False)
    client = TestClient(app)
    r = client.post("/api/auth/code", json={"email": "a@b.com"})
    assert r.status_code == 503
    assert "CAMPUS_SMTP_HOST" in r.json()["detail"]

    # 失败后验证码与冷却已回滚：换回 noop 可立即重试同一邮箱
    monkeypatch.setenv("CAMPUS_MAIL_PROVIDER", "noop")
    assert client.post("/api/auth/code", json={"email": "a@b.com"}).status_code == 200


def test_sso_provider_is_reserved_and_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_MAIL_PROVIDER", "sso")
    assert isinstance(mail.get_provider(), mail.SsoProvider)
    client = TestClient(app)
    r = client.post("/api/auth/code", json={"email": "a@b.com"})
    assert r.status_code == 503
    assert "尚未接入" in r.json()["detail"]


def test_unknown_provider_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_MAIL_PROVIDER", "carrier-pigeon")
    with pytest.raises(mail.MailError, match="不支持的邮件通道"):
        mail.get_provider()


def test_smtp_provider_env_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_SMTP_HOST", "smtp.example.com")
    for name in ("CAMPUS_SMTP_PORT", "CAMPUS_SMTP_SSL", "CAMPUS_SMTP_STARTTLS", "CAMPUS_SMTP_FROM", "CAMPUS_SMTP_USER"):
        monkeypatch.delenv(name, raising=False)
    p = mail.SmtpProvider.from_env()
    assert p.host == "smtp.example.com" and p.port == 587
    assert p.use_ssl is False and p.starttls is True
    assert p.sender == "no-reply@campus.local"

    monkeypatch.setenv("CAMPUS_SMTP_PORT", "465")
    p465 = mail.SmtpProvider.from_env()
    assert p465.port == 465 and p465.use_ssl is True and p465.starttls is False

    monkeypatch.setenv("CAMPUS_SMTP_PORT", "not-a-port")
    with pytest.raises(mail.MailError, match="CAMPUS_SMTP_PORT"):
        mail.SmtpProvider.from_env()


def test_code_endpoint_rate_limit_returns_429(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_RATE_LIMIT_AUTH_CODE", "2/60")
    client = TestClient(app)
    assert client.post("/api/auth/code", json={"email": "a@b.com"}).status_code == 200
    assert client.post("/api/auth/code", json={"email": "c@d.com"}).status_code == 200
    r = client.post("/api/auth/code", json={"email": "e@f.com"})
    assert r.status_code == 429
    assert "频繁" in r.json()["detail"]
    assert int(r.headers["Retry-After"]) >= 1


def test_verify_endpoint_rate_limit_returns_429(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_RATE_LIMIT_AUTH_VERIFY", "2/60")
    client = TestClient(app)
    body = {"email": "a@b.com", "code": "000000"}
    assert client.post("/api/auth/verify", json=body).status_code == 400
    assert client.post("/api/auth/verify", json=body).status_code == 400
    r = client.post("/api/auth/verify", json=body)
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) >= 1


def test_sliding_window_expires_and_counts_per_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_RATE_LIMIT_AUTH_CODE", "2/0.2")
    assert ratelimit.hit("auth_code", "203.0.113.1") is None
    assert ratelimit.hit("auth_code", "203.0.113.1") is None
    wait = ratelimit.hit("auth_code", "203.0.113.1")
    assert wait is not None and wait >= 1
    assert ratelimit.usage("auth_code", "203.0.113.1")["remaining"] == 0
    time.sleep(0.25)
    assert ratelimit.hit("auth_code", "203.0.113.1") is None
    # 不同 IP 独立计数
    assert ratelimit.hit("auth_code", "203.0.113.2") is None


def test_parse_rule_falls_back_on_invalid_values() -> None:
    assert ratelimit.parse_rule("bad", (5, 60.0)) == (5, 60.0)
    assert ratelimit.parse_rule("0/60", (5, 60.0)) == (5, 60.0)
    assert ratelimit.parse_rule("3/30", (5, 60.0)) == (3, 30.0)


def test_client_ip_uses_real_ip_only_from_internal_proxy() -> None:
    proxied = SimpleNamespace(client=SimpleNamespace(host="172.18.0.5"), headers={"x-real-ip": "203.0.113.9"})
    assert ratelimit.client_ip(proxied) == "203.0.113.9"

    direct = SimpleNamespace(client=SimpleNamespace(host="8.8.8.8"), headers={"x-real-ip": "1.1.1.1"})
    assert ratelimit.client_ip(direct) == "8.8.8.8"

    local = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})
    assert ratelimit.client_ip(local) == "127.0.0.1"
