"""独立 worker 进程（T3.3）：原子认领、轮询执行、进程内开关、HTTP 只入队与恢复接管。"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from api import deepseek, jobs as jobs_store, models, skill_registry, worker
from api.db import session_scope

SKILL = "campus-content-plan"


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CAMPUS_JOB_RETRY_BASE_DELAY", "0")
    monkeypatch.setenv("CAMPUS_AI_PROVIDER", "mock")
    monkeypatch.delenv("CAMPUS_INPROCESS_JOBS", raising=False)
    deepseek.get_settings.cache_clear()
    yield
    # 用例里可能把 get_settings 打桩成普通函数，恢复前先兜底
    clear = getattr(deepseek.get_settings, "cache_clear", None)
    if callable(clear):
        clear()


def _fake_skill(calls: list[str] | None = None):
    async def fake_run(name, params=None, **kwargs):  # noqa: ANN001
        if calls is not None:
            calls.append(name)
        return {"kind": "plan", "title": "worker 产出", "markdown": "# ok", "draftPath": ""}

    return fake_run


def _settings() -> deepseek.Settings:
    return deepseek.Settings(ai_provider="mock")


def _make_interrupted() -> dict:
    job = jobs_store.create_skill_job(SKILL, {"node": "开学"})
    job["status"] = "running"
    job["items"][0]["status"] = "running"
    job["items"][0]["attempts"] = 1
    jobs_store._write(job)
    return job


def test_inprocess_flag_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert jobs_store.inprocess_jobs_enabled() is True
    for raw in ("0", "false", "OFF", " no "):
        monkeypatch.setenv("CAMPUS_INPROCESS_JOBS", raw)
        assert jobs_store.inprocess_jobs_enabled() is False
    for raw in ("1", "true", "yes"):
        monkeypatch.setenv("CAMPUS_INPROCESS_JOBS", raw)
        assert jobs_store.inprocess_jobs_enabled() is True


def test_claim_job_is_exclusive_and_only_pending() -> None:
    job = jobs_store.create_skill_job(SKILL, {"node": "开学"})
    assert jobs_store.claim_job(job["id"]) is True
    assert jobs_store.claim_job(job["id"]) is False
    with session_scope() as session:
        row = session.get(models.Job, job["id"])
        assert row is not None and row.status == "running"
    # 重置为 pending 后可再次认领
    jobs_store.resume_job(job["id"])
    assert jobs_store.claim_job(job["id"]) is True
    with pytest.raises(ValueError):
        jobs_store.claim_job("../bad")


def test_pending_job_ids_filters_and_orders() -> None:
    first = jobs_store.create_skill_job(SKILL, {"node": "开学"})
    second = jobs_store.create_skill_job(SKILL, {"node": "毕业"})
    third = jobs_store.create_skill_job(SKILL, {"node": "招生"})
    assert jobs_store.claim_job(second["id"]) is True

    now = datetime.now(timezone.utc)
    with session_scope() as session:
        # 稳定创建时间顺序（同一毫秒内创建时默认时间可能相同）
        row1 = session.get(models.Job, first["id"])
        row3 = session.get(models.Job, third["id"])
        assert row1 is not None and row3 is not None
        row1.created_at = now
        row3.created_at = now + timedelta(seconds=5)
        # 知识库运维记录复用 jobs 表（kind=kb），不应进入任务队列
        session.add(
            models.Job(
                id="job-kb000001",
                kind=jobs_store.KIND_KB,
                status="pending",
                payload={"id": "job-kb000001", "kind": jobs_store.KIND_KB, "status": "pending", "items": []},
            )
        )

    ids = jobs_store.pending_job_ids()
    assert ids[:2] == [first["id"], third["id"]]
    assert second["id"] not in ids and "job-kb000001" not in ids
    assert jobs_store.pending_job_ids(limit=1) == [first["id"]]
    assert jobs_store.pending_job_ids(limit=0) == []


def test_process_next_job_claims_and_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(skill_registry, "run_skill", _fake_skill(calls))
    job = jobs_store.create_skill_job(SKILL, {"node": "开学"})
    jid = asyncio.run(jobs_store.process_next_job([], settings=_settings()))
    assert jid == job["id"]
    loaded = jobs_store.load_job(job["id"])
    assert loaded is not None and loaded["status"] == "done"
    assert loaded["items"][0]["status"] == "done"
    assert calls == [SKILL]
    assert asyncio.run(jobs_store.process_next_job([], settings=_settings())) is None


def test_claim_and_run_skips_when_not_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(skill_registry, "run_skill", _fake_skill(calls))
    job = jobs_store.create_skill_job(SKILL, {"node": "开学"})
    assert jobs_store.claim_job(job["id"]) is True
    out = asyncio.run(jobs_store.claim_and_run(job["id"], [], settings=_settings()))
    assert out is None and calls == []


def test_worker_once_recovers_interrupted_and_drains_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skill_registry, "run_skill", _fake_skill())
    interrupted = _make_interrupted()
    pending = jobs_store.create_skill_job(SKILL, {"node": "毕业"})

    executed = asyncio.run(worker.run_worker(once=True, rules=[], settings=_settings()))
    # 启动恢复接手 running 中断任务；pending 留给轮询原子认领执行
    assert executed == [pending["id"]]
    for jid in (interrupted["id"], pending["id"]):
        loaded = jobs_store.load_job(jid)
        assert loaded is not None and loaded["status"] == "done"
        assert loaded["items"][0]["status"] == "done"
    assert jobs_store.unfinished_jobs() == []


def test_worker_poll_loop_picks_up_job_created_later(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skill_registry, "run_skill", _fake_skill())

    async def scenario() -> tuple[list[str], str]:
        stop = asyncio.Event()
        task = asyncio.create_task(
            worker.run_worker(poll_interval=0.01, rules=[], settings=_settings(), stop=stop)
        )
        await asyncio.sleep(0)
        job = jobs_store.create_skill_job(SKILL, {"node": "招生"})
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            loaded = jobs_store.load_job(job["id"])
            if loaded and loaded["status"] == "done":
                break
            await asyncio.sleep(0.01)
        stop.set()
        executed = await asyncio.wait_for(task, timeout=3)
        return executed, job["id"]

    executed, jid = asyncio.run(scenario())
    assert executed == [jid]
    loaded = jobs_store.load_job(jid)
    assert loaded is not None and loaded["status"] == "done"


def test_worker_max_idle_cycles_exits() -> None:
    out = asyncio.run(
        worker.run_worker(poll_interval=0, rules=[], settings=_settings(), max_idle_cycles=2)
    )
    assert out == []


def test_worker_cli_once_and_poll_interval_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skill_registry, "run_skill", _fake_skill())
    job = jobs_store.create_skill_job(SKILL, {"node": "开学"})
    assert worker.main(["--once", "--poll-interval", "0.1"]) == 0
    loaded = jobs_store.load_job(job["id"])
    assert loaded is not None and loaded["status"] == "done"
    with pytest.raises(SystemExit):
        worker.main(["--poll-interval", "0"])


def test_jobs_api_only_enqueues_when_inprocess_disabled(
    signed_in_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from api import pipeline

    async def fake_pipeline(topic, rules, **kwargs):  # noqa: ANN001
        yield {
            "type": "done",
            "result": {"article": {"title": f"标题：{topic}"}, "review": {"counts": {}}},
        }

    monkeypatch.setattr(pipeline, "run_pipeline_stream", fake_pipeline)
    monkeypatch.setattr(
        deepseek, "get_settings", lambda: deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="m")
    )
    monkeypatch.setenv("CAMPUS_INPROCESS_JOBS", "0")

    r = signed_in_client.post("/api/jobs", json={"topics": ["写一篇科研进展推文"], "platform": "wechat"})
    assert r.status_code == 200
    job_id = r.json()["id"]

    # API 进程内不执行：仍是 pending
    d = signed_in_client.get(f"/api/jobs/{job_id}").json()
    assert d["status"] == "pending" and d["items"][0]["status"] == "pending"

    executed = asyncio.run(worker.run_worker(once=True, rules=[], settings=_settings()))
    assert executed == [job_id]
    d = signed_in_client.get(f"/api/jobs/{job_id}").json()
    assert d["status"] == "done" and d["items"][0]["status"] == "done"


def test_resume_api_only_enqueues_when_inprocess_disabled(
    signed_in_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(skill_registry, "run_skill", _fake_skill())
    monkeypatch.setattr(
        deepseek, "get_settings", lambda: deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="m")
    )
    monkeypatch.setenv("CAMPUS_INPROCESS_JOBS", "0")

    job = _make_interrupted()
    r = signed_in_client.post(f"/api/jobs/{job['id']}/resume")
    assert r.status_code == 200 and r.json()["status"] == "pending"
    d = signed_in_client.get(f"/api/jobs/{job['id']}").json()
    assert d["status"] == "pending" and d["items"][0]["status"] == "pending"

    asyncio.run(worker.run_worker(once=True, rules=[], settings=_settings()))
    d = signed_in_client.get(f"/api/jobs/{job['id']}").json()
    assert d["status"] == "done" and d["items"][0]["status"] == "done"


def test_retry_api_only_enqueues_when_inprocess_disabled(
    signed_in_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(name, params=None, **kwargs):  # noqa: ANN001
        raise RuntimeError("模型挂了")

    monkeypatch.setattr(skill_registry, "run_skill", boom)
    monkeypatch.setattr(
        deepseek, "get_settings", lambda: deepseek.Settings(deepseek_api_key="sk-test", deepseek_model="m")
    )
    monkeypatch.setenv("CAMPUS_INPROCESS_JOBS", "0")

    job = jobs_store.create_skill_job(SKILL, {"node": "开学"})
    asyncio.run(jobs_store.run_job(job["id"], [], settings=_settings()))
    assert jobs_store.load_job(job["id"])["items"][0]["status"] == "dead"

    monkeypatch.setattr(skill_registry, "run_skill", _fake_skill())
    r = signed_in_client.post(f"/api/jobs/{job['id']}/retry")
    assert r.status_code == 200 and r.json()["status"] == "pending"
    assert signed_in_client.get(f"/api/jobs/{job['id']}").json()["status"] == "pending"

    asyncio.run(worker.run_worker(once=True, rules=[], settings=_settings()))
    assert signed_in_client.get(f"/api/jobs/{job['id']}").json()["items"][0]["status"] == "done"


def test_mcp_start_job_respects_inprocess_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    from api import mcp_server

    monkeypatch.setenv("CAMPUS_INPROCESS_JOBS", "0")

    async def go() -> bool:
        return mcp_server._start_job("job-abc123")

    assert asyncio.run(go()) is False
