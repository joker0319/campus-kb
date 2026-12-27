"""任务队列（批量成稿）：登记校验、逐条执行、风险拦截、失败不中断、接口鉴权。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import jobs as jobs_store


@pytest.fixture(autouse=True)
def _isolated_jobs(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CAMPUS_JOB_RETRY_BASE_DELAY", "0")


def test_create_job_validates_topics() -> None:
    job = jobs_store.create_job(["写一篇科研进展推文", "写一篇校园开放日笔记"])
    assert job["id"].startswith("job-")
    assert job["status"] == "pending"
    assert [i["topic"] for i in job["items"]] == ["写一篇科研进展推文", "写一篇校园开放日笔记"]
    assert all(i["status"] == "pending" for i in job["items"])

    with pytest.raises(ValueError):
        jobs_store.create_job([])
    with pytest.raises(ValueError):
        jobs_store.create_job(["x"])  # 太短
    with pytest.raises(ValueError):
        jobs_store.create_job([f"选题{i}" for i in range(11)])  # 超过上限


def test_job_id_validation(tmp_path: Path) -> None:
    assert jobs_store.load_job("job-missing") is None
    with pytest.raises(ValueError):
        jobs_store.load_job("../evil")


def test_run_job_runs_all_and_marks_risk_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """逐条执行：正常选题走流水线记 done；风险选题直接 failed，不调模型。"""
    from api import pipeline

    calls: list[str] = []

    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        calls.append(topic)
        rec = kwargs.get("recorder")
        done_result = {
            "article": {"title": f"标题：{topic}"},
            "review": {"counts": {"total": 0, "error": 0, "warn": 0, "info": 0}},
        }
        if rec is not None:
            rec.step({"id": "risk", "label": "输入风险检查", "detail": "通过"})
        yield {"type": "step", "id": "risk", "label": "输入风险检查", "detail": "通过"}
        yield {"type": "done", "result": done_result}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)
    job = jobs_store.create_job(["写一篇科研进展推文", "写一篇中、港、台三地交流推文"])
    out = asyncio.run(jobs_store.run_job(job["id"], [], email="jobsmoke@campus.local"))

    assert out["status"] == "done"
    items = out["items"]
    assert items[0]["status"] == "done"
    assert items[0]["title"] == "标题：写一篇科研进展推文"
    assert items[0]["runId"]
    # 风险选题被拦，没有调用流水线
    assert items[1]["status"] == "failed"
    assert "输入风险拦截" in (items[1]["error"] or "")
    assert calls == ["写一篇科研进展推文"]
    # 落盘可读
    loaded = jobs_store.load_job(job["id"])
    assert loaded is not None and loaded["status"] == "done"


def test_run_job_continues_after_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """单条失败不中断整批；默认重试 3 次后进死信并保留原因。"""
    from api import pipeline

    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        if "失败" in topic:
            raise RuntimeError("模型挂了")
        yield {"type": "done", "result": {"article": {"title": "正常"}, "review": {"counts": {}}}}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)
    job = jobs_store.create_job(["会失败的选题", "正常的选题"])
    out = asyncio.run(jobs_store.run_job(job["id"], [], email="jobsmoke@campus.local"))
    assert out["items"][0]["status"] == "dead"
    assert out["items"][0]["attempts"] == 3
    assert out["items"][0]["deadAt"]
    assert "模型挂了" in (out["items"][0]["error"] or "")
    assert out["items"][1]["status"] == "done"
    assert out["status"] == "done"
    # 落盘同为死信状态
    assert jobs_store.load_job(job["id"])["items"][0]["status"] == "dead"


def test_retry_then_success_records_attempts_and_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """前两次失败、第三次成功：退避时长按指数递增，最终 done 且 attempts=3。"""
    from api import pipeline

    monkeypatch.setenv("CAMPUS_JOB_RETRY_BASE_DELAY", "0.5")
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(jobs_store, "_sleep", fake_sleep)
    calls = {"n": 0}

    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError(f"第 {calls['n']} 次失败")
        yield {"type": "done", "result": {"article": {"title": "成功"}, "review": {"counts": {}}}}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)
    job = jobs_store.create_job(["会重试的选题"])
    out = asyncio.run(jobs_store.run_job(job["id"], [], email="jobsmoke@campus.local"))
    item = out["items"][0]
    assert item["status"] == "done"
    assert item["attempts"] == 3
    assert item["error"] is None
    assert sleeps == [0.5, 1.0]


def test_dead_letters_and_requeue(monkeypatch: pytest.MonkeyPatch) -> None:
    """死信可查询、可重放；重排后已完成的条目跳过、死信失败条目重跑。"""
    from api import pipeline

    state = {"fail": True}

    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        if "失败" in topic and state["fail"]:
            raise RuntimeError("模型挂了")
        yield {"type": "done", "result": {"article": {"title": "好了"}, "review": {"counts": {}}}}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)
    job = jobs_store.create_job(["会失败的选题", "正常的选题"])
    out = asyncio.run(jobs_store.run_job(job["id"], [], email="jobsmoke@campus.local"))
    assert [i["status"] for i in out["items"]] == ["dead", "done"]

    dead = jobs_store.list_dead_letters()
    assert len(dead) == 1
    assert dead[0]["jobId"] == job["id"] and dead[0]["topic"] == "会失败的选题"
    assert dead[0]["attempts"] == 3 and "模型挂了" in dead[0]["error"]

    state["fail"] = False
    requeued = jobs_store.requeue_failed(job["id"])
    assert requeued == {"id": job["id"], "status": "pending", "requeued": 1}
    out2 = asyncio.run(jobs_store.run_job(job["id"], [], email="jobsmoke@campus.local"))
    assert [i["status"] for i in out2["items"]] == ["done", "done"]
    assert out2["items"][0]["attempts"] == 1
    assert jobs_store.list_dead_letters() == []


def test_requeue_requires_failed_items(monkeypatch: pytest.MonkeyPatch) -> None:
    from api import pipeline

    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        yield {"type": "done", "result": {"article": {"title": "正常"}, "review": {"counts": {}}}}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)
    job = jobs_store.create_job(["正常的选题"])
    asyncio.run(jobs_store.run_job(job["id"], []))
    with pytest.raises(ValueError, match="没有可重试"):
        jobs_store.requeue_failed(job["id"])
    with pytest.raises(ValueError, match="任务不存在"):
        jobs_store.requeue_failed("job-missing")


def test_risk_blocked_is_terminal_without_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """风险拦截不重试：attempts 不增加、直接 failed，不进死信。"""
    from api import pipeline

    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        yield {"type": "done", "result": {"article": {"title": "x"}, "review": {"counts": {}}}}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)
    job = jobs_store.create_job(["写一篇中、港、台三地交流推文"])
    out = asyncio.run(jobs_store.run_job(job["id"], []))
    item = out["items"][0]
    assert item["status"] == "failed" and item["attempts"] == 0
    assert jobs_store.list_dead_letters() == []


def test_idempotency_key_creates_only_one_job() -> None:
    first = jobs_store.create_job(["写一篇科研进展推文"], idempotency_key="k-1")
    again = jobs_store.create_job(["写一篇科研进展推文"], idempotency_key="k-1")
    assert again["id"] == first["id"]
    assert again.get("replayed") is True
    assert "replayed" not in (jobs_store.load_job(first["id"]) or {})
    assert len(jobs_store.list_jobs(limit=100)) == 1

    # 同键不同参数 → 拒绝
    with pytest.raises(ValueError, match="不同"):
        jobs_store.create_job(["另一条选题"], idempotency_key="k-1")
    # 非法键
    with pytest.raises(ValueError, match="幂等键"):
        jobs_store.create_job(["写一篇科研进展推文"], idempotency_key="a b/c")


def test_thousand_duplicate_submissions_only_one_job_and_fast_p95() -> None:
    """1000 次重复提交只建 1 条任务，入队额外开销 P95 < 30ms。"""
    base = jobs_store.create_job(["写一篇科研进展推文"], idempotency_key="idem-burst")
    seen = set()
    durations: list[float] = []
    import time

    for _ in range(1000):
        t0 = time.perf_counter()
        job = jobs_store.create_job(["写一篇科研进展推文"], idempotency_key="idem-burst")
        durations.append((time.perf_counter() - t0) * 1000)
        seen.add(job["id"])
    assert seen == {base["id"]}
    assert len(jobs_store.list_jobs(limit=1000)) == 1
    p95 = sorted(durations)[949]
    assert p95 < 30, f"P95 {p95:.2f}ms 超过 30ms"


def test_stats_counts_retries_dead_and_enqueue_p95(monkeypatch: pytest.MonkeyPatch) -> None:
    from api import pipeline

    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        if "失败" in topic:
            raise RuntimeError("模型挂了")
        yield {"type": "done", "result": {"article": {"title": "正常"}, "review": {"counts": {}}}}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)
    job = jobs_store.create_job(["会失败的选题", "正常的选题", "写一篇中、港、台交流推文"])
    asyncio.run(jobs_store.run_job(job["id"], []))

    s = jobs_store.stats()
    assert s["jobs"] == 1
    assert s["jobStatus"] == {"done": 1}
    assert s["items"] == {"total": 3, "done": 1, "failed": 1, "dead": 1, "pending": 0, "running": 0}
    assert s["retries"] == 2  # 死信条目尝试 3 次 → 2 次重试；风险拦截 0 次
    assert s["deadLetters"] == 1
    assert s["enqueue"]["samples"] == 1
    assert s["enqueue"]["p95Ms"] >= 0


def test_jobs_api_requires_login_and_works(monkeypatch: pytest.MonkeyPatch) -> None:
    from api import auth, pipeline
    from api.main import app

    # 未登录 → 401
    original = auth.token_email
    auth.token_email = lambda token: None
    try:
        anon = TestClient(app)
        assert anon.get("/api/jobs").status_code == 401
        assert anon.post("/api/jobs", json={"topics": ["写一篇科研进展推文"]}).status_code == 401
    finally:
        auth.token_email = original

    # 已登录（conftest 默认打桩）+ 假流水线
    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        yield {"type": "done", "result": {"article": {"title": f"标题：{topic}"}, "review": {"counts": {}}}}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)
    monkeypatch.setattr("api.deepseek.get_settings", lambda: __import__("api.deepseek", fromlist=["x"]).Settings(deepseek_api_key="sk-test", deepseek_model="m"))

    c = TestClient(app)
    c.headers["Authorization"] = "Bearer x"
    r = c.post("/api/jobs", json={"topics": ["写一篇科研进展推文"], "platform": "wechat"})
    assert r.status_code == 200
    body = r.json()
    job_id = body["id"]
    assert body["status"] == "pending"

    detail = c.get(f"/api/jobs/{job_id}")
    assert detail.status_code == 200
    # BackgroundTasks 在 TestClient 响应后执行；这里直接等任务跑完
    import time

    for _ in range(50):
        d = c.get(f"/api/jobs/{job_id}").json()
        if d["status"] == "done":
            break
        time.sleep(0.02)
    d = c.get(f"/api/jobs/{job_id}").json()
    assert d["status"] == "done"
    assert d["items"][0]["status"] == "done"

    lst = c.get("/api/jobs").json()
    assert lst["total"] >= 1 and any(x["id"] == job_id for x in lst["items"])
    assert c.get("/api/jobs/job-missing").status_code == 404

def test_run_job_writes_draft_to_user_box(monkeypatch: pytest.MonkeyPatch) -> None:
    """完成一条就把成稿写进该用户草稿箱（最新在前），item.draftId 可定位。"""
    from api import drafts as drafts_store
    from api import pipeline

    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        yield {
            "type": "done",
            "result": {
                "article": {"title": f"标题：{topic}", "lead": "", "sections": []},
                "review": {"counts": {"total": 0, "error": 0, "warn": 0, "info": 0}},
            },
        }

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)
    email = "writer@campus.local"
    drafts_store.save_drafts(
        email,
        [{"id": "d-old", "at": 1, "topic": "旧草稿", "result": {"article": {"title": "旧"}}}],
    )
    job = jobs_store.create_job(["写一篇科研进展推文"])
    out = asyncio.run(jobs_store.run_job(job["id"], [], email=email))

    draft_id = out["items"][0]["draftId"]
    assert draft_id and out["items"][0]["status"] == "done"
    saved = drafts_store.load_drafts(email)
    assert saved[0]["id"] == draft_id  # 最新在前
    assert saved[0]["result"]["article"]["title"] == "标题：写一篇科研进展推文"
    assert saved[1]["id"] == "d-old"  # 旧草稿仍在


def test_jobs_api_idempotency_stats_dead_and_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """接口层：Idempotency-Key 重放、stats/dead 路由不被 {job_id} 吞掉、retry 重排。"""
    import time

    from api import pipeline
    from api.main import app

    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        if "失败" in topic:
            raise RuntimeError("模型挂了")
        yield {"type": "done", "result": {"article": {"title": f"标题：{topic}"}, "review": {"counts": {}}}}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)
    monkeypatch.setattr(
        "api.deepseek.get_settings",
        lambda: __import__("api.deepseek", fromlist=["x"]).Settings(
            deepseek_api_key="sk-test", deepseek_model="m"
        ),
    )
    c = TestClient(app)
    c.headers["Authorization"] = "Bearer x"
    headers = {"Idempotency-Key": "api-key-1"}
    body = {"topics": ["会失败的选题", "正常的选题"], "platform": "wechat"}

    r1 = c.post("/api/jobs", json=body, headers=headers)
    assert r1.status_code == 200 and r1.json()["replayed"] is False
    job_id = r1.json()["id"]
    r2 = c.post("/api/jobs", json=body, headers=headers)
    assert r2.status_code == 200
    assert r2.json()["id"] == job_id and r2.json()["replayed"] is True

    # 同键不同参数
    r3 = c.post("/api/jobs", json={"topics": ["另一条选题"]}, headers=headers)
    assert r3.status_code == 400

    for _ in range(100):
        d = c.get(f"/api/jobs/{job_id}").json()
        if d["status"] == "done":
            break
        time.sleep(0.02)
    assert [i["status"] for i in d["items"]] == ["dead", "done"]

    stats = c.get("/api/jobs/stats").json()
    assert stats["jobs"] == 1 and stats["deadLetters"] == 1
    assert stats["items"]["dead"] == 1 and stats["items"]["done"] == 1
    assert stats["enqueue"]["samples"] == 1

    dead = c.get("/api/jobs/dead").json()
    assert dead["total"] == 1
    assert dead["items"][0]["jobId"] == job_id
    assert dead["items"][0]["topic"] == "会失败的选题"
    assert dead["items"][0]["attempts"] == 3

    # retry：让失败条目这次能过
    async def ok_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        yield {"type": "done", "result": {"article": {"title": f"标题：{topic}"}, "review": {"counts": {}}}}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", ok_pipeline)
    rr = c.post(f"/api/jobs/{job_id}/retry")
    assert rr.status_code == 200 and rr.json()["requeued"] == 1
    for _ in range(100):
        d = c.get(f"/api/jobs/{job_id}").json()
        if d["status"] == "done":
            break
        time.sleep(0.02)
    assert [i["status"] for i in d["items"]] == ["done", "done"]
    assert c.post("/api/jobs/job-missing/retry").status_code == 400
    assert c.get("/api/jobs/job-missing").status_code == 404


def test_jobs_api_idempotency_stats_dead_and_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """接口层：Idempotency-Key 重放、stats/dead 路由不被 {job_id} 吞掉、retry 重排。"""
    import time

    from api import pipeline
    from api.main import app

    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        if "失败" in topic:
            raise RuntimeError("模型挂了")
        yield {"type": "done", "result": {"article": {"title": f"标题：{topic}"}, "review": {"counts": {}}}}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)
    monkeypatch.setattr(
        "api.deepseek.get_settings",
        lambda: __import__("api.deepseek", fromlist=["x"]).Settings(
            deepseek_api_key="sk-test", deepseek_model="m"
        ),
    )
    c = TestClient(app)
    c.headers["Authorization"] = "Bearer x"
    headers = {"Idempotency-Key": "api-key-1"}
    body = {"topics": ["会失败的选题", "正常的选题"], "platform": "wechat"}

    r1 = c.post("/api/jobs", json=body, headers=headers)
    assert r1.status_code == 200 and r1.json()["replayed"] is False
    job_id = r1.json()["id"]
    r2 = c.post("/api/jobs", json=body, headers=headers)
    assert r2.status_code == 200
    assert r2.json()["id"] == job_id and r2.json()["replayed"] is True

    # 同键不同参数
    r3 = c.post("/api/jobs", json={"topics": ["另一条选题"]}, headers=headers)
    assert r3.status_code == 400

    for _ in range(100):
        d = c.get(f"/api/jobs/{job_id}").json()
        if d["status"] == "done":
            break
        time.sleep(0.02)
    assert [i["status"] for i in d["items"]] == ["dead", "done"]

    stats = c.get("/api/jobs/stats").json()
    assert stats["jobs"] == 1 and stats["deadLetters"] == 1
    assert stats["items"]["dead"] == 1 and stats["items"]["done"] == 1
    assert stats["enqueue"]["samples"] == 1

    dead = c.get("/api/jobs/dead").json()
    assert dead["total"] == 1
    assert dead["items"][0]["jobId"] == job_id
    assert dead["items"][0]["topic"] == "会失败的选题"
    assert dead["items"][0]["attempts"] == 3

    # retry：让失败条目这次能过
    async def ok_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        yield {"type": "done", "result": {"article": {"title": f"标题：{topic}"}, "review": {"counts": {}}}}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", ok_pipeline)
    rr = c.post(f"/api/jobs/{job_id}/retry")
    assert rr.status_code == 200 and rr.json()["requeued"] == 1
    for _ in range(100):
        d = c.get(f"/api/jobs/{job_id}").json()
        if d["status"] == "done":
            break
        time.sleep(0.02)
    assert [i["status"] for i in d["items"]] == ["done", "done"]
    assert c.post("/api/jobs/job-missing/retry").status_code == 400
    assert c.get("/api/jobs/job-missing").status_code == 404


def test_skill_job_runs_and_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """skill 异步任务：入队清洗参数、运行写草稿、幂等重放只建一条。"""
    from api import deepseek, skill_registry, skills

    monkeypatch.setattr(skills, "draft_dir", lambda: tmp_path / "skill-drafts")
    skill_registry.reset_cache()
    job = jobs_store.create_skill_job(
        "campus-content-plan",
        {"node": "开学", "count": 2, "ignored": 1},
        label="开学策划",
        idempotency_key="skill-idem-1",
    )
    assert job["kind"] == "skill" and job["skill"] == "campus-content-plan"
    assert job["params"] == {"node": "开学", "count": 2}  # 未知参数被清洗

    replay = jobs_store.create_skill_job(
        "campus-content-plan",
        {"node": "开学", "count": 2},
        label="开学策划",
        idempotency_key="skill-idem-1",
    )
    assert replay["id"] == job["id"] and replay.get("replayed") is True
    assert len(jobs_store.list_jobs(limit=100)) == 1
    with pytest.raises(ValueError, match="不同"):
        jobs_store.create_skill_job(
            "campus-content-plan",
            {"node": "毕业", "count": 2},
            label="开学策划",
            idempotency_key="skill-idem-1",
        )

    out = asyncio.run(
        jobs_store.run_job(job["id"], [], settings=deepseek.Settings(ai_provider="mock"))
    )
    item = out["items"][0]
    assert item["status"] == "done"
    assert item["result"]["kind"] == "plan"
    assert Path(item["draftPath"]).exists()


def test_skill_job_retries_to_dead_then_requeue(monkeypatch: pytest.MonkeyPatch) -> None:
    """skill 失败按指数退避重试，耗尽进死信；重排后可成功。"""
    from api import deepseek, skill_registry

    state = {"fail": True}

    async def fake_run(name, params=None, **kwargs):  # noqa: ANN001
        if state["fail"]:
            raise RuntimeError("模型超时")
        return {"kind": "plan", "title": "恢复", "markdown": "# 恢复", "draftPath": ""}

    monkeypatch.setattr(skill_registry, "run_skill", fake_run)
    job = jobs_store.create_skill_job(
        "campus-content-plan", {"node": "开学"}, idempotency_key="skill-fail-1"
    )
    out = asyncio.run(
        jobs_store.run_job(job["id"], [], settings=deepseek.Settings(ai_provider="mock"))
    )
    item = out["items"][0]
    assert item["status"] == "dead" and item["attempts"] == 3
    assert "模型超时" in (item["error"] or "")

    state["fail"] = False
    assert jobs_store.requeue_failed(job["id"])["requeued"] == 1
    out2 = asyncio.run(
        jobs_store.run_job(job["id"], [], settings=deepseek.Settings(ai_provider="mock"))
    )
    assert out2["items"][0]["status"] == "done"
    assert out2["items"][0]["title"] == "恢复"


def test_create_skill_job_validates_skill_and_params() -> None:
    with pytest.raises(ValueError, match="未注册"):
        jobs_store.create_skill_job("nope")
    with pytest.raises(ValueError, match="缺少必填参数"):
        jobs_store.create_skill_job("campus-content-plan", {})
    with pytest.raises(ValueError, match="缺少"):
        jobs_store.create_skill_job("", {})


def test_resume_job_resets_running_items(monkeypatch: pytest.MonkeyPatch) -> None:
    """中断（running）任务可恢复：非终态条目重置 pending，再 run_job 续跑。"""
    from api import deepseek, skill_registry

    async def fake_run(name, params=None, **kwargs):  # noqa: ANN001
        return {"kind": "plan", "title": "续跑", "markdown": "# 续跑", "draftPath": ""}

    monkeypatch.setattr(skill_registry, "run_skill", fake_run)
    job = jobs_store.create_skill_job("campus-content-plan", {"node": "开学"})
    job["status"] = "running"
    job["items"][0]["status"] = "running"
    job["items"][0]["attempts"] = 1
    jobs_store._write(job)

    out = jobs_store.resume_job(job["id"])
    assert out["resumed"] == 1 and out["status"] == "pending"
    loaded = jobs_store.load_job(job["id"])
    assert loaded["items"][0]["status"] == "pending"
    assert loaded["items"][0]["attempts"] == 1
    res = asyncio.run(
        jobs_store.run_job(job["id"], [], settings=deepseek.Settings(ai_provider="mock"))
    )
    assert res["items"][0]["status"] == "done"
    with pytest.raises(ValueError, match="没有中断"):
        jobs_store.resume_job(job["id"])


def test_skill_job_runs_and_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """skill 异步任务：入队清洗参数、运行写草稿、幂等重放只建一条。"""
    from api import deepseek, skill_registry, skills

    monkeypatch.setattr(skills, "draft_dir", lambda: tmp_path / "skill-drafts")
    skill_registry.reset_cache()
    job = jobs_store.create_skill_job(
        "campus-content-plan",
        {"node": "开学", "count": 2, "ignored": 1},
        label="开学策划",
        idempotency_key="skill-idem-1",
    )
    assert job["kind"] == "skill" and job["skill"] == "campus-content-plan"
    assert job["params"] == {"node": "开学", "count": 2}  # 未知参数被清洗

    replay = jobs_store.create_skill_job(
        "campus-content-plan",
        {"node": "开学", "count": 2},
        label="开学策划",
        idempotency_key="skill-idem-1",
    )
    assert replay["id"] == job["id"] and replay.get("replayed") is True
    assert len(jobs_store.list_jobs(limit=100)) == 1
    with pytest.raises(ValueError, match="不同"):
        jobs_store.create_skill_job(
            "campus-content-plan",
            {"node": "毕业", "count": 2},
            label="开学策划",
            idempotency_key="skill-idem-1",
        )

    out = asyncio.run(
        jobs_store.run_job(job["id"], [], settings=deepseek.Settings(ai_provider="mock"))
    )
    item = out["items"][0]
    assert item["status"] == "done"
    assert item["result"]["kind"] == "plan"
    assert Path(item["draftPath"]).exists()


def test_skill_job_retries_to_dead_then_requeue(monkeypatch: pytest.MonkeyPatch) -> None:
    """skill 失败按指数退避重试，耗尽进死信；重排后可成功。"""
    from api import deepseek, skill_registry

    state = {"fail": True}

    async def fake_run(name, params=None, **kwargs):  # noqa: ANN001
        if state["fail"]:
            raise RuntimeError("模型超时")
        return {"kind": "plan", "title": "恢复", "markdown": "# 恢复", "draftPath": ""}

    monkeypatch.setattr(skill_registry, "run_skill", fake_run)
    job = jobs_store.create_skill_job(
        "campus-content-plan", {"node": "开学"}, idempotency_key="skill-fail-1"
    )
    out = asyncio.run(
        jobs_store.run_job(job["id"], [], settings=deepseek.Settings(ai_provider="mock"))
    )
    item = out["items"][0]
    assert item["status"] == "dead" and item["attempts"] == 3
    assert "模型超时" in (item["error"] or "")

    state["fail"] = False
    assert jobs_store.requeue_failed(job["id"])["requeued"] == 1
    out2 = asyncio.run(
        jobs_store.run_job(job["id"], [], settings=deepseek.Settings(ai_provider="mock"))
    )
    assert out2["items"][0]["status"] == "done"
    assert out2["items"][0]["title"] == "恢复"


def test_create_skill_job_validates_skill_and_params() -> None:
    with pytest.raises(ValueError, match="未注册"):
        jobs_store.create_skill_job("nope")
    with pytest.raises(ValueError, match="缺少必填参数"):
        jobs_store.create_skill_job("campus-content-plan", {})
    with pytest.raises(ValueError, match="缺少"):
        jobs_store.create_skill_job("", {})


def test_resume_job_resets_running_items(monkeypatch: pytest.MonkeyPatch) -> None:
    """中断（running）任务可恢复：非终态条目重置 pending，再 run_job 续跑。"""
    from api import deepseek, skill_registry

    async def fake_run(name, params=None, **kwargs):  # noqa: ANN001
        return {"kind": "plan", "title": "续跑", "markdown": "# 续跑", "draftPath": ""}

    monkeypatch.setattr(skill_registry, "run_skill", fake_run)
    job = jobs_store.create_skill_job("campus-content-plan", {"node": "开学"})
    job["status"] = "running"
    job["items"][0]["status"] = "running"
    job["items"][0]["attempts"] = 1
    jobs_store._write(job)

    out = jobs_store.resume_job(job["id"])
    assert out["resumed"] == 1 and out["status"] == "pending"
    loaded = jobs_store.load_job(job["id"])
    assert loaded["items"][0]["status"] == "pending"
    assert loaded["items"][0]["attempts"] == 1
    res = asyncio.run(
        jobs_store.run_job(job["id"], [], settings=deepseek.Settings(ai_provider="mock"))
    )
    assert res["items"][0]["status"] == "done"
    with pytest.raises(ValueError, match="没有中断"):
        jobs_store.resume_job(job["id"])
