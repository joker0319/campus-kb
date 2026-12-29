"""资源归属与查询过滤（T0.5）：交叉访问 404/403、admin 全量、viewer 只读。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api import (
    auth,
    db,
    feedback,
    jobs as jobs_store,
    memory,
    runlog,
    trace as trace_store,
    users,
)
from api.main import app


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """独立数据库与数据目录：真实 data/ 不受影响。"""
    auth.clear_codes()
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "1")
    monkeypatch.setenv("CAMPUS_AUTH_SECRET", "test-secret-ownership")
    monkeypatch.delenv("CAMPUS_ADMIN_EMAILS", raising=False)
    monkeypatch.setenv("CAMPUS_DATABASE_URL", f"sqlite:///{(tmp_path / 'ownership.db').as_posix()}")
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CAMPUS_SESSION_DIR", str(tmp_path / "sessions"))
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


def test_traces_isolated_between_users(client, accounts):
    mine = trace_store.RunRecorder(
        topic="alice 的选题", platform="wechat", style="auto", owner="alice@example.com"
    )
    mine.finish()
    legacy = trace_store.RunRecorder(topic="升级前的旧运行", platform="wechat", style="auto")
    legacy.finish()

    alice_ids = {x["runId"] for x in client.get("/api/traces", headers=accounts["alice"]).json()["items"]}
    assert mine.run_id in alice_ids and legacy.run_id in alice_ids

    bob_ids = {x["runId"] for x in client.get("/api/traces", headers=accounts["bob"]).json()["items"]}
    assert mine.run_id not in bob_ids
    assert legacy.run_id in bob_ids  # 无主历史记录仍对登录用户可见

    assert client.get(f"/api/traces/{mine.run_id}", headers=accounts["alice"]).status_code == 200
    assert client.get(f"/api/traces/{mine.run_id}", headers=accounts["bob"]).status_code == 404

    admin_ids = {x["runId"] for x in client.get("/api/traces", headers=accounts["admin"]).json()["items"]}
    assert mine.run_id in admin_ids and legacy.run_id in admin_ids
    assert client.get(f"/api/traces/{mine.run_id}", headers=accounts["admin"]).status_code == 200


def test_runs_isolated_including_stats(client, accounts):
    for run_id, owner, accepted in (
        ("run-alice", "alice@example.com", True),
        ("run-bob", "bob@example.com", False),
    ):
        runlog.start_run(run_id, question="问", runtime="test-runtime", model="m", owner=owner)
        runlog.append_event(run_id, {"type": "task.completed", "actor": "writer"})
        runlog.finish_run(run_id, {"accepted": accepted, "rounds": 1, "intent": {"kind": "write"}})

    def run_ids(headers):
        body = client.get("/api/runs", headers=headers).json()
        return {x["runId"] for x in body["items"]}

    assert run_ids(accounts["alice"]) == {"run-alice"}
    assert run_ids(accounts["bob"]) == {"run-bob"}
    assert run_ids(accounts["admin"]) == {"run-alice", "run-bob"}

    # 归属邮箱即使经过 runlog 脱敏也不能被改掉（否则过滤会失效）
    assert client.get("/api/runs/run-alice", headers=accounts["alice"]).status_code == 200
    assert client.get("/api/runs/run-alice", headers=accounts["bob"]).status_code == 404
    assert client.get("/api/runs/run-alice", headers=accounts["admin"]).status_code == 200

    # stats 按归属聚合
    assert client.get("/api/runs/stats", headers=accounts["alice"]).json()["totalRuns"] == 1
    assert client.get("/api/runs/stats", headers=accounts["bob"]).json()["totalRuns"] == 1
    assert client.get("/api/runs/stats", headers=accounts["admin"]).json()["totalRuns"] == 2


def test_feedback_and_finals_isolated(client, accounts):
    assert (
        client.post("/api/feedback", headers=accounts["alice"], json={"rating": "up", "title": "A 稿"}).status_code
        == 200
    )
    assert (
        client.post("/api/feedback", headers=accounts["bob"], json={"rating": "down", "title": "B 稿"}).status_code
        == 200
    )
    # 无主历史反馈：升级前写入的，登录用户仍可见
    feedback.record_feedback("up", title="旧反馈")

    alice_sum = client.get("/api/feedback/summary", headers=accounts["alice"]).json()
    bob_sum = client.get("/api/feedback/summary", headers=accounts["bob"]).json()
    admin_sum = client.get("/api/feedback/summary", headers=accounts["admin"]).json()
    assert alice_sum["total"] == 2 and alice_sum["up"] == 2  # 自己 + 无主
    assert bob_sum["total"] == 2 and bob_sum["down"] == 1
    assert admin_sum["total"] == 3 and admin_sum["up"] == 2 and admin_sum["down"] == 1

    payload = {
        "topic": "选题",
        "platform": "wechat",
        "style": "auto",
        "mode": "grounded",
        "article": {"title": "A 的最终版"},
        "markdown": "# A",
        "plain": "A",
        "sources": [],
    }
    created = client.post("/api/final", headers=accounts["alice"], json=payload)
    assert created.status_code == 200, created.text
    final_id = created.json()["id"]

    assert client.get("/api/final", headers=accounts["alice"]).json()["total"] == 1
    assert client.get("/api/final", headers=accounts["bob"]).json()["total"] == 0
    assert client.get(f"/api/final/{final_id}", headers=accounts["alice"]).status_code == 200
    assert client.get(f"/api/final/{final_id}", headers=accounts["bob"]).status_code == 404
    # admin 看全部
    assert client.get("/api/final", headers=accounts["admin"]).json()["total"] == 1
    assert client.get(f"/api/final/{final_id}", headers=accounts["admin"]).status_code == 200

    # 未登录访问新增鉴权的反馈接口返回 401
    anon = TestClient(app)
    assert anon.post("/api/feedback", json={"rating": "up"}).status_code == 401
    assert anon.get("/api/final").status_code == 401


def test_jobs_isolated_owner_recorded_and_idempotency_scoped(client, accounts, monkeypatch):
    existing = jobs_store.create_job(["alice 的选题"], owner="alice@example.com")

    alice_jobs = client.get("/api/jobs", headers=accounts["alice"]).json()
    bob_jobs = client.get("/api/jobs", headers=accounts["bob"]).json()
    assert [x["id"] for x in alice_jobs["items"]] == [existing["id"]]
    assert bob_jobs["items"] == []
    assert client.get(f"/api/jobs/{existing['id']}", headers=accounts["alice"]).status_code == 200
    assert client.get(f"/api/jobs/{existing['id']}", headers=accounts["bob"]).status_code == 404
    assert client.get(f"/api/jobs/{existing['id']}", headers=accounts["admin"]).status_code == 200
    assert client.get("/api/jobs/stats", headers=accounts["bob"]).json()["jobs"] == 0
    assert client.get("/api/jobs/stats", headers=accounts["admin"]).json()["jobs"] == 1

    # 通过 API 创建：owner 落进任务记录；后台执行打桩为空操作
    async def noop_run_job(*args, **kwargs):
        return {}

    monkeypatch.setattr(jobs_store, "run_job", noop_run_job)
    monkeypatch.setattr("api.main.deepseek.get_settings", lambda: SimpleNamespace(configured=True))
    r = client.post(
        "/api/jobs",
        headers={**accounts["alice"], "Idempotency-Key": "alice-key-1"},
        json={"topics": ["API 创建的选题"]},
    )
    assert r.status_code == 200, r.text
    job_id = r.json()["id"]
    assert jobs_store.load_job(job_id)["owner"] == "alice@example.com"
    assert client.get(f"/api/jobs/{job_id}", headers=accounts["bob"]).status_code == 404

    # 跨用户重放 / 重试：他人有主任务按不存在处理（404）
    other = jobs_store.create_job(["alice 待重试"], owner="alice@example.com")
    job_file = jobs_store.load_job(other["id"])
    job_file["items"][0]["status"] = "failed"
    jobs_store._write(job_file)
    assert (
        client.post(f"/api/jobs/{other['id']}/retry", headers=accounts["bob"]).status_code == 404
    )
    # 幂等键按归属隔离：同键不同用户不能拿到别人的任务
    jobs_store.create_job(["幂等选题"], idempotency_key="shared-key", owner="alice@example.com")
    with pytest.raises(ValueError, match="幂等键"):
        jobs_store.create_job(["幂等选题"], idempotency_key="shared-key", owner="bob@example.com")
    replay = jobs_store.create_job(["幂等选题"], idempotency_key="shared-key", owner="alice@example.com")
    assert replay.get("replayed") is True


def test_sessions_isolated_and_claimed_by_first_writer(client, accounts, monkeypatch):
    async def fake_agent(message, rules, history=None, **kwargs):
        return {"answer": "回答", "steps": [], "model": "m", "usedTools": []}

    monkeypatch.setattr("api.main.agent.run_agent", fake_agent)

    memory.append("sess-alice", "alice 的问题", "alice 的回答", owner="alice@example.com")
    assert memory.owner_of("sess-alice") == "alice@example.com"

    # bob 不能用 alice 的会话（读上下文、写入、清空都拒绝）
    r = client.post("/api/agent", headers=accounts["bob"], json={"message": "接着聊", "sessionId": "sess-alice"})
    assert r.status_code == 403
    assert client.delete("/api/agent/memory/sess-alice", headers=accounts["bob"]).status_code == 403
    assert memory.load("sess-alice")[-1]["content"] == "alice 的回答"  # 没被 bob 改掉

    # alice 自己可以继续并写回归属
    r = client.post("/api/agent", headers=accounts["alice"], json={"message": "继续", "sessionId": "sess-alice"})
    assert r.status_code == 200
    assert memory.owner_of("sess-alice") == "alice@example.com"
    assert memory.load("sess-alice")[-1]["content"] == "回答"

    # 无主历史会话：首个写入者认领，之后他人不可访问
    memory.append("legacy-sess", "旧问题", "旧回答")
    assert memory.owner_of("legacy-sess") is None
    r = client.post("/api/agent", headers=accounts["alice"], json={"message": "旧会话续聊", "sessionId": "legacy-sess"})
    assert r.status_code == 200
    assert memory.owner_of("legacy-sess") == "alice@example.com"
    assert (
        client.post("/api/agent", headers=accounts["bob"], json={"message": "插队", "sessionId": "legacy-sess"}).status_code
        == 403
    )

    # 清空自己的会话正常
    assert client.delete("/api/agent/memory/sess-alice", headers=accounts["alice"]).status_code == 200
    assert memory.load("sess-alice") == []


def test_viewer_is_read_only(client, accounts):
    trace_store.RunRecorder(topic="v", platform="wechat", style="auto", owner="viewer@example.com").finish()
    feedback.save_final({"article": {"title": "查看者的最终版"}}, owner="viewer@example.com")

    me = client.get("/api/auth/me", headers=accounts["viewer"])
    assert me.status_code == 200 and me.json()["role"] == "viewer"

    # 只读接口可用
    assert client.get("/api/traces", headers=accounts["viewer"]).status_code == 200
    assert client.get("/api/final", headers=accounts["viewer"]).status_code == 200
    assert client.get("/api/jobs", headers=accounts["viewer"]).status_code == 200
    assert client.get("/api/drafts", headers=accounts["viewer"]).status_code == 200
    assert client.get("/api/feedback/summary", headers=accounts["viewer"]).status_code == 200
    assert client.get("/api/agents", headers=accounts["viewer"]).status_code == 200

    # 写接口一律 403
    assert client.post("/api/agent", headers=accounts["viewer"], json={"message": "hi"}).status_code == 403
    assert client.delete("/api/agent/memory/x", headers=accounts["viewer"]).status_code == 403
    assert client.put("/api/drafts", headers=accounts["viewer"], json={"drafts": []}).status_code == 403
    assert client.delete("/api/drafts/d1", headers=accounts["viewer"]).status_code == 403
    assert (
        client.post("/api/feedback", headers=accounts["viewer"], json={"rating": "up"}).status_code == 403
    )
    assert (
        client.post("/api/final", headers=accounts["viewer"], json={"article": {"title": "x"}}).status_code == 403
    )
    assert (
        client.post("/api/jobs", headers=accounts["viewer"], json={"topics": ["选题一"]}).status_code == 403
    )
    assert client.post("/api/style-profile/wechat/approve", headers=accounts["viewer"]).status_code == 403
    assert (
        client.post("/api/skills/run", headers=accounts["viewer"], json={"skill": "content-plan", "params": {}}).status_code
        == 403
    )
    assert (
        client.post("/api/compose", headers=accounts["viewer"], json={"topic": "选题"}).status_code == 403
    )

    # editor 与 admin 可以正常写入（这里用 feedback 验证）
    assert (
        client.post("/api/feedback", headers=accounts["alice"], json={"rating": "up"}).status_code == 200
    )
    assert (
        client.post("/api/feedback", headers=accounts["admin"], json={"rating": "down"}).status_code == 200
    )
