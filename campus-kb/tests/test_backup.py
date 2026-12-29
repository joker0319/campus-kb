"""数据库备份恢复测试：SQLite round-trip、恢复到临时实例、坏文件校验、快照保留、PostgreSQL 命令封装与 CLI。"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from api import backup, db, models
from tools import backup_db


def _url(tmp_path: Path, name: str = "campus.db") -> str:
    return f"sqlite:///{(tmp_path / name).resolve().as_posix()}"


def _seed(url: str) -> None:
    db.init_db(url)
    with db.session_scope(url) as session:
        session.add(models.User(email="alice@campus.local", role="editor"))
        session.add(
            models.ChatSession(
                id="s-1",
                turns=[{"role": "user", "content": "你好"}],
                brief="",
            )
        )


def _emails(url: str) -> list[str]:
    with db.session_scope(url) as session:
        return list(session.scalars(select(models.User.email).order_by(models.User.email)))


@pytest.fixture(autouse=True)
def _clean_engines():
    yield
    db.dispose_engines()


def test_backup_sqlite_creates_verified_snapshot(tmp_path):
    url = _url(tmp_path)
    _seed(url)
    out = tmp_path / "backups"
    info = backup.backup_database(url, out_dir=out)

    path = Path(info["path"])
    assert path.is_file() and path.parent == out
    assert path.name.startswith("campus-") and path.suffix == ".db"
    assert info["backend"] == "sqlite"
    assert info["tables"]["users"] == 1
    assert info["tables"]["sessions"] == 1
    assert info["pruned"] == []

    report = backup.verify_backup(path)
    assert report["ok"] is True
    assert report["backend"] == "sqlite"
    assert report["tables"]["users"] == 1

    # 快照是同目录原子落盘，不应留下临时文件
    assert [p.name for p in out.iterdir() if p.name.startswith(".")] == []


def test_backup_restore_roundtrip(tmp_path):
    url = _url(tmp_path)
    _seed(url)
    out = tmp_path / "backups"
    info = backup.backup_database(url, out_dir=out)

    # 备份后改动：加人、删会话、改角色
    with db.session_scope(url) as session:
        session.add(models.User(email="bob@campus.local", role="viewer"))
        session.get(models.ChatSession, "s-1")
        for obj in list(session.scalars(select(models.ChatSession))):
            session.delete(obj)
        alice = session.get(models.User, "alice@campus.local")
        assert alice is not None
        alice.role = "admin"
    assert _emails(url) == ["alice@campus.local", "bob@campus.local"]

    restored = backup.restore_database(info["path"], target_url=url, out_dir=out)
    assert _emails(url) == ["alice@campus.local"]
    with db.session_scope(url) as session:
        alice = session.get(models.User, "alice@campus.local")
        assert alice is not None and alice.role == "editor"
        assert session.get(models.ChatSession, "s-1") is not None

    # 恢复前自动留了一份 pre-restore，里面是改动后的状态
    assert restored["pre_backup"] and Path(restored["pre_backup"]).is_file()
    assert backup.PRE_RESTORE_TAG in Path(restored["pre_backup"]).name
    pre_report = backup.verify_backup(restored["pre_backup"])
    assert pre_report["ok"] is True
    assert pre_report["tables"]["users"] == 2


def test_restore_to_temporary_instance_keeps_original_untouched(tmp_path):
    url = _url(tmp_path)
    _seed(url)
    info = backup.backup_database(url, out_dir=tmp_path / "backups")

    with db.session_scope(url) as session:
        for obj in list(session.scalars(select(models.User))):
            session.delete(obj)
    assert _emails(url) == []

    # 用纯文件路径指定临时实例
    rehearsal = tmp_path / "rehearsal.db"
    out = backup.restore_database(info["path"], target_url=str(rehearsal), pre_backup=False)
    assert out["restored_to"] == str(rehearsal.resolve())
    assert out["pre_backup"] is None
    assert _emails(_url(tmp_path, "rehearsal.db")) == ["alice@campus.local"]
    # 原库未被改动
    assert _emails(url) == []

    # 也支持 sqlite:// 连接串，且目标已存在时默认留 pre-restore
    other = tmp_path / "other.db"
    db.init_db(f"sqlite:///{other.as_posix()}")
    out2 = backup.restore_database(info["path"], target_url=f"sqlite:///{other.as_posix()}", out_dir=tmp_path / "bk2")
    assert Path(out2["pre_backup"]).is_file()
    assert _emails(f"sqlite:///{other.as_posix()}") == ["alice@campus.local"]


def test_verify_and_restore_reject_corrupt_or_foreign_file(tmp_path):
    url = _url(tmp_path)
    _seed(url)

    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not a sqlite database at all")
    report = backup.verify_backup(garbage)
    assert report["ok"] is False
    assert report["errors"]

    with pytest.raises(backup.BackupError, match="校验失败"):
        backup.restore_database(garbage, target_url=url)
    # 失败的恢复不能动到原库
    assert _emails(url) == ["alice@campus.local"]

    # 空 SQLite（缺应用表）也不被当成有效备份
    empty = tmp_path / "empty.db"
    import sqlite3

    conn = sqlite3.connect(empty)
    conn.execute("CREATE TABLE t (x INT)")
    conn.commit()
    conn.close()
    empty_report = backup.verify_backup(empty)
    assert empty_report["ok"] is False
    assert any("缺少表" in e for e in empty_report["errors"])

    missing = backup.verify_backup(tmp_path / "nope.db")
    assert missing["ok"] is False and "文件不存在" in missing["errors"][0]


def test_restore_recovers_from_corrupt_current_db(tmp_path):
    """当前库已损坏时 pre-restore 备份跳过并警告，恢复仍能成功。"""
    url = _url(tmp_path)
    _seed(url)
    info = backup.backup_database(url, out_dir=tmp_path / "backups")

    db_path = Path(url.removeprefix("sqlite:///"))
    db_path.write_bytes(b"corrupted beyond repair")
    for suffix in ("-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)

    restored = backup.restore_database(info["path"], target_url=url, out_dir=tmp_path / "backups")
    assert restored["pre_backup"] is None
    assert restored["warnings"] and "跳过" in restored["warnings"][0]
    assert _emails(url) == ["alice@campus.local"]


def test_restore_cleans_wal_and_refreshes_cached_engine(tmp_path):
    url = _url(tmp_path)
    _seed(url)
    info = backup.backup_database(url, out_dir=tmp_path / "backups")

    # 备份后再写一笔（WAL 模式），并让 engine 缓存连上旧库
    with db.session_scope(url) as session:
        session.add(models.User(email="bob@campus.local", role="viewer"))
    assert _emails(url) == ["alice@campus.local", "bob@campus.local"]

    backup.restore_database(info["path"], target_url=url, pre_backup=False)
    # 恢复后旧的 -wal/-shm 已被清掉（读数据前检查，避免新连接重建 sidecar）
    sidecars = [Path(f"{url.removeprefix('sqlite:///')}{s}") for s in ("-wal", "-shm")]
    assert all(not p.exists() or p.stat().st_size == 0 for p in sidecars)
    # 复用同一 url 的缓存 engine 也必须读到恢复后的数据
    assert _emails(url) == ["alice@campus.local"]


def test_prune_keeps_latest_snapshots_and_protects_pre_restore(tmp_path):
    out = tmp_path / "bk"
    out.mkdir()
    names = [
        "campus-20260101-000001.db",
        "campus-20260102-000001.db",
        "campus-20260103-000001.db",
        "campus-20260104-000001.db",
        "campus-20260105-000001-pre-restore.db",
        "unrelated.db",
    ]
    for i, name in enumerate(names):
        p = out / name
        p.write_bytes(b"x")
        os.utime(p, (1_700_000_000 + i * 10, 1_700_000_000 + i * 10))

    removed = backup.prune_backups(out, keep=2)
    assert sorted(p.name for p in removed) == ["campus-20260101-000001.db", "campus-20260102-000001.db"]
    left = {p.name for p in out.iterdir()}
    assert "campus-20260103-000001.db" in left and "campus-20260104-000001.db" in left
    assert "campus-20260105-000001-pre-restore.db" in left
    assert "unrelated.db" in left
    assert backup.prune_backups(out, keep=0) == []

    listed = backup.list_backups(out)
    kinds = {it["name"]: it["kind"] for it in listed}
    assert kinds["campus-20260104-000001.db"] == "snapshot"
    assert kinds["campus-20260105-000001-pre-restore.db"] == "pre-restore"
    assert "unrelated.db" not in kinds
    # 新→旧排序
    assert [it["name"] for it in listed][0] == "campus-20260105-000001-pre-restore.db"


def test_backup_keep_prunes_old_snapshots(tmp_path):
    url = _url(tmp_path)
    _seed(url)
    out = tmp_path / "backups"
    for _ in range(4):
        backup.backup_database(url, out_dir=out, keep=2)
    snapshots = [p for p in out.iterdir() if p.name.startswith("campus-") and backup.PRE_RESTORE_TAG not in p.stem]
    assert len(snapshots) == 2


def test_backup_rejects_missing_file_and_memory_db(tmp_path):
    with pytest.raises(backup.BackupError, match="数据库文件不存在"):
        backup.backup_database(_url(tmp_path, "absent.db"), out_dir=tmp_path / "bk")
    with pytest.raises(backup.BackupError, match="内存 SQLite"):
        backup.backup_database("sqlite://", out_dir=tmp_path / "bk")
    with pytest.raises(backup.BackupError, match="不支持"):
        backup.backup_database("mysql://u:p@h/db", out_dir=tmp_path / "bk")


def test_postgres_backup_and_restore_wrap_pg_tools(tmp_path, monkeypatch):
    pg_url = "postgresql+psycopg://user:secret@db.example:5432/campus"
    calls: list[list[str]] = []

    def fake_which(name: str) -> str | None:
        return {"pg_dump": "/usr/bin/pg_dump", "pg_restore": "/usr/bin/pg_restore"}.get(name)

    def fake_run(cmd, capture_output=True, text=True, check=False):
        calls.append(list(cmd))
        if cmd[0].endswith("pg_dump"):
            target = Path(cmd[cmd.index("--file") + 1])
            target.write_bytes(b"PGDMP-fake-dump")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(backup.shutil, "which", fake_which)
    monkeypatch.setattr(backup.subprocess, "run", fake_run)

    info = backup.backup_database(pg_url, out_dir=tmp_path / "bk")
    dump = Path(info["path"])
    assert dump.suffix == ".dump" and dump.read_bytes().startswith(b"PGDMP")
    dump_cmd = calls[0]
    assert dump_cmd[0] == "/usr/bin/pg_dump"
    assert "--format=custom" in dump_cmd
    dsn = dump_cmd[dump_cmd.index("--dbname") + 1]
    assert dsn == "postgresql://user:secret@db.example:5432/campus"
    assert "+psycopg" not in dsn

    # 校验走 pg_restore --list
    report = backup.verify_backup(dump)
    assert report["ok"] is True and report["backend"] == "postgresql"
    assert any("--list" in c for c in calls[1:])

    calls.clear()
    restored = backup.restore_database(dump, target_url=pg_url, pre_backup=False, out_dir=tmp_path / "bk")
    # restore 内部会先 verify（pg_restore --list），再执行恢复
    restore_cmd = next(c for c in calls if "--clean" in c)
    assert restore_cmd[0] == "/usr/bin/pg_restore"
    assert "--clean" in restore_cmd and "--if-exists" in restore_cmd and "--no-owner" in restore_cmd
    assert restore_cmd[-1] == str(dump.resolve())
    assert restored["backend"] == "postgresql"
    assert "secret" not in restored["restored_to"]

    # 工具缺失时给出明确报错
    monkeypatch.setattr(backup.shutil, "which", lambda name: None)
    with pytest.raises(backup.BackupError, match="未找到 pg_dump"):
        backup.backup_database(pg_url, out_dir=tmp_path / "bk")
    with pytest.raises(backup.BackupError, match="未找到 pg_restore"):
        backup.restore_database(dump, target_url=pg_url, pre_backup=False)


def test_postgres_dump_header_check_rejects_fake_dump(tmp_path):
    fake = tmp_path / "campus-fake.dump"
    fake.write_bytes(b"NOTPGDMP")
    report = backup.verify_backup(fake)
    assert report["ok"] is False
    assert any("PGDMP" in e for e in report["errors"])
    with pytest.raises(backup.BackupError, match="校验失败"):
        backup.restore_database(fake, target_url="sqlite:///x.db")


def test_cli_backup_list_verify_restore(tmp_path, capsys, monkeypatch):
    url = _url(tmp_path)
    _seed(url)
    bk_dir = tmp_path / "cli-backups"
    monkeypatch.setenv("CAMPUS_DATABASE_URL", url)
    monkeypatch.setenv("CAMPUS_BACKUP_DIR", str(bk_dir))

    assert backup_db.main(["backup", "--label", "nightly", "--keep", "5"]) == 0
    assert "备份完成" in capsys.readouterr().out
    snapshots = list(bk_dir.glob("campus-*-nightly.db"))
    assert len(snapshots) == 1
    snapshot = snapshots[0]

    assert backup_db.main(["list"]) == 0
    out = capsys.readouterr().out
    assert snapshot.name in out and "snapshot" in out

    assert backup_db.main(["verify", str(snapshot)]) == 0
    assert "校验通过" in capsys.readouterr().out

    # 改库后恢复到临时实例，原库不受影响
    with db.session_scope(url) as session:
        for obj in list(session.scalars(select(models.User))):
            session.delete(obj)
    rehearsal = tmp_path / "cli-rehearsal.db"
    assert backup_db.main(["restore", str(snapshot), "--to", str(rehearsal)]) == 0
    assert "恢复完成" in capsys.readouterr().out
    assert _emails(url) == []
    assert _emails(_url(tmp_path, "cli-rehearsal.db")) == ["alice@campus.local"]

    # 恢复到当前库（自动留 pre-restore）
    assert backup_db.main(["restore", str(snapshot)]) == 0
    assert "pre-restore" in capsys.readouterr().out
    assert _emails(url) == ["alice@campus.local"]

    # 失败路径返回非 0 并写 stderr
    assert backup_db.main(["verify", str(tmp_path / "missing.db")]) == 1
    captured = capsys.readouterr()
    assert "校验失败" in captured.out + captured.err
    assert backup_db.main(["backup", "--database-url", "sqlite://"]) == 1
    assert "备份失败" in capsys.readouterr().err


def test_backup_accepts_legacy_0001_schema(tmp_path):
    """只有 0001 九表的旧库也能备份（新增表由迁移补），避免升级前无法留底。"""
    from alembic import command
    from alembic.config import Config

    root = Path(__file__).resolve().parent.parent
    url = _url(tmp_path, "legacy.db")
    cfg = Config()
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0001_initial")
    db.dispose_engines()
    with db.get_engine(url).begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO users (email, role, created_at) "
            "VALUES ('legacy@campus.local', 'editor', '2026-01-01 00:00:00')"
        )
    info = backup.backup_database(url, out_dir=tmp_path / "backups")
    assert info["tables"]["users"] == 1
    assert "session_drafts" not in info["tables"]
    db.dispose_engines()
