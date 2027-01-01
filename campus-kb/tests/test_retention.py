"""数据保留与清理（T2.2）测试。

覆盖：保留策略环境变量、traces/runs/jobs/audit/sessions 按保留期清理与 dry-run、
知识库快照裁剪、轮转日志清理、文件日志按大小轮转、清理编排与单目标容错、
管理员维护接口（策略 / 清理 / 备份 / 鉴权）与命令行入口。
"""

from __future__ import annotations

import importlib.util
import json
import logging
import logging.handlers
import os
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi.testclient import TestClient

from api import auth, backup, db, models, retention, telemetry
from api.main import app

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    data = tmp_path / "data"
    data.mkdir()
    corpus = tmp_path / "text"
    corpus.mkdir()
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(data))
    monkeypatch.setenv("CAMPUS_DATABASE_URL", f"sqlite:///{(tmp_path / 'retention.db').as_posix()}")
    monkeypatch.setenv("CAMPUS_CORPUS_DIR", str(corpus))
    monkeypatch.setenv("CAMPUS_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setenv("CAMPUS_EMBEDDING", "off")
    monkeypatch.setenv("CAMPUS_AUTH_DEV", "1")
    monkeypatch.setenv("CAMPUS_AUTH_SECRET", "test-secret-retention")
    for name in (
        "CAMPUS_ADMIN_EMAILS",
        "CAMPUS_RETENTION_TRACE_DAYS",
        "CAMPUS_RETENTION_JOBS_DAYS",
        "CAMPUS_RETENTION_AUDIT_DAYS",
        "CAMPUS_RETENTION_SESSION_DAYS",
        "CAMPUS_RETENTION_SNAPSHOTS",
        "CAMPUS_RETENTION_LOG_DAYS",
        "CAMPUS_LOG_FILE",
        "CAMPUS_LOG_MAX_BYTES",
        "CAMPUS_LOG_BACKUPS",
        "CAMPUS_LOG_FORMAT",
        "CAMPUS_LOG_LEVEL",
    ):
        monkeypatch.delenv(name, raising=False)
    auth.clear_codes()
    db.init_db()
    yield
    auth.clear_codes()


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _trace_ids() -> set[str]:
    with db.session_scope() as session:
        return {row.run_id for row in session.query(models.Trace).all()}


def _run_ids() -> set[str]:
    with db.session_scope() as session:
        return {row.run_id for row in session.query(models.RunLog).all()}


def _job_ids() -> set[str]:
    with db.session_scope() as session:
        return {row.id for row in session.query(models.Job).all()}


def _audit_ids() -> set[str]:
    with db.session_scope() as session:
        return {row.id for row in session.query(models.AuditRecord).all()}


def _session_ids() -> set[str]:
    with db.session_scope() as session:
        return {row.id for row in session.query(models.ChatSession).all()}


def _session_draft_ids() -> set[str]:
    with db.session_scope() as session:
        return {row.session_id for row in session.query(models.SessionDraft).all()}


def _login(client: TestClient, email: str) -> str:
    auth.clear_codes()
    code = client.post("/api/auth/code", json={"email": email}).json()["dev_code"]
    resp = client.post("/api/auth/verify", json={"email": email, "code": code})
    assert resp.status_code == 200
    return str(resp.json()["token"])


def _seed_old_rows() -> None:
    old = NOW - timedelta(days=400)
    recent = NOW - timedelta(days=5)
    old_ms, recent_ms = _ms(old), _ms(recent)
    with db.session_scope() as session:
        session.add_all(
            [
                models.Trace(run_id="tr-old", at=old_ms, payload={"runId": "tr-old"}),
                models.Trace(run_id="tr-new", at=recent_ms, payload={"runId": "tr-new"}),
                models.Trace(run_id="tr-zero", at=0, payload={"runId": "tr-zero"}),
                models.RunLog(
                    run_id="run-old",
                    started_at=old_ms,
                    updated_at=old,
                    meta={"runId": "run-old"},
                    events=[],
                ),
                models.RunLog(
                    run_id="run-new",
                    started_at=recent_ms,
                    updated_at=recent,
                    meta={"runId": "run-new"},
                    events=[],
                ),
                models.RunLog(
                    run_id="run-legacy",
                    started_at=0,
                    updated_at=old,
                    meta={"runId": "run-legacy"},
                    events=[],
                ),
                models.Job(id="job-done-old", status="done", updated_at=old, payload={}),
                models.Job(id="job-failed-old", status="failed", updated_at=old, payload={}),
                models.Job(id="job-dead-old", status="dead", updated_at=old, payload={}),
                models.Job(id="job-pending-old", status="pending", updated_at=old, payload={}),
                models.Job(id="job-running-old", status="running", updated_at=old, payload={}),
                models.Job(id="job-done-new", status="done", updated_at=recent, payload={}),
                models.AuditRecord(id="aud-old", at=old, action="tool.call"),
                models.AuditRecord(id="aud-new", at=recent, action="tool.call"),
                models.ChatSession(
                    id="sess-old",
                    owner="a@campus.local",
                    title="旧会话",
                    turns=[{"role": "user", "content": "旧问题"}],
                    brief="摘要",
                    updated_at=old,
                ),
                models.ChatSession(
                    id="sess-new",
                    owner="a@campus.local",
                    title="新会话",
                    turns=[{"role": "user", "content": "新问题"}],
                    brief="摘要",
                    updated_at=recent,
                ),
                models.SessionDraft(
                    session_id="sess-old", owner="a@campus.local", result={"topic": "旧"}
                ),
                models.SessionDraft(
                    session_id="sess-new", owner="a@campus.local", result={"topic": "新"}
                ),
            ]
        )


# ---------------------------------------------------------------- 策略


def test_policy_defaults_and_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = retention.policy()
    assert policy["traceDays"] == 90
    assert policy["runDays"] == 90
    assert policy["jobDays"] == 30
    assert policy["auditDays"] == 365
    assert policy["sessionDays"] == 180
    assert policy["snapshotKeep"] == 20
    assert policy["logDays"] == 30
    assert policy["logFile"] == ""
    assert policy["logMaxBytes"] == 10_000_000
    assert policy["logBackups"] == 5

    monkeypatch.setenv("CAMPUS_RETENTION_TRACE_DAYS", "7")
    monkeypatch.setenv("CAMPUS_RETENTION_JOBS_DAYS", "15")
    monkeypatch.setenv("CAMPUS_RETENTION_AUDIT_DAYS", "180")
    monkeypatch.setenv("CAMPUS_RETENTION_SESSION_DAYS", "30")
    monkeypatch.setenv("CAMPUS_RETENTION_SNAPSHOTS", "30")
    monkeypatch.setenv("CAMPUS_RETENTION_LOG_DAYS", "10")
    monkeypatch.setenv("CAMPUS_LOG_FILE", "/tmp/campus-test.log")
    monkeypatch.setenv("CAMPUS_LOG_MAX_BYTES", "2048")
    monkeypatch.setenv("CAMPUS_LOG_BACKUPS", "3")
    custom = retention.policy()
    assert custom["traceDays"] == 7 and custom["runDays"] == 7
    assert custom["jobDays"] == 15 and custom["auditDays"] == 180
    assert custom["sessionDays"] == 30
    assert custom["snapshotKeep"] == 30 and custom["logDays"] == 10
    assert custom["logFile"] == "/tmp/campus-test.log"
    assert custom["logMaxBytes"] == 2048 and custom["logBackups"] == 3

    # 非法值 / 低于下限回落默认；0 对天数有效（表示不清理）
    monkeypatch.setenv("CAMPUS_RETENTION_AUDIT_DAYS", "abc")
    monkeypatch.setenv("CAMPUS_RETENTION_SESSION_DAYS", "bad")
    monkeypatch.setenv("CAMPUS_RETENTION_SNAPSHOTS", "0")
    monkeypatch.setenv("CAMPUS_RETENTION_JOBS_DAYS", "-3")
    monkeypatch.setenv("CAMPUS_RETENTION_TRACE_DAYS", "0")
    monkeypatch.setenv("CAMPUS_LOG_MAX_BYTES", "10")
    monkeypatch.setenv("CAMPUS_LOG_BACKUPS", "bad")
    fallback = retention.policy()
    assert fallback["auditDays"] == 365
    assert fallback["sessionDays"] == 180
    assert fallback["snapshotKeep"] == 20
    assert fallback["jobDays"] == 30
    assert fallback["traceDays"] == 0
    assert fallback["logMaxBytes"] == 10_000_000
    assert fallback["logBackups"] == 5


# ---------------------------------------------------------------- 关系库清理


def test_prune_traces_and_runs_respect_retention() -> None:
    _seed_old_rows()

    dry = retention.prune_traces(now=NOW, dry_run=True)
    assert dry["deleted"] == 1 and dry["skipped"] is False
    assert _trace_ids() == {"tr-old", "tr-new", "tr-zero"}

    done = retention.prune_traces(now=NOW)
    assert done["deleted"] == 1
    assert _trace_ids() == {"tr-new", "tr-zero"}

    dry_runs = retention.prune_runs(now=NOW, dry_run=True)
    assert dry_runs["deleted"] == 2
    runs = retention.prune_runs(now=NOW)
    assert runs["deleted"] == 2
    assert _run_ids() == {"run-new"}

    # 0 天 = 不清理；自定义天数覆盖策略
    assert retention.prune_traces(0, now=NOW)["skipped"] is True
    assert retention.prune_runs(days=200, now=NOW)["deleted"] == 0
    # 保留期缩短到 1 天：5 天前的记录被清理，at=0 的历史记录始终保留
    assert retention.prune_traces(days=1, now=NOW)["deleted"] == 1
    assert _trace_ids() == {"tr-zero"}


def test_prune_jobs_only_terminal_and_expired() -> None:
    _seed_old_rows()
    dry = retention.prune_jobs(now=NOW, dry_run=True)
    assert dry["deleted"] == 3
    assert len(_job_ids()) == 6

    result = retention.prune_jobs(now=NOW)
    assert result["deleted"] == 3
    assert _job_ids() == {"job-pending-old", "job-running-old", "job-done-new"}
    assert retention.prune_jobs(0, now=NOW)["skipped"] is True


def test_prune_audit() -> None:
    _seed_old_rows()
    dry = retention.prune_audit(now=NOW, dry_run=True)
    assert dry["deleted"] == 1
    assert _audit_ids() == {"aud-old", "aud-new"}

    result = retention.prune_audit(now=NOW)
    assert result["deleted"] == 1
    assert _audit_ids() == {"aud-new"}
    assert retention.prune_audit(days=0, now=NOW)["skipped"] is True
    assert retention.prune_audit(days=365, now=NOW)["deleted"] == 0


def test_prune_sessions_removes_drafts(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_old_rows()
    dry = retention.prune_sessions(now=NOW, dry_run=True)
    assert dry["days"] == 180 and dry["skipped"] is False
    assert dry["deleted"] == 1 and dry["draftsDeleted"] == 1
    assert _session_ids() == {"sess-old", "sess-new"}
    assert _session_draft_ids() == {"sess-old", "sess-new"}

    result = retention.prune_sessions(now=NOW)
    assert result["deleted"] == 1 and result["draftsDeleted"] == 1
    assert _session_ids() == {"sess-new"}
    assert _session_draft_ids() == {"sess-new"}

    # 0 天 = 不清理；自定义天数 / 环境变量覆盖生效
    assert retention.prune_sessions(0, now=NOW)["skipped"] is True
    assert retention.prune_sessions(days=365, now=NOW)["deleted"] == 0
    monkeypatch.setenv("CAMPUS_RETENTION_SESSION_DAYS", "1")
    assert retention.policy()["sessionDays"] == 1
    assert retention.prune_sessions(now=NOW)["deleted"] == 1
    assert _session_ids() == set()


# ---------------------------------------------------------------- 快照与日志


def test_prune_snapshots_keeps_newest() -> None:
    root = retention.kb_store.snapshots_dir()
    root.mkdir(parents=True, exist_ok=True)
    names = [f"kb-2026120{i}T000000-aaaaa{i}.zip" for i in range(1, 6)]
    for name in names:
        (root / name).write_bytes(b"x" * 10)
    (root / "notes.txt").write_text("keep me", encoding="utf-8")

    dry = retention.prune_snapshots(keep=2, dry_run=True)
    assert dry["kept"] == 2
    assert len(dry["removed"]) == 3
    assert dry["freedBytes"] > 0
    assert len(list(root.glob("kb-*.zip"))) == 5

    result = retention.prune_snapshots(keep=2)
    assert result["kept"] == 2
    assert set(result["removed"]) == {Path(n).stem for n in names[:3]}
    remaining = sorted(p.name for p in root.glob("kb-*.zip"))
    assert remaining == names[-2:]
    assert (root / "notes.txt").exists()

    # 至少保留 1 份
    assert retention.prune_snapshots(keep=0)["kept"] == 1
    assert len(list(root.glob("kb-*.zip"))) == 1


def test_prune_snapshots_missing_directory() -> None:
    assert retention.prune_snapshots() == {"keep": 20, "kept": 0, "removed": [], "freedBytes": 0}


def test_prune_logs_removes_old_rotated_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert retention.prune_logs()["enabled"] is False

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    active = log_dir / "campus.log"
    rotated_old = log_dir / "campus.log.1"
    rotated_new = log_dir / "campus.log.2"
    unrelated = log_dir / "other.log"
    for path in (active, rotated_old, rotated_new, unrelated):
        path.write_text("log line\n", encoding="utf-8")
    old_epoch = (NOW - timedelta(days=30)).timestamp()
    for path in (active, rotated_old, unrelated):
        os.utime(path, (old_epoch, old_epoch))
    monkeypatch.setenv("CAMPUS_LOG_FILE", str(active))

    dry = retention.prune_logs(days=7, now=NOW, dry_run=True)
    assert dry["removed"] == ["campus.log.1"]
    assert rotated_old.exists()

    result = retention.prune_logs(days=7, now=NOW)
    assert result["removed"] == ["campus.log.1"]
    assert result["freedBytes"] == len("log line\n")
    assert active.exists() and rotated_new.exists() and unrelated.exists()
    assert not rotated_old.exists()

    # 0 天关闭清理；目录不存在时不报错
    monkeypatch.setenv("CAMPUS_LOG_FILE", str(log_dir / "missing" / "campus.log"))
    assert retention.prune_logs(days=7, now=NOW)["removed"] == []
    monkeypatch.setenv("CAMPUS_LOG_FILE", str(active))
    skipped = retention.prune_logs(days=0, now=NOW)
    assert skipped["skipped"] is True and skipped["removed"] == []


def test_configure_logging_rotates_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    log_path = tmp_path / "logs" / "campus.log"
    try:
        root.handlers = [
            h
            for h in root.handlers
            if not (
                getattr(h, "_campus_structured", False)
                or getattr(h, "_campus_structured_file", False)
            )
        ]
        monkeypatch.setenv("CAMPUS_LOG_FILE", str(log_path))
        monkeypatch.setenv("CAMPUS_LOG_MAX_BYTES", "1024")
        monkeypatch.setenv("CAMPUS_LOG_BACKUPS", "2")
        telemetry.configure_logging(fmt="json", level="INFO")
        file_handlers = [h for h in root.handlers if getattr(h, "_campus_structured_file", False)]
        assert len(file_handlers) == 1
        assert isinstance(file_handlers[0], logging.handlers.RotatingFileHandler)

        # 幂等：重复调用不重复挂载
        telemetry.configure_logging(fmt="json", level="INFO")
        assert len([h for h in root.handlers if getattr(h, "_campus_structured_file", False)]) == 1

        log = logging.getLogger("api.test_rotation")
        for index in range(80):
            log.info("rotation line %d %s", index, "x" * 120)
        for handler in root.handlers:
            handler.flush()
        assert log_path.exists() and log_path.stat().st_size > 0
        files = list(log_path.parent.glob("campus.log*"))
        assert len(files) >= 3  # 当前文件 + 轮转文件
        assert len(files) <= 3  # max backups=2 => 最多 1 + 2

        # 清空 CAMPUS_LOG_FILE 后再次配置应移除文件 handler
        monkeypatch.delenv("CAMPUS_LOG_FILE")
        telemetry.configure_logging(fmt="json", level="INFO")
        assert not any(getattr(h, "_campus_structured_file", False) for h in root.handlers)
    finally:
        for handler in list(root.handlers):
            if getattr(handler, "_campus_structured_file", False):
                root.removeHandler(handler)
                handler.close()
        root.handlers = original_handlers
        root.setLevel(original_level)


# ---------------------------------------------------------------- 编排


def test_run_cleanup_all_targets_and_logs_event(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _seed_old_rows()
    snap_dir = retention.kb_store.snapshots_dir()
    snap_dir.mkdir(parents=True, exist_ok=True)
    for i in range(24):
        (snap_dir / f"kb-202612{i:02d}T000000-aaaaa{i}.zip").write_bytes(b"zip")

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    active = log_dir / "campus.log"
    active.write_text("line\n", encoding="utf-8")
    rotated = log_dir / "campus.log.1"
    rotated.write_text("old\n", encoding="utf-8")
    old_epoch = (NOW - timedelta(days=40)).timestamp()
    os.utime(rotated, (old_epoch, old_epoch))
    monkeypatch.setenv("CAMPUS_LOG_FILE", str(active))

    with caplog.at_level(logging.INFO, logger="api.retention"):
        dry = retention.run_cleanup(now=NOW, dry_run=True, actor="tester")
    assert dry["dryRun"] is True and dry["actor"] == "tester"
    assert dry["durationMs"] >= 0 and dry["startedAt"].startswith("2027-01-01T12:00:00")
    assert set(dry["results"]) == set(retention.TARGETS)
    assert dry["results"]["traces"]["deleted"] == 1
    assert dry["results"]["runs"]["deleted"] == 2
    assert dry["results"]["jobs"]["deleted"] == 3
    assert dry["results"]["audit"]["deleted"] == 1
    assert dry["results"]["sessions"]["deleted"] == 1
    assert dry["results"]["sessions"]["draftsDeleted"] == 1
    assert len(dry["results"]["snapshots"]["removed"]) == 4
    assert dry["results"]["logs"]["removed"] == ["campus.log.1"]
    assert _trace_ids() == {"tr-old", "tr-new", "tr-zero"}
    assert len(list(snap_dir.glob("kb-*.zip"))) == 24
    assert rotated.exists()

    report = retention.run_cleanup(now=NOW, actor="tester")
    assert report["results"]["traces"]["deleted"] == 1
    assert report["results"]["sessions"]["deleted"] == 1
    assert _session_ids() == {"sess-new"}
    assert _session_draft_ids() == {"sess-new"}
    assert report["results"]["snapshots"]["kept"] == 20
    assert len(list(snap_dir.glob("kb-*.zip"))) == 20
    assert not rotated.exists()
    assert any(
        getattr(record, "event", "") == "retention.complete" for record in caplog.records
    )


def test_run_cleanup_subset_validation_and_error_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="未知清理目标"):
        retention.run_cleanup(["unknown"])
    with pytest.raises(ValueError, match="至少指定一个"):
        retention.run_cleanup(["", "  "])

    def _boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("db locked")

    monkeypatch.setattr(retention, "prune_jobs", _boom)
    report = retention.run_cleanup(["jobs", "audit"], now=NOW)
    assert report["results"]["jobs"]["error"] == "db locked"
    assert "deleted" in report["results"]["audit"]
    assert set(report["results"]) == {"jobs", "audit"}


# ---------------------------------------------------------------- 管理接口


def test_admin_maintenance_endpoints(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = TestClient(app)
    assert client.get("/api/admin/maintenance/policy").status_code == 401

    editor_token = _login(client, "editor@campus.local")
    editor_headers = {"Authorization": f"Bearer {editor_token}"}
    assert client.get("/api/admin/maintenance/policy", headers=editor_headers).status_code == 403

    monkeypatch.setenv("CAMPUS_ADMIN_EMAILS", "admin@campus.local")
    admin_token = _login(client, "admin@campus.local")
    headers = {"Authorization": f"Bearer {admin_token}"}

    policy = client.get("/api/admin/maintenance/policy", headers=headers)
    assert policy.status_code == 200
    assert policy.json()["traceDays"] == 90
    assert policy.json()["sessionDays"] == 180

    _seed_old_rows()

    dry = client.post(
        "/api/admin/maintenance/run", json={"dryRun": True}, headers=headers
    )
    assert dry.status_code == 200
    body = dry.json()
    assert body["dryRun"] is True and body["actor"] == "admin@campus.local"
    assert body["results"]["traces"]["deleted"] == 1
    assert _trace_ids() == {"tr-old", "tr-new", "tr-zero"}

    subset = client.post(
        "/api/admin/maintenance/run",
        json={"targets": ["audit"], "dryRun": False},
        headers=headers,
    )
    assert subset.status_code == 200
    assert list(subset.json()["results"]) == ["audit"]
    assert _audit_ids() == {"aud-new"}

    bad = client.post(
        "/api/admin/maintenance/run", json={"targets": ["nope"]}, headers=headers
    )
    assert bad.status_code == 400

    backup_resp = client.post(
        "/api/admin/maintenance/backup",
        json={"label": "manual", "keep": 2},
        headers=headers,
    )
    assert backup_resp.status_code == 200, backup_resp.text
    info = backup_resp.json()
    assert info["backend"] == "sqlite"
    assert info["path"].endswith(".db") and Path(info["path"]).is_file()
    assert "users" in info["tables"]

    def _fail_backup(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise backup.BackupError("pg_dump 不可用")

    monkeypatch.setattr("api.backup.backup_database", _fail_backup)
    failed = client.post("/api/admin/maintenance/backup", json={}, headers=headers)
    assert failed.status_code == 500
    assert "pg_dump 不可用" in failed.json()["detail"]


# ---------------------------------------------------------------- 命令行


def _load_cli() -> ModuleType:
    path = Path(__file__).resolve().parent.parent / "tools" / "retention.py"
    spec = importlib.util.spec_from_file_location("retention_cli", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_policy_and_run(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli = _load_cli()
    _seed_old_rows()
    log_path = tmp_path / "cli.log"
    monkeypatch.setenv("CAMPUS_LOG_FILE", str(log_path))

    assert cli.main(["policy", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["traceDays"] == 90

    assert cli.main(["policy", "--trace-days", "7"]) == 0
    assert "traces / runs 保留天数: 7" in capsys.readouterr().out

    assert cli.main(["policy", "--session-days", "60"]) == 0
    assert "会话（含跨轮草稿）保留天数: 60" in capsys.readouterr().out

    assert cli.main(["run", "--dry-run", "--only", "traces,runs"]) == 0
    out = capsys.readouterr().out
    assert "预演" in out and "traces" in out and "runs" in out
    assert _trace_ids() == {"tr-old", "tr-new", "tr-zero"}

    assert cli.main(["run", "--only", "traces", "--json", "--actor", "cli-test"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["actor"] == "cli-test"
    assert payload["results"]["traces"]["deleted"] == 1

    assert cli.main(["run", "--only", "unknown"]) == 2
    assert "未知清理目标" in capsys.readouterr().err
