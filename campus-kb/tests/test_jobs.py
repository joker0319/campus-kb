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
    """单条失败不中断整批。"""
    from api import pipeline

    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        if "失败" in topic:
            raise RuntimeError("模型挂了")
        yield {"type": "done", "result": {"article": {"title": "正常"}, "review": {"counts": {}}}}

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)
    job = jobs_store.create_job(["会失败的选题", "正常的选题"])
    out = asyncio.run(jobs_store.run_job(job["id"], [], email="jobsmoke@campus.local"))
    assert out["items"][0]["status"] == "failed"
    assert "模型挂了" in (out["items"][0]["error"] or "")
    assert out["items"][1]["status"] == "done"
    assert out["status"] == "done"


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
