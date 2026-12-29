"""JSON→关系库迁移脚本测试：解析各存储形状、幂等写入、dry-run 不落库。"""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import func, select

from api import db, models
from tools import migrate_json_to_db as migrate


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_json(path: Path, payload: object) -> None:
    _write(path, json.dumps(payload, ensure_ascii=False))


def _fixture_data(root: Path) -> None:
    _write_json(
        root / "sessions" / "s-1.json",
        {
            "turns": [
                {"role": "user", "content": "你好"},
                {"role": "assistant", "content": "在的"},
                {"role": "tool", "content": "忽略"},
            ],
            "brief": "简要",
            "updatedAt": "2026-12-01T00:00:00+00:00",
        },
    )
    _write_json(
        root / "drafts" / "abc123.json",
        {
            "drafts": [
                {
                    "id": "d-1",
                    "at": 1700000000000,
                    "topic": "校园开放日",
                    "result": {"article": {"title": "开放日"}},
                },
                {"id": "bad", "result": {}},
            ],
            "updatedAt": "2026-12-02T00:00:00+00:00",
        },
    )
    # 跨轮续稿草稿：单对象，不应进用户草稿表
    _write_json(
        root / "drafts" / "sess-scratch.json",
        {"topic": "续稿", "style": "auto", "platform": "wechat", "result": {"a": 1}},
    )
    _write_json(
        root / "traces" / "tr-1.json",
        {
            "runId": "tr-1",
            "at": 1700000001000,
            "topic": "毕业典礼",
            "platform": "wechat",
            "style": "news",
            "ok": True,
            "error": None,
            "steps": [{"label": "a"}, {"label": "b"}],
            "totalMs": 1200,
            "updatedAt": "2026-12-03T00:00:00+00:00",
        },
    )
    _write(
        root / "runs" / "ma-1.jsonl",
        "\n".join(
            json.dumps(x, ensure_ascii=False)
            for x in [
                {"record": "run", "runId": "ma-1", "at": 1700000002000, "question": "问", "runtime": "multi_agent", "model": "mock", "startedAt": "2026-12-04T00:00:00+00:00"},
                {"record": "event", "seq": 1, "type": "task"},
                {"record": "event", "seq": 2, "type": "done"},
                {"record": "summary", "at": 1700000003000, "adopted": True},
            ]
        )
        + "\n",
    )
    _write_json(
        root / "jobs" / "job-1.json",
        {
            "id": "job-1",
            "kind": "article",
            "platform": "wechat",
            "style": "auto",
            "status": "done",
            "createdAt": "2026-12-05T00:00:00+00:00",
            "updatedAt": "2026-12-05T00:01:00+00:00",
            "items": [{"topic": "a", "status": "done"}],
        },
    )
    _write_json(
        root / "finals" / "fin-1.json",
        {
            "id": "fin-1",
            "at": "2026-12-06T00:00:00+00:00",
            "topic": "科研",
            "title": "科研进展",
            "platform": "wechat",
            "style": "news",
            "mode": "auto",
            "article": {"title": "科研进展"},
        },
    )
    _write(
        root / "feedback.jsonl",
        "\n".join(
            [
                json.dumps({"id": "fb-1", "at": "2026-12-07T00:00:00+00:00", "rating": "up", "platform": "wechat", "mode": "auto"}),
                json.dumps({"id": "fb-2", "at": "2026-12-07T01:00:00+00:00", "rating": "down", "platform": "xhs"}),
                "{broken json",
                json.dumps({"id": "fb-3", "rating": "meh"}),
            ]
        )
        + "\n",
    )


def test_parse_run_lines_accepts_legacy_kind_records():
    text = "\n".join(
        json.dumps(x, ensure_ascii=False)
        for x in [
            {"kind": "run", "runId": "ma-old", "at": 1, "question": "问", "runtime": "event_driven_multi_agent", "model": "mock"},
            {"kind": "event", "seq": 1, "type": "run.started"},
            {"kind": "safety.input", "seq": 2, "type": "task.published"},
            {"kind": "summary", "at": 2, "accepted": True},
        ]
    )
    meta, events, summary = migrate._parse_run_lines(text)
    assert meta["runId"] == "ma-old" and meta["question"] == "问"
    assert len(events) == 2
    assert events[1]["kind"] == "safety.input"
    assert summary is not None and summary["accepted"] is True


