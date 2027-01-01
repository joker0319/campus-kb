"""任务中断恢复（T0.7）：未完成任务枚举、启动自恢复、HTTP 恢复入口、重复路由清理。"""

from __future__ import annotations

import asyncio
import time
from collections import Counter

import pytest
from fastapi.testclient import TestClient

from api import deepseek, jobs as jobs_store, skill_registry
from api.main import app

SKILL = "campus-content-plan"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CAMPUS_JOB_RETRY_BASE_DELAY", "0")
    monkeypatch.setenv("CAMPUS_AI_PROVIDER", "mock")
    deepseek.get_settings.cache_clear()
    yield
    deepseek.get_settings.cache_clear()


def _fake_skill(calls: list[str] | None = None, *, fail: bool = False):
    async def fake_run(name, params=None, **kwargs):  # noqa: ANN001
        if calls is not None:
            calls.append(name)
        if fail:
            raise RuntimeError("模型超时")
        return {"kind": "plan", "title": "续跑", "markdown": "# 续跑", "draftPath": ""}

    return fake_run


def _make_interrupted(owner: str = "") -> dict:
    job = jobs_store.create_skill_job(SKILL, {"node": "开学"}, owner=owner)
    job["status"] = "running"
    job["items"][0]["status"] = "running"
    job["items"][0]["attempts"] = 1
    jobs_store._write(job)
    return job


def test_unfinished_jobs_lists_only_open_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skill_registry, "run_skill", _fake_skill())
    done_job = jobs_store.create_skill_job(SKILL, {"node": "毕业"})
    asyncio.run(jobs_store.run_job(done_job["id"], [], settings=deepseek.Settings(ai_provider="mock")))
    open_job = _make_interrupted()

    assert [j["id"] for j in jobs_store.unfinished_jobs()] == [open_job["id"]]


def test_recover_resumes_interrupted_job(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(skill_registry, "run_skill", _fake_skill(calls))
    job = _make_interrupted()

    results = asyncio.run(
        jobs_store.recover_unfinished_jobs([], settings=deepseek.Settings(ai_provider="mock"))
    )
    assert results == [{"id": job["id"], "status": "done", "resumed": 1}]
    assert len(calls) == 1

    loaded = jobs_store.load_job(job["id"])
    assert loaded["status"] == "done"
    assert loaded["items"][0]["status"] == "done"
    assert loaded["items"][0]["attempts"] == 2  # 保留原 attempts 再重跑一次

    assert jobs_store.unfinished_jobs() == []
    assert (
        asyncio.run(
            jobs_store.recover_unfinished_jobs([], settings=deepseek.Settings(ai_provider="mock"))
        )
        == []
    )


def test_recover_marks_failed_when_model_not_configured() -> None:
    job = _make_interrupted()
    cfg = deepseek.Settings(ai_provider="deepseek", deepseek_api_key="")

    results = asyncio.run(jobs_store.recover_unfinished_jobs([], settings=cfg))
    assert results[0]["id"] == job["id"]
    assert results[0]["status"] == "done" and results[0]["failed"] == 1
    assert "未配置模型密钥" in results[0]["error"]

    loaded = jobs_store.load_job(job["id"])
    assert loaded["status"] == "done"
    item = loaded["items"][0]
    assert item["status"] == "failed" and "未配置模型密钥" in item["error"]
    # 标记失败后可走已有 retry 重排
    assert jobs_store.requeue_failed(job["id"])["requeued"] == 1


def test_recover_finalizes_job_with_all_items_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skill_registry, "run_skill", _fake_skill())
    job = jobs_store.create_skill_job(SKILL, {"node": "开学"})
    asyncio.run(jobs_store.run_job(job["id"], [], settings=deepseek.Settings(ai_provider="mock")))
    # 模拟崩溃发生在条目都完成后、任务收尾前
    raw = jobs_store.load_job(job["id"])
    raw["status"] = "running"
    jobs_store._write(raw)

    results = asyncio.run(
        jobs_store.recover_unfinished_jobs([], settings=deepseek.Settings(ai_provider="mock"))
    )
    assert results == [{"id": job["id"], "status": "done", "resumed": 0}]
    assert jobs_store.load_job(job["id"])["status"] == "done"
    assert jobs_store.unfinished_jobs() == []


