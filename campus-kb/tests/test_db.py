"""关系库底座测试：默认连接串、空库建表、事务回滚、迁移与模型一致。"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from api import db, models

KB_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TABLES = {
    "users",
    "sessions",
    "drafts",
    "traces",
    "runs",
    "jobs",
    "finals",
    "feedback",
    "audit",
}


def _sqlite_url(tmp_path: Path, name: str = "test.db") -> str:
    return f"sqlite:///{(tmp_path / name).resolve().as_posix()}"


def test_database_url_defaults_to_sqlite_in_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CAMPUS_DATABASE_URL", raising=False)
    url = db.database_url()
    assert url.startswith("sqlite:///")
    assert make_url(url).database == str((tmp_path / "campus.db").resolve())
    assert db.get_engine().dialect.name == "sqlite"
    db.dispose_engines()


def test_database_url_honours_env_override(monkeypatch):
    monkeypatch.setenv("CAMPUS_DATABASE_URL", "postgresql+psycopg://u:p@db.example/campus")
    assert db.database_url() == "postgresql+psycopg://u:p@db.example/campus"


def test_init_db_creates_all_tables_on_empty_file(tmp_path):
    url = _sqlite_url(tmp_path, "nested/fresh.db")
    db.init_db(url)
    engine = db.get_engine(url)
    assert set(inspect(engine).get_table_names()) == EXPECTED_TABLES
    # 再执行一次保持幂等
    db.init_db(url)
    assert set(inspect(engine).get_table_names()) == EXPECTED_TABLES


def test_session_scope_commits_and_rolls_back(tmp_path):
    url = _sqlite_url(tmp_path, "roundtrip.db")
    db.init_db(url)
    with db.session_scope(url) as session:
        session.add(models.User(email="editor@campus.local", role="admin"))
        session.add(
            models.ChatSession(
                id="s-1",
                turns=[{"role": "user", "content": "你好"}],
                brief="摘要",
            )
        )

    with db.session_scope(url) as session:
        user = session.get(models.User, "editor@campus.local")
        chat = session.get(models.ChatSession, "s-1")
        assert user is not None and user.role == "admin"
        assert chat is not None
        assert chat.turns == [{"role": "user", "content": "你好"}]
        assert chat.brief == "摘要"

    with pytest.raises(RuntimeError):
        with db.session_scope(url) as session:
            session.add(models.User(email="rollback@campus.local"))
            raise RuntimeError("boom")

    with db.session_scope(url) as session:
        assert session.get(models.User, "rollback@campus.local") is None
        assert len(session.scalars(select(models.User)).all()) == 1


def test_session_scope_rolls_back_on_integrity_error(tmp_path):
    url = _sqlite_url(tmp_path, "integrity.db")
    db.init_db(url)
    with db.session_scope(url) as session:
        session.add(models.User(email="dup@campus.local"))

    with pytest.raises(IntegrityError):
        with db.session_scope(url) as session:
            session.add(models.User(email="dup@campus.local"))
            session.flush()

    with db.session_scope(url) as session:
        assert len(session.scalars(select(models.User)).all()) == 1


def test_alembic_migration_matches_models(tmp_path):
    url = _sqlite_url(tmp_path, "migrated.db")
    cfg = Config()
    cfg.set_main_option("script_location", str(KB_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "head")
    engine = db.get_engine(url)
    inspector = inspect(engine)

    migrated = {t for t in inspector.get_table_names() if t != "alembic_version"}
    assert migrated == EXPECTED_TABLES
    assert migrated == set(db.Base.metadata.tables)

    for name, table in db.Base.metadata.tables.items():
        assert {c["name"] for c in inspector.get_columns(name)} == {c.name for c in table.columns}
        assert {i["name"] for i in inspector.get_indexes(name)} == {
            i.name for i in table.indexes if i.name
        }

    command.downgrade(cfg, "base")
    remaining = set(inspect(engine).get_table_names())
    assert remaining <= {"alembic_version"}
    db.dispose_engines()