def test_collect_parses_each_store(tmp_path):
    _fixture_data(tmp_path)
    tables, skipped = migrate.collect(tmp_path)

    assert len(tables["sessions"]) == 1
    assert tables["sessions"][0]["turns"] == [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "在的"},
    ]
    assert len(tables["drafts"]) == 1
    assert tables["drafts"][0]["owner_key"] == "abc123"
    assert tables["drafts"][0]["id"] == "d-1"
    assert tables["drafts"][0]["position"] == 0
    assert skipped["drafts"] == 1  # 非法草稿 1
    assert len(tables["session_drafts"]) == 1
    assert tables["session_drafts"][0]["session_id"] == "sess-scratch"
    assert tables["session_drafts"][0]["style"] == "auto"
    assert len(tables["traces"]) == 1
    assert tables["traces"][0]["step_count"] == 2
    assert len(tables["runs"]) == 1
    assert tables["runs"][0]["event_count"] == 2
    assert tables["runs"][0]["finished_at"] == 1700000003000
    assert len(tables["jobs"]) == 1
    assert tables["jobs"][0]["status"] == "done"
    assert len(tables["finals"]) == 1
    assert tables["finals"][0]["payload"]["article"] == {"title": "科研进展"}
    assert len(tables["feedback"]) == 2
    assert skipped["feedback"] == 2  # 坏行 + 非法 rating
    assert tables["users"] == []
    assert tables["audit"] == []


def test_collect_carries_owner_into_db(tmp_path):
    """T0.5 起记录带 owner：导入脚本要把归属回填到关系库 owner 列（邮箱大小写归一）。"""
    root = tmp_path / "data"
    _write_json(root / "sessions" / "s-owner.json", {"turns": [], "brief": "", "owner": "Alice@Example.com"})
    _write_json(root / "traces" / "tr-owner.json", {"runId": "tr-owner", "owner": "alice@example.com", "steps": []})
    _write(
        root / "runs" / "ma-owner.jsonl",
        json.dumps({"record": "run", "runId": "ma-owner", "owner": "alice@example.com"}) + "\n",
    )
    _write_json(root / "jobs" / "job-owner.json", {"id": "job-owner", "owner": "alice@example.com", "items": []})
    _write_json(
        root / "finals" / "fin-owner.json",
        {"id": "fin-owner", "owner": "alice@example.com", "article": {"title": "t"}},
    )
    _write(
        root / "feedback.jsonl",
        json.dumps({"id": "fb-owner", "rating": "up", "owner": "alice@example.com"}) + "\n",
    )

    tables, _ = migrate.collect(root)
    for table in ("sessions", "traces", "runs", "jobs", "finals", "feedback"):
        assert tables[table][0]["owner"] == "alice@example.com", table

    # 无 owner 字段的旧记录保持 None（无主历史数据）
    legacy = tmp_path / "legacy"
    _fixture_data(legacy)
    legacy_tables, _ = migrate.collect(legacy)
    assert legacy_tables["traces"][0]["owner"] is None
    assert legacy_tables["runs"][0]["owner"] is None
    assert legacy_tables["jobs"][0]["owner"] is None
    assert legacy_tables["feedback"][0]["owner"] is None


