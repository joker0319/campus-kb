"""按用户配额限流（T3.2）测试。

覆盖：配额配置解析（含 0/off 关闭与非法回落）、按用户隔离与大小写归并、
窗口滑出恢复、助手 / 成稿 / 任务三组桶在 HTTP 接口上的 429 + Retry-After、
viewer 角色校验先于配额不消耗计数、request user 之间互不占用。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from api import auth, db, deepseek, ratelimit, users
from api.main import app


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    auth.clear_codes()
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "1")
    monkeypatch.setenv("CAMPUS_AUTH_SECRET", "test-secret-quota")
    monkeypatch.setenv("CAMPUS_EMBEDDING", "off")
    monkeypatch.delenv("CAMPUS_ADMIN_EMAILS", raising=False)
    monkeypatch.setenv("CAMPUS_DATABASE_URL", f"sqlite:///{(tmp_path / 'quota.db').as_posix()}")
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(tmp_path / "text"))
    for name in ("CAMPUS_QUOTA_COMPOSE", "CAMPUS_QUOTA_AGENT", "CAMPUS_QUOTA_JOBS"):
        monkeypatch.delenv(name, raising=False)
    db.init_db()
    yield
    auth.clear_codes()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _login(client: TestClient, email: str) -> dict[str, str]:
    auth.clear_codes()
    code = client.post("/api/auth/code", json={"email": email}).json()["dev_code"]
    r = client.post("/api/auth/verify", json={"email": email, "code": code})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


@pytest.fixture
def heads(client: TestClient) -> dict[str, dict[str, str]]:
    out = {
        "alice": _login(client, "alice@example.com"),
        "bob": _login(client, "bob@example.com"),
        "viewer": _login(client, "viewer@example.com"),
        "admin": _login(client, "admin@example.com"),
    }
    users.set_role("viewer@example.com", "viewer")
    users.set_role("admin@example.com", "admin")
    return out


def _no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """把模型配置打桩为未配置：请求在通过配额后返回 503，便于观察限流行为。"""
    monkeypatch.setattr(
        deepseek, "get_settings", lambda: deepseek.Settings(deepseek_api_key="")
    )


# ---------------------------------------------------------------- 配置与计数


def test_parse_quota_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    default = (60, 3600.0)
    assert ratelimit.parse_quota("", default) == default
    assert ratelimit.parse_quota("10/60", default) == (10, 60.0)
    assert ratelimit.parse_quota("0", default) == (0, 0.0)
    assert ratelimit.parse_quota("0/3600", default) == (0, 0.0)
    assert ratelimit.parse_quota("off", default) == (0, 0.0)
    assert ratelimit.parse_quota("OFF", default) == (0, 0.0)
    assert ratelimit.parse_quota("bad", default) == default
    assert ratelimit.parse_quota("-1/60", default) == default
    assert ratelimit.parse_quota("5/0", default) == default

    # 默认值
    assert ratelimit.quota_usage("compose", "a@example.com")["limit"] == 60
    assert ratelimit.quota_usage("agent", "a@example.com")["limit"] == 120
    assert ratelimit.quota_usage("jobs", "a@example.com")["limit"] == 20
    # 未登记桶回落通用默认
    assert ratelimit.quota_usage("unknown", "a@example.com")["limit"] == 60

    monkeypatch.setenv("CAMPUS_QUOTA_AGENT", "3/60")
    assert ratelimit.quota_usage("agent", "a@example.com")["limit"] == 3
    monkeypatch.setenv("CAMPUS_QUOTA_JOBS", "off")
    assert ratelimit.quota_usage("jobs", "a@example.com")["limit"] == 0
    monkeypatch.setenv("CAMPUS_QUOTA_COMPOSE", "bad")
    assert ratelimit.quota_usage("compose", "a@example.com")["limit"] == 60


def test_hit_user_quota_per_user_and_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_QUOTA_AGENT", "2/60")
    clock = {"t": 1000.0}
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: clock["t"])

    assert ratelimit.hit_user_quota("agent", "alice@example.com") is None
    assert ratelimit.hit_user_quota("agent", "ALICE@example.com") is None
    wait = ratelimit.hit_user_quota("agent", "alice@example.com")
    assert wait is not None and 1 <= wait <= 60
    # 大小写归一：同一个用户，用量已满
    usage = ratelimit.quota_usage("agent", "alice@example.com")
    assert usage == {"limit": 2, "window": 60.0, "used": 2, "remaining": 0}

    # 其他用户互不占用
    assert ratelimit.hit_user_quota("agent", "bob@example.com") is None
    assert ratelimit.quota_usage("agent", "bob@example.com")["used"] == 1

    # 窗口滑出后恢复
    clock["t"] += 61
    assert ratelimit.hit_user_quota("agent", "alice@example.com") is None


def test_disabled_quota_never_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_QUOTA_AGENT", "off")
    for _ in range(10):
        assert ratelimit.hit_user_quota("agent", "alice@example.com") is None
    assert ratelimit.quota_usage("agent", "alice@example.com")["limit"] == 0

    monkeypatch.setenv("CAMPUS_QUOTA_AGENT", "0/60")
    assert ratelimit.hit_user_quota("agent", "alice@example.com") is None


# ---------------------------------------------------------------- HTTP 接口


def test_agent_quota_http_429_and_user_isolation(
    client: TestClient,
    heads: dict[str, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_model(monkeypatch)
    monkeypatch.setenv("CAMPUS_QUOTA_AGENT", "2/60")

    first = client.post("/api/agent", json={"message": "校训是什么"}, headers=heads["alice"])
    assert first.status_code == 503
    second = client.post("/api/agent/stream", json={"message": "校训是什么"}, headers=heads["alice"])
    assert second.status_code == 503

    blocked = client.post("/api/agent/multi", json={"message": "校训是什么"}, headers=heads["alice"])
    assert blocked.status_code == 429
    assert blocked.headers.get("Retry-After", "").isdigit()
    assert "配额" in blocked.json()["detail"]

    # 流式与普通 / 多 Agent 共用同一 agent 桶；其他用户不受影响
    bob = client.post("/api/agent", json={"message": "校训是什么"}, headers=heads["bob"])
    assert bob.status_code == 503
    assert ratelimit.quota_usage("agent", "alice@example.com")["used"] == 2
    assert ratelimit.quota_usage("agent", "bob@example.com")["used"] == 1


def test_viewer_role_check_precedes_quota(
    client: TestClient,
    heads: dict[str, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_model(monkeypatch)
    monkeypatch.setenv("CAMPUS_QUOTA_AGENT", "1/60")

    for _ in range(3):
        r = client.post("/api/agent", json={"message": "校训是什么"}, headers=heads["viewer"])
        assert r.status_code == 403
    assert ratelimit.quota_usage("agent", "viewer@example.com")["used"] == 0
    assert ratelimit.quota_usage("agent", "alice@example.com")["used"] == 0


def test_compose_quota_http(
    client: TestClient,
    heads: dict[str, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_model(monkeypatch)
    monkeypatch.setenv("CAMPUS_QUOTA_COMPOSE", "1/60")

    first = client.post(
        "/api/compose/stream", json={"topic": "校园开放日"}, headers=heads["alice"]
    )
    assert first.status_code == 503

    blocked = client.post("/api/compose", json={"topic": "校园开放日"}, headers=heads["alice"])
    assert blocked.status_code == 429
    assert blocked.headers.get("Retry-After", "").isdigit()

    # 技能接口复用 compose 桶
    skill = client.post(
        "/api/skills/run",
        json={"skill": "campus-news-release", "params": {}},
        headers=heads["alice"],
    )
    assert skill.status_code == 429

    # admin 同样受配额约束（配额可按环境变量调整）
    admin_first = client.post(
        "/api/compose", json={"topic": "校园开放日"}, headers=heads["admin"]
    )
    assert admin_first.status_code == 503


def test_jobs_quota_http(
    client: TestClient,
    heads: dict[str, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_model(monkeypatch)
    monkeypatch.setenv("CAMPUS_QUOTA_JOBS", "1/60")

    payload: dict[str, Any] = {"topics": ["校园开放日"]}
    first = client.post("/api/jobs", json=payload, headers=heads["alice"])
    assert first.status_code == 503

    blocked = client.post("/api/jobs", json=payload, headers=heads["alice"])
    assert blocked.status_code == 429
    assert blocked.headers.get("Retry-After", "").isdigit()

    # 其它分组桶不受影响：agent 请求仍走到模型检查
    other = client.post("/api/agent", json={"message": "校训是什么"}, headers=heads["alice"])
    assert other.status_code == 503


def test_quota_disabled_by_env_http(
    client: TestClient,
    heads: dict[str, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_model(monkeypatch)
    monkeypatch.setenv("CAMPUS_QUOTA_AGENT", "off")

    for _ in range(4):
        r = client.post("/api/agent", json={"message": "校训是什么"}, headers=heads["alice"])
        assert r.status_code == 503
