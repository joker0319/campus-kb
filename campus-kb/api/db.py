"""关系数据库底座（SQLAlchemy 2.x）：默认 SQLite 单文件，生产可切 PostgreSQL。

- 连接串：环境变量 `CAMPUS_DATABASE_URL`；未配置时落 `<data_dir>/campus.db`
  （`data_dir()` 跟随 `CAMPUS_DATA_DIR`，默认 `campus-kb/data`）。
- 方言：SQLite（默认，单机/开发）与 `postgresql+psycopg://...`（生产可选，
  需安装可选依赖 `uv sync --extra postgres`）；表定义只用通用类型，两端一致。
- 建表：应用启动时 `init_db()` 对空库自动建表；需要版本管理时用仓库根目录的
  `alembic upgrade head`（两者表结构由 `tests/test_db.py` 校验一致）。
  业务模块调用 `session_scope()` 时也会按连接串懒执行一次 `init_db`，
  避免工具/脚本/测试未显式建表时报错。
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
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

KB = Path(__file__).resolve().parent.parent
DEFAULT_DB_FILENAME = "campus.db"
SQLITE_URL_PREFIX = "sqlite:///"


def data_dir() -> Path:
    """数据根目录：`CAMPUS_DATA_DIR` 优先，默认 `<KB>/data`。"""
    override = os.environ.get("CAMPUS_DATA_DIR")
    return Path(override) if override else KB / "data"


def normalize_owner(value: Any) -> str | None:
    """归属邮箱归一（去空白 + 小写）；空/非字符串视为无主（None）。"""
    if not isinstance(value, str):
        return None
    clean = value.strip().lower()
    return clean or None


def parse_datetime(value: Any) -> datetime | None:
    """宽松解析 ISO 时间串/naive 时间；失败返回 None。统一为 UTC aware。"""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def iso_utc(value: datetime | None) -> str:
    """datetime → ISO 字符串；SQLite 读出的 naive 时间按 UTC 处理。"""
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


class Base(DeclarativeBase):
    """所有 ORM 表的公共基类；`api.models` 里的表在导入时注册到 metadata。"""


_lock = threading.Lock()
_engines: dict[str, Engine] = {}
_sessionmakers: dict[str, sessionmaker[Session]] = {}
_initialized: set[str] = set()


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


@lru_cache(maxsize=1)
def _head_revision() -> str | None:
    """Alembic 最新 revision（用于空库建表后写入 alembic_version，后续可正常 upgrade）。"""
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        cfg = Config()
        cfg.set_main_option("script_location", str(KB / "alembic"))
        return ScriptDirectory.from_config(cfg).get_current_head()
    except Exception:
        return None


def _schema_complete(engine: Engine) -> bool:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    for name, table in Base.metadata.tables.items():
        if name not in tables:
            return False
        existing = {col["name"] for col in inspector.get_columns(name)}
        if not {col.name for col in table.columns} <= existing:
            return False
    return True


def init_db(url: str | None = None) -> None:
    """空库自动建表并写入 Alembic 版本；已是最新结构则跳过；旧结构提示先迁移。"""
    target = url or database_url()
    _register_models()
    engine = get_engine(target)
    tables = set(inspect(engine).get_table_names()) - {"alembic_version"}
    if not tables:
        Base.metadata.create_all(bind=engine)
        head = _head_revision()
        if head:
            with engine.begin() as conn:
                conn.exec_driver_sql(
                    "CREATE TABLE IF NOT EXISTS alembic_version "
                    "(version_num VARCHAR(32) NOT NULL, "
                    "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"
                )
                conn.exec_driver_sql("DELETE FROM alembic_version")
                conn.exec_driver_sql(
                    "INSERT INTO alembic_version (version_num) VALUES (?)", (head,)
                )
    elif not _schema_complete(engine):
        raise RuntimeError(
            "数据库结构落后于当前版本，请先在 campus-kb/ 下执行 `alembic upgrade head` 再启动"
        )
    with _lock:
        _initialized.add(target)


def ensure_schema(url: str | None = None) -> str:
    """确保当前连接串的库已建表（每连接串只跑一次 create_all）。"""
    target = url or database_url()
    with _lock:
        ready = target in _initialized
    if not ready:
        init_db(target)
    return target


@contextmanager
def session_scope(url: str | None = None) -> Iterator[Session]:
    """一段事务：正常退出提交，抛异常回滚，最后一定关闭会话。"""
    target = ensure_schema(url)
    session = get_sessionmaker(target)()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def dispose_engines() -> None:
    """释放并清空缓存的 Engine（测试/重配连接串/恢复备份时用）。"""
    with _lock:
        for engine in _engines.values():
            engine.dispose()
        _engines.clear()
        _sessionmakers.clear()
        _initialized.clear()