def test_write_rows_is_idempotent(tmp_path):
    data_root = tmp_path / "data"
    _fixture_data(data_root)
    tables, _ = migrate.collect(data_root)
    url = f"sqlite:///{(tmp_path / 'campus.db').resolve().as_posix()}"

    first = migrate.write_rows(tables, url)
    second = migrate.write_rows(tables, url)
    assert first == second
    assert first["sessions"] == 1 and first["drafts"] == 1 and first["session_drafts"] == 1

    with db.session_scope(url) as session:
        assert session.scalar(select(func.count()).select_from(models.ChatSession)) == 1
        assert session.scalar(select(func.count()).select_from(models.Draft)) == 1
        assert session.scalar(select(func.count()).select_from(models.SessionDraft)) == 1
        assert session.scalar(select(func.count()).select_from(models.Trace)) == 1
        assert session.scalar(select(func.count()).select_from(models.RunLog)) == 1
        assert session.scalar(select(func.count()).select_from(models.Job)) == 1
        assert session.scalar(select(func.count()).select_from(models.Final)) == 1
        assert session.scalar(select(func.count()).select_from(models.Feedback)) == 2

        trace = session.get(models.Trace, "tr-1")
        assert trace is not None and trace.step_count == 2 and trace.payload["topic"] == "毕业典礼"
        run = session.get(models.RunLog, "ma-1")
        assert run is not None and run.question == "问" and run.model == "mock"
        assert run.events[1]["type"] == "done"
        chat = session.get(models.ChatSession, "s-1")
        assert chat is not None and chat.brief == "简要"
        draft = session.get(models.Draft, ("abc123", "d-1"))
        assert draft is not None and draft.result == {"article": {"title": "开放日"}}


def test_cli_dry_run_does_not_create_database(tmp_path, capsys):
    data_root = tmp_path / "data"
    _fixture_data(data_root)
    db_path = tmp_path / "dry.db"
    url = f"sqlite:///{db_path.resolve().as_posix()}"

    rc = migrate.main(["--dry-run", "--data-dir", str(data_root), "--database-url", url])
    assert rc == 0
    assert not db_path.exists()
    out = capsys.readouterr().out
    assert "dry-run" in out
    assert "sessions" in out


def test_cli_writes_database(tmp_path, capsys):
    data_root = tmp_path / "data"
    _fixture_data(data_root)
    db_path = tmp_path / "real.db"
    url = f"sqlite:///{db_path.resolve().as_posix()}"

    rc = migrate.main(["--data-dir", str(data_root), "--database-url", url])
    assert rc == 0
    assert db_path.exists()
    with db.session_scope(url) as session:
        assert session.scalar(select(func.count()).select_from(models.Final)) == 1
    assert "feedback" in capsys.readouterr().out


def test_collect_jobs_merges_idem_file_and_session_draft_owner(tmp_path):
    root = tmp_path / "data"
    _write_json(
        root / "jobs" / "job-k.json",
        {"id": "job-k", "idempotencyKey": "k-1", "createdAt": "2026-12-01T00:00:00+00:00"},
    )
    _write_json(
        root / "jobs" / "idem" / "abc.json",
        {"key": "k-1", "jobId": "job-k", "fingerprint": "fp-123"},
    )
    _write_json(
        root / "drafts" / "s-draft.json",
        {
            "topic": "续稿",
            "style": "news",
            "platform": "xhs",
            "result": {"article": {"title": "标题"}},
            "owner": "Alice@Example.com",
            "savedAt": "2026-12-02T00:00:00+00:00",
        },
    )
    tables, _ = migrate.collect(root)
    job = tables["jobs"][0]
    assert job["idempotency_key"] == "k-1"
    assert job["idempotency_fingerprint"] == "fp-123"
    draft = tables["session_drafts"][0]
    assert draft["owner"] == "alice@example.com"
    assert draft["style"] == "news" and draft["platform"] == "xhs"


def test_collect_jobs_merges_idem_file_and_session_draft_owner(tmp_path):
    root = tmp_path / "data"
    _write_json(
        root / "jobs" / "job-k.json",
        {"id": "job-k", "idempotencyKey": "k-1", "createdAt": "2026-12-01T00:00:00+00:00"},
    )
    _write_json(
        root / "jobs" / "idem" / "abc.json",
        {"key": "k-1", "jobId": "job-k", "fingerprint": "fp-123"},
    )
    _write_json(
        root / "drafts" / "s-draft.json",
        {
            "topic": "续稿",
            "style": "news",
            "platform": "xhs",
            "result": {"article": {"title": "标题"}},
            "owner": "Alice@Example.com",
            "savedAt": "2026-12-02T00:00:00+00:00",
        },
    )
    tables, _ = migrate.collect(root)
    job = tables["jobs"][0]
    assert job["idempotency_key"] == "k-1"
    assert job["idempotency_fingerprint"] == "fp-123"
    draft = tables["session_drafts"][0]
    assert draft["owner"] == "alice@example.com"
    assert draft["style"] == "news" and draft["platform"] == "xhs"
