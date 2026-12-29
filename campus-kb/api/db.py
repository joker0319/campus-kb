"""关系数据库底座（SQLAlchemy 2.x）：默认 SQLite 单文件，生产可切 PostgreSQL。

- 连接串：环境变量 `CAMPUS_DATABASE_URL`；未配置时落 `<data_dir>/campus.db`
  （`data_dir()` 跟随 `CAMPUS_DATA_DIR`，默认 `campus-kb/data`）。
- 方言：SQLite（默认，单机/开发）与 `postgresql+psycopg://...`（生产可选，
  需安装可选依赖 `uv sync --extra postgres`）；表定义只用通用类型，两端一致。
- 建表：应用启动时 `init_db()` 对空库自动建表；需要版本管理时用仓库根目录的
  `alembic upgrade head`（两者表结构由 `tests/test_db.py` 校验一致）。
- 会话：请求/脚本里用 `session_scope()`，正常退出提交、异常回滚。
- SQLite 连接参数：`check_same_thread=False`（FastAPI 线程池复用）、WAL、
  `busy_timeout=5000`、`foreign_keys=ON`。
"""

from __future__ import annotations

import importlib
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .feedback import data_dir

DEFAULT_DB_FILENAME = "campus.db"
SQLITE_URL_PREFIX = "sqlite:///"


class Base(DeclarativeBase):
    """所有 ORM 表的公共基类；`api.models` 里的表在导入时注册到 metadata。"""


_lock = threading.Lock()
_engines: dict[str, Engine] = {}
_sessionmakers: dict[str, sessionmaker[Session]] = {}


def database_url() -> str:
    """当前生效的连接串：优先 `CAMPUS_DATABASE_URL`，否则 SQLite 文件。"""
    override = os.environ.get("CAMPUS_DATABASE_URL", "").strip()
    if override:
        return override
    path = (data_dir() / DEFAULT_DB_FILENAME).resolve()
    return f"{SQLITE_URL_PREFIX}{path.as_posix()}"


def _register_models() -> None:
    """导入 ORM 模型模块，让所有表注册到 `Base.metadata`（延迟导入避免循环）。"""
    importlib.import_module(f"{__package__}.models")


def _is_memory_sqlite(database: str | None) -> bool:
    return not database or database == ":memory:" or database.startswith("file::memory:")


def _build_engine(url: str) -> Engine:
    parsed = make_url(url)
    backend = parsed.get_backend_name()
    if backend == "sqlite":
        database = parsed.database
        if not _is_memory_sqlite(database):
            assert database is not None
            Path(database).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        is_memory = _is_memory_sqlite(database)
        engine = create_engine(url, connect_args={"check_same_thread": False})

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
            cursor = dbapi_conn.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                if not is_memory:
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA busy_timeout=5000")
            finally:
                cursor.close()

        return engine
    if backend in ("postgresql", "postgres"):
        return create_engine(url, pool_pre_ping=True)
    return create_engine(url)


def get_engine(url: str | None = None) -> Engine:
    """按连接串缓存 Engine；测试里改环境变量后自动得到新实例。"""
    target = url or database_url()
    with _lock:
        engine = _engines.get(target)
        if engine is None:
            engine = _build_engine(target)
            _engines[target] = engine
        return engine


def get_sessionmaker(url: str | None = None) -> sessionmaker[Session]:
    """按连接串缓存 Session 工厂。"""
    target = url or database_url()
    engine = get_engine(target)
    with _lock:
        factory = _sessionmakers.get(target)
        if factory is None:
            factory = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
            _sessionmakers[target] = factory
        return factory


@contextmanager
def session_scope(url: str | None = None) -> Iterator[Session]:
    """一段事务：正常退出提交，抛异常回滚，最后一定关闭会话。"""
    session = get_sessionmaker(url)()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def init_db(url: str | None = None) -> None:
    """空库自动建表（幂等）；已有表不会改动。"""
    _register_models()
    Base.metadata.create_all(bind=get_engine(url))


def dispose_engines() -> None:
    """释放并清空缓存的 Engine（测试/重配连接串时用）。"""
    with _lock:
        for engine in _engines.values():
            engine.dispose()
        _engines.clear()
        _sessionmakers.clear()