def test_recover_continues_when_one_job_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skill_registry, "run_skill", _fake_skill())
    first = _make_interrupted()
    second = _make_interrupted()
    real_run = jobs_store.run_job
    calls: list[str] = []

    async def flaky(job_id, rules, **kwargs):  # noqa: ANN001
        calls.append(job_id)
        if len(calls) == 1:
            raise RuntimeError("恢复炸了")
        return await real_run(job_id, rules, **kwargs)

    monkeypatch.setattr(jobs_store, "run_job", flaky)
    results = asyncio.run(
        jobs_store.recover_unfinished_jobs([], settings=deepseek.Settings(ai_provider="mock"))
    )
    by_id = {r["id"]: r for r in results}
    errored = first["id"] if calls[0] == first["id"] else second["id"]
    other = second["id"] if errored == first["id"] else first["id"]
    assert by_id[errored]["status"] == "error"
    assert "恢复炸了" in by_id[errored]["error"]
    assert by_id[other]["status"] == "done"


def test_resume_endpoint_resets_and_reruns(signed_in_client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skill_registry, "run_skill", _fake_skill())
    job = _make_interrupted()

    r = signed_in_client.post(f"/api/jobs/{job['id']}/resume")
    assert r.status_code == 200, r.text
    assert r.json() == {"id": job["id"], "status": "pending", "resumed": 1}

    d = signed_in_client.get(f"/api/jobs/{job['id']}").json()
    assert d["status"] == "done" and d["items"][0]["status"] == "done"

    # 已在跑且无中断条目：再调返回 400；不存在的任务同样 400
    assert signed_in_client.post(f"/api/jobs/{job['id']}/resume").status_code == 400
    assert signed_in_client.post("/api/jobs/job-missing/resume").status_code == 400


def test_resume_endpoint_hides_other_users_job(signed_in_client) -> None:
    job = _make_interrupted(owner="other@example.com")
    assert signed_in_client.post(f"/api/jobs/{job['id']}/resume").status_code == 404


def test_lifespan_recovers_unfinished_jobs_on_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    job = _make_interrupted()
    calls: list[str] = []
    seen_rules: list[object] = []

    async def fake_recover(rules, *, settings=None):  # noqa: ANN001
        seen_rules.append(rules)
        calls.append(job["id"])
        jobs_store.resume_job(job["id"])
        return [{"id": job["id"], "status": "pending", "resumed": 1}]

    monkeypatch.setattr(jobs_store, "recover_unfinished_jobs", fake_recover)
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        for _ in range(50):
            if calls:
                break
            time.sleep(0.01)
    assert calls == [job["id"]]
    # checker.load_rules() 返回 (rules, skipped)：启动恢复必须只传 rules 列表，不能把元组直接传进去
    assert len(seen_rules) == 1 and isinstance(seen_rules[0], list)
    assert seen_rules[0] and all(isinstance(r, dict) and r.get("id") for r in seen_rules[0])
    assert jobs_store.load_job(job["id"])["items"][0]["status"] == "pending"


def test_lifespan_skips_recovery_when_inprocess_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    job = _make_interrupted()
    calls: list[str] = []

    async def fake_recover(rules, *, settings=None):  # noqa: ANN001
        calls.append("called")
        return []

    monkeypatch.setattr(jobs_store, "recover_unfinished_jobs", fake_recover)
    monkeypatch.setenv("CAMPUS_INPROCESS_JOBS", "0")
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        time.sleep(0.05)
    assert calls == []
    loaded = jobs_store.load_job(job["id"])
    assert loaded is not None and loaded["status"] == "running"


def _route_paths(routes) -> list[str]:  # type: ignore[no-untyped-def]
    """展开 FastAPI include_router 的懒加载包含路由，拿到所有最终路径。"""
    out: list[str] = []
    for r in routes:
        path = getattr(r, "path", None)
        if path is not None:
            out.append(path)
            continue
        candidates = getattr(r, "effective_candidates", None)
        if callable(candidates):
            out.extend(ctx.path for ctx in candidates() if hasattr(ctx, "path"))
    return out


def test_style_profile_routes_registered_once() -> None:
    paths = Counter(_route_paths(app.routes))
    assert paths["/api/style-profile"] == 1
    assert paths["/api/style-profile/{platform}/approve"] == 1
    assert paths["/api/style-profile/{platform}/reject"] == 1
