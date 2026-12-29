"""草稿接口：按登录用户隔离、整份覆盖、删除幂等、非法输入拒绝。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from api.main import app


@pytest.fixture(autouse=True)
def _isolated_drafts(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path))
    yield


def _draft(draft_id: str, topic: str, title: str) -> dict:
    return {
        "id": draft_id,
        "at": 1700000000000,
        "topic": topic,
        "result": {
            "topic": topic,
            "article": {"title": title, "lead": "", "sections": []},
            "markdown": f"# {title}",
        },
    }


def test_drafts_require_login() -> None:
    from api import auth
    from api.main import app as _app

    # conftest 默认打了 token_email 的桩：这里临时改成返回 None 模拟未登录
    import api.auth as auth_mod

    original = auth_mod.token_email
    auth_mod.token_email = lambda token: None
    try:
        c = TestClient(_app)
        assert c.get("/api/drafts").status_code == 401
        assert c.put("/api/drafts", json={"drafts": []}).status_code == 401
        assert c.delete("/api/drafts/d1").status_code == 401
    finally:
        auth_mod.token_email = original


def test_put_then_get_roundtrip_and_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from api import auth

    monkeypatch.setattr(auth, "token_email", lambda token: "a@campus.local")
    c = TestClient(app)
    c.headers["Authorization"] = "Bearer x"

    assert c.get("/api/drafts").json() == {"total": 0, "items": []}

    payload = [_draft(f"d{i}", f"选题{i}", f"标题{i}") for i in range(7)]
    r = c.put("/api/drafts", json={"drafts": payload})
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 5  # 最多保留 5 篇
    assert [x["id"] for x in body["items"]] == ["d0", "d1", "d2", "d3", "d4"]

    got = c.get("/api/drafts").json()
    assert got["total"] == 5
    assert got["items"][0]["result"]["article"]["title"] == "标题0"
    assert got["items"][0]["topic"] == "选题0"


def test_delete_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    from api import auth

    monkeypatch.setattr(auth, "token_email", lambda token: "a@campus.local")
    c = TestClient(app)
    c.headers["Authorization"] = "Bearer x"

    c.put("/api/drafts", json={"drafts": [_draft("d1", "A", "甲"), _draft("d2", "B", "乙")]})
    r = c.delete("/api/drafts/d1")
    assert r.status_code == 200
    assert [x["id"] for x in r.json()["items"]] == ["d2"]
    # 再删一次不报错
    assert c.delete("/api/drafts/d1").json()["total"] == 1
    # 非法 id 直接 400
    assert c.delete("/api/drafts/../etc").status_code in (400, 404)


def test_drafts_isolated_between_users(monkeypatch: pytest.MonkeyPatch) -> None:
    from api import auth

    def fake_token(token: str) -> str | None:
        return {"tok-a": "a@campus.local", "tok-b": "b@campus.local"}.get(token)

    monkeypatch.setattr(auth, "token_email", fake_token)

    ca = TestClient(app)
    ca.headers["Authorization"] = "Bearer tok-a"
    cb = TestClient(app)
    cb.headers["Authorization"] = "Bearer tok-b"

    ca.put("/api/drafts", json={"drafts": [_draft("a1", "A 的选题", "A 标题")]})
    assert cb.get("/api/drafts").json()["total"] == 0  # B 看不到 A 的草稿

    cb.put("/api/drafts", json={"drafts": [_draft("b1", "B 的选题", "B 标题")]})
    assert [x["id"] for x in ca.get("/api/drafts").json()["items"]] == ["a1"]
    assert [x["id"] for x in cb.get("/api/drafts").json()["items"]] == ["b1"]


def test_invalid_payload_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    from api import auth

    monkeypatch.setattr(auth, "token_email", lambda token: "a@campus.local")
    c = TestClient(app)
    c.headers["Authorization"] = "Bearer x"

    # 非法 id（路径穿越）
    r = c.put("/api/drafts", json={"drafts": [_draft("../evil", "x", "t")]})
    assert r.status_code in (400, 422)
    # 缺成稿内容
    r2 = c.put("/api/drafts", json={"drafts": [{"id": "d1", "at": 1, "topic": "x", "result": {}}]})
    assert r2.status_code in (400, 422)


def test_invalid_update_keeps_existing_and_owner_column(monkeypatch: pytest.MonkeyPatch) -> None:
    """校验失败整批不落库（单事务）；落库草稿带 owner 列。"""
    from api import auth, db, models

    monkeypatch.setattr(auth, "token_email", lambda token: "a@campus.local")
    c = TestClient(app)
    c.headers["Authorization"] = "Bearer x"
    assert c.put("/api/drafts", json={"drafts": [_draft("d1", "A", "甲"), _draft("d2", "B", "乙")]}).status_code == 200

    r = c.put("/api/drafts", json={"drafts": [_draft("d3", "C", "丙"), _draft("../evil", "x", "t")]})
    assert r.status_code in (400, 422)
    got = c.get("/api/drafts").json()
    assert [x["id"] for x in got["items"]] == ["d1", "d2"]

    with db.session_scope() as session:
        rows = session.scalars(select(models.Draft)).all()
        assert len(rows) == 2
        assert {row.owner for row in rows} == {"a@campus.local"}
        assert {row.position for row in rows} == {0, 1}
