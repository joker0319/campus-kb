"""会话管理（T2.3）：标题、列表/筛选/分页、详情、改名、删除与归属/角色约束。"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from api import auth, db, memory, users
from api.main import app


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch: pytest.MonkeyPatch):
    auth.clear_codes()
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "1")
    monkeypatch.setenv("CAMPUS_AUTH_SECRET", "test-secret-sessions")
    monkeypatch.delenv("CAMPUS_ADMIN_EMAILS", raising=False)
    monkeypatch.setenv("CAMPUS_DATABASE_URL", f"sqlite:///{(tmp_path / 'sessions.db').as_posix()}")
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path / "data"))
    db.init_db()
    yield
    auth.clear_codes()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _login(client: TestClient, email: str) -> dict[str, str]:
    auth.clear_codes()  # 绕开 60 秒重发冷却
    code = client.post("/api/auth/code", json={"email": email}).json()["dev_code"]
    r = client.post("/api/auth/verify", json={"email": email, "code": code})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


@pytest.fixture
def accounts(client: TestClient) -> dict[str, dict[str, str]]:
    heads = {
        "alice": _login(client, "alice@example.com"),
        "bob": _login(client, "bob@example.com"),
        "viewer": _login(client, "viewer@example.com"),
        "admin": _login(client, "admin@example.com"),
    }
    users.set_role("viewer@example.com", "viewer")
    users.set_role("admin@example.com", "admin")
    return heads


def _seed() -> None:
    memory.append("sess-alice", "校园开放日有什么安排？", "上午九点开始，有实验室参观。", owner="alice@example.com")
    memory.append("sess-bob", "帮我写一篇迎新推文", "好的，主题定为新生报到。", owner="bob@example.com")
    memory.append("sess-viewer", "往期推文怎么查？", "可在档案馆检索。", owner="viewer@example.com")
    memory.append("sess-legacy", "旧问题：接待日流程", "旧回答：于行政楼签到。")  # 无主历史


def test_auto_title_and_summary_fields():
    memory.append(
        "sess-a",
        "## 图书馆开放时间\n\n周末开放到几点？",
        "周末 10:00-20:00。[A1]",
        owner="alice@example.com",
    )
    detail = memory.get_session("sess-a")
    assert detail is not None
    assert detail["title"] == "图书馆开放时间 周末开放到几点？"
    assert detail["owner"] == "alice@example.com"
    assert detail["turns"][0] == {"role": "user", "content": "## 图书馆开放时间\n\n周末开放到几点？"}
    assert detail["updatedAt"]

    listing = memory.list_sessions(owner="alice@example.com")
    assert listing["total"] == 1
    item = listing["items"][0]
    assert item["id"] == "sess-a"
    assert item["turns"] == 1
    assert item["preview"] == "周末 10:00-20:00。"
    assert item["owner"] == "alice@example.com"

    # 超长提问截断成短标题
    long_q = "请帮我写一篇关于学校今年科研成果与人才培养亮点的公众号推文，要求语气正式"
    derived = memory.derive_title(long_q)
    assert derived.endswith("…") and len(derived) <= memory.AUTO_TITLE_CHARS + 1
    assert long_q.startswith(derived[:-1])


def test_list_sessions_owner_filter_query_order_and_pagination():
    _seed()
    memory.append("sess-newest", "最新的一条提问", "最新的回答", owner="alice@example.com")
    time.sleep(0.01)
    memory.append("sess-later", "稍后的提问", "稍后的回答", owner="alice@example.com")

    alice = memory.list_sessions(owner="alice@example.com")
    ids = [x["id"] for x in alice["items"]]
    # 本人的最新在前，无主历史可见，别人的会话不可见
    assert ids[:2] == ["sess-later", "sess-newest"]
    assert "sess-legacy" in ids and "sess-alice" in ids
    assert "sess-bob" not in ids and "sess-viewer" not in ids

    bob = memory.list_sessions(owner="bob@example.com")
    bob_ids = {x["id"] for x in bob["items"]}
    assert "sess-bob" in bob_ids and "sess-legacy" in bob_ids
    assert "sess-alice" not in bob_ids

    # admin 传 None 看全部
    everything = memory.list_sessions(owner=None)
    assert everything["total"] == 6

    # 按标题 / id / 对话内容模糊筛选
    by_title = memory.list_sessions(owner="alice@example.com", query="最新")
    assert [x["id"] for x in by_title["items"]] == ["sess-newest"]
    by_content = memory.list_sessions(owner="alice@example.com", query="行政楼")
    assert [x["id"] for x in by_content["items"]] == ["sess-legacy"]
    by_id = memory.list_sessions(owner=None, query="sess-bob")
    assert by_id["total"] == 1 and by_id["items"][0]["id"] == "sess-bob"

    # 分页：total 为筛选后的总数，limit/offset 控制返回
    page1 = memory.list_sessions(owner="alice@example.com", limit=2, offset=0)
    page2 = memory.list_sessions(owner="alice@example.com", limit=2, offset=2)
    assert page1["total"] == len(alice["items"])
    assert len(page1["items"]) == 2 and len(page2["items"]) == len(alice["items"]) - 2
    assert not {x["id"] for x in page1["items"]} & {x["id"] for x in page2["items"]}

    # like 通配符按字面匹配，不会被当成模式吞掉结果
    assert memory.list_sessions(owner=None, query="%")["total"] == 0


def test_rename_session_validation_and_persistence():
    memory.append("sess-r", "原始问题", "原始回答", owner="alice@example.com")
    before = memory.get_session("sess-r")
    assert before is not None

    updated = memory.rename_session("sess-r", "  新标题   带空格  ")
    assert updated is not None
    assert updated["title"] == "新标题 带空格"
    # 改名不动轮次与更新时间
    assert updated["turns"] == before["turns"]
    assert updated["updatedAt"] == before["updatedAt"]
    assert memory.get_session("sess-r")["title"] == "新标题 带空格"  # type: ignore[index]

    # 后续追加问答保留自定义标题
    memory.append("sess-r", "第二个问题", "第二个回答", owner="alice@example.com")
    assert memory.get_session("sess-r")["title"] == "新标题 带空格"  # type: ignore[index]

    with pytest.raises(ValueError, match="不能为空"):
        memory.rename_session("sess-r", "   ")
    with pytest.raises(ValueError, match="最多"):
        memory.rename_session("sess-r", "长" * (memory.TITLE_MAX_CHARS + 1))
    with pytest.raises(ValueError, match="sessionId"):
        memory.rename_session("../bad", "标题")
    assert memory.rename_session("missing-session", "标题") is None
    assert memory.get_session("missing-session") is None
    assert memory.get_session("../bad") is None


def test_legacy_session_without_title_derives_title_on_read():
    with db.session_scope() as session:
        session.add(
            db_models_chat_session("legacy-titled", "", [
                {"role": "user", "content": "历史提问：校徽含义"},
                {"role": "assistant", "content": "回答"},
            ])
        )
    detail = memory.get_session("legacy-titled")
    assert detail is not None and detail["title"] == "历史提问：校徽含义"
    listing = memory.list_sessions(owner="alice@example.com", query="校徽")
    assert [x["id"] for x in listing["items"]] == ["legacy-titled"]
    # 无标题无内容兜底
    with db.session_scope() as session:
        session.add(db_models_chat_session("empty-titled", "", []))
    empty = memory.get_session("empty-titled")
    assert empty is not None and empty["title"] == memory.DEFAULT_TITLE


def db_models_chat_session(sid: str, title: str, turns: list[dict[str, str]]):
    from api import models

    return models.ChatSession(
        id=sid,
        title=title,
        turns=turns,
        brief="",
        search_text=memory._build_search_text(turns, ""),
        owner="alice@example.com",
    )


def test_clear_removes_session_and_its_draft():
    memory.append("sess-c", "问题", "回答", owner="alice@example.com")
    memory.save_draft(
        "sess-c",
        "选题",
        "auto",
        "wechat",
        {"article": {"title": "标题", "lead": "", "sections": [], "tags": []}},
    )
    assert memory.load_draft("sess-c") is not None
    memory.clear("sess-c")
    assert memory.get_session("sess-c") is None
    assert memory.load_draft("sess-c") is None


def test_sessions_endpoints_ownership_and_permissions(client, accounts):
    _seed()

    # 列表：普通用户只看本人 + 无主，admin 看全部
    alice_list = client.get("/api/agent/sessions", headers=accounts["alice"])
    assert alice_list.status_code == 200
    alice_ids = {x["id"] for x in alice_list.json()["items"]}
    assert {"sess-alice", "sess-legacy"} <= alice_ids
    assert "sess-bob" not in alice_ids and "sess-viewer" not in alice_ids

    admin_list = client.get("/api/agent/sessions", headers=accounts["admin"])
    assert admin_list.status_code == 200
    assert {x["id"] for x in admin_list.json()["items"]} == {
        "sess-alice",
        "sess-bob",
        "sess-viewer",
        "sess-legacy",
    }
    # 列表带 owner 字段，admin 可分辨归属
    owners = {x["id"]: x["owner"] for x in admin_list.json()["items"]}
    assert owners["sess-bob"] == "bob@example.com" and owners["sess-legacy"] is None

    # viewer 可读自己的会话列表与详情
    viewer_list = client.get("/api/agent/sessions", headers=accounts["viewer"])
    assert viewer_list.status_code == 200
    assert {x["id"] for x in viewer_list.json()["items"]} == {"sess-viewer", "sess-legacy"}
    assert client.get("/api/agent/sessions/sess-viewer", headers=accounts["viewer"]).status_code == 200

    # 筛选与分页参数透传
    filtered = client.get(
        "/api/agent/sessions", headers=accounts["alice"], params={"query": "迎新"}
    )
    assert filtered.status_code == 200 and filtered.json()["total"] == 0  # bob 的筛选不到
    admin_filtered = client.get(
        "/api/agent/sessions", headers=accounts["admin"], params={"query": "迎新", "limit": 1}
    )
    assert [x["id"] for x in admin_filtered.json()["items"]] == ["sess-bob"]
    paged = client.get(
        "/api/agent/sessions", headers=accounts["admin"], params={"limit": 2, "offset": 1}
    )
    assert paged.json()["total"] == 4 and len(paged.json()["items"]) == 2

    # 详情：自己的 200，他人的 403，不存在的 404，admin 可看他人
    own = client.get("/api/agent/sessions/sess-alice", headers=accounts["alice"])
    assert own.status_code == 200
    assert own.json()["title"] == "校园开放日有什么安排？"
    assert own.json()["turns"][0]["role"] == "user"
    assert client.get("/api/agent/sessions/sess-alice", headers=accounts["bob"]).status_code == 403
    assert client.get("/api/agent/sessions/nope", headers=accounts["alice"]).status_code == 404
    assert client.get("/api/agent/sessions/sess-alice", headers=accounts["admin"]).status_code == 200
    # 无主历史会话可读
    assert client.get("/api/agent/sessions/sess-legacy", headers=accounts["bob"]).status_code == 200

    # 未登录 401
    assert client.get("/api/agent/sessions").status_code == 401

    # viewer 写操作一律 403，读不受影响
    assert (
        client.patch(
            "/api/agent/sessions/sess-viewer", headers=accounts["viewer"], json={"title": "新标题"}
        ).status_code
        == 403
    )
    assert (
        client.delete("/api/agent/sessions/sess-viewer", headers=accounts["viewer"]).status_code
        == 403
    )
    assert client.patch("/api/agent/sessions/sess-alice", headers=accounts["viewer"], json={"title": "x"}).status_code == 403
    assert client.delete("/api/agent/sessions/sess-alice", headers=accounts["viewer"]).status_code == 403


def test_session_rename_and_delete_http_flow(client, accounts):
    _seed()

    # 改标题：trim 后保存；空白标题 400；超长 422；他人 403；不存在 404
    renamed = client.patch(
        "/api/agent/sessions/sess-alice", headers=accounts["alice"], json={"title": "  开放日安排  "}
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "开放日安排"
    listing = client.get("/api/agent/sessions", headers=accounts["alice"]).json()
    assert next(x for x in listing["items"] if x["id"] == "sess-alice")["title"] == "开放日安排"

    blank = client.patch(
        "/api/agent/sessions/sess-alice", headers=accounts["alice"], json={"title": "   "}
    )
    assert blank.status_code == 400
    too_long = client.patch(
        "/api/agent/sessions/sess-alice",
        headers=accounts["alice"],
        json={"title": "长" * 81},
    )
    assert too_long.status_code == 422
    assert (
        client.patch(
            "/api/agent/sessions/sess-alice", headers=accounts["bob"], json={"title": "改别人的"}
        ).status_code
        == 403
    )
    assert (
        client.patch(
            "/api/agent/sessions/nope", headers=accounts["alice"], json={"title": "标题"}
        ).status_code
        == 404
    )
    # 未被越权改动
    assert memory.get_session("sess-alice")["title"] == "开放日安排"  # type: ignore[index]

    # admin 可改他人标题
    assert (
        client.patch(
            "/api/agent/sessions/sess-bob", headers=accounts["admin"], json={"title": "管理员改名"}
        ).status_code
        == 200
    )

    # 删除：他人 403；自己的删除后详情 404、列表不含；不存在 404
    assert client.delete("/api/agent/sessions/sess-alice", headers=accounts["bob"]).status_code == 403
    assert memory.get_session("sess-alice") is not None

    deleted = client.delete("/api/agent/sessions/sess-alice", headers=accounts["alice"])
    assert deleted.status_code == 200 and deleted.json() == {"ok": True}
    assert client.get("/api/agent/sessions/sess-alice", headers=accounts["alice"]).status_code == 404
    assert memory.get_session("sess-alice") is None
    remaining = {
        x["id"] for x in client.get("/api/agent/sessions", headers=accounts["admin"]).json()["items"]
    }
    assert "sess-alice" not in remaining
    assert client.delete("/api/agent/sessions/sess-alice", headers=accounts["alice"]).status_code == 404

    # admin 可删他人会话
    assert client.delete("/api/agent/sessions/sess-bob", headers=accounts["admin"]).status_code == 200
    assert memory.get_session("sess-bob") is None

    # 旧清空接口保持原语义（不存在也返回 ok，仍受归属/角色校验）
    assert client.delete("/api/agent/memory/legacy-none", headers=accounts["alice"]).status_code == 200
    assert client.delete("/api/agent/memory/sess-viewer", headers=accounts["alice"]).status_code == 403
    assert client.delete("/api/agent/memory/sess-viewer", headers=accounts["viewer"]).status_code == 403
