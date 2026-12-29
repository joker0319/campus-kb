"""业务存储切关系库后的专项测试：事务回滚、owner 列、幂等列与入队指标落库。"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from api import db, drafts, feedback, jobs, memory, models, trace


def test_drafts_save_is_atomic(monkeypatch: pytest.MonkeyPatch) -> None:
    """整份覆盖在同一事务里：写入中途失败，旧草稿仍在。"""
    drafts.save_drafts("a@example.com", [{"id": "d1", "at": 1, "topic": "旧", "result": {"a": 1}}])

    def boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("boom")

    monkeypatch.setattr(drafts, "_insert_items", boom)
    with pytest.raises(RuntimeError):
        drafts.save_drafts("a@example.com", [{"id": "d2", "at": 2, "topic": "新", "result": {"a": 2}}])

    remaining = drafts.load_drafts("a@example.com")
    assert [d["id"] for d in remaining] == ["d1"]


def test_owner_columns_normalized_across_stores() -> None:
    memory.append("s-owner", "问题", "回答", owner="Alice@Example.com")
    memory.save_draft("s-owner", "选题", "auto", "wechat", {"article": {"title": "标题"}})
    feedback.record_feedback("up", title="稿", owner="Alice@Example.com")
    feedback.save_final({"article": {"title": "最终版"}}, owner="ALICE@example.com")
    trace.save_run({"runId": "tr-owner", "owner": "Alice@Example.com", "steps": []})
    job = jobs.create_job(["写一篇科研进展推文"], owner="Alice@Example.com")

    with db.session_scope() as session:
        assert session.get(models.ChatSession, "s-owner").owner == "alice@example.com"
        assert session.get(models.SessionDraft, "s-owner").owner == "alice@example.com"
        fb = session.scalars(select(models.Feedback)).one()
        assert fb.owner == "alice@example.com"
        final = session.scalars(select(models.Final)).one()
        assert final.owner == "alice@example.com"
        assert session.get(models.Trace, "tr-owner").owner == "alice@example.com"
        job_row = session.get(models.Job, job["id"])
        assert job_row is not None and job_row.owner == "alice@example.com"


def test_session_draft_owner_claimed_when_session_gets_owner() -> None:
    """先保存草稿、后写入带 owner 的会话轮次：草稿归属随会话补记。"""
    memory.save_draft("s-late", "选题", "auto", "wechat", {"article": {"title": "标题"}})
    memory.append("s-late", "问题", "回答", owner="Bob@Example.com")
    with db.session_scope() as session:
        row = session.get(models.SessionDraft, "s-late")
        assert row is not None and row.owner == "bob@example.com"


def test_jobs_idempotency_and_enqueue_stored_in_db() -> None:
    first = jobs.create_job(["写一篇科研进展推文"], idempotency_key="db-key-1", owner="a@example.com")
    replay = jobs.create_job(["写一篇科研进展推文"], idempotency_key="db-key-1", owner="a@example.com")
    assert replay["id"] == first["id"] and replay.get("replayed") is True

    with db.session_scope() as session:
        row = session.get(models.Job, first["id"])
        assert row is not None
        assert row.idempotency_key == "db-key-1"
        assert row.idempotency_fingerprint
        assert row.enqueue_ms is not None and row.enqueue_ms >= 0
        assert row.owner == "a@example.com"

    # 唯一索引兜底：绕过应用层直接插入同幂等键的另一个任务会冲突
    with pytest.raises(IntegrityError):
        with db.session_scope() as session:
            session.add(models.Job(id="job-dup", idempotency_key="db-key-1", payload={"id": "job-dup"}))
            session.flush()
