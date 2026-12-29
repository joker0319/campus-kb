"""数据库备份与恢复（平台化 T0.3）。

- SQLite（默认）：备份用 `VACUUM INTO` 生成事务一致的完整副本（包含 WAL 里已提交的
  数据），默认落 `<data_dir>/backups/campus-<时间>[-<label>].db`；恢复前先校验备份
  （`PRAGMA integrity_check` + 模型表齐全），再把当前目标库自动留一份
  `…-pre-restore.db`，最后原子替换目标文件并清理 `-wal`/`-shm` 与缓存的 Engine。
- PostgreSQL：备份封装 `pg_dump --format=custom`，恢复封装
  `pg_restore --clean --if-exists`；本机没有对应可执行文件时给出明确报错。
- 快照保留：`backup_database(keep=N)` 默认只保留最近 10 份普通快照，`pre-restore`
  恢复前备份不参与清理。
- 恢复到临时实例：`restore_database(path, target_url="sqlite:////tmp/x.db")`
  只写临时文件，不改动当前库（演练/验收用）。
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

from . import db, models  # noqa: F401  models 把表注册到 Base.metadata
from .feedback import data_dir

SNAPSHOT_PREFIX = "campus-"
PRE_RESTORE_TAG = "pre-restore"
DEFAULT_KEEP = 10
POSTGRES_MAGIC = b"PGDMP"
_LABEL_RE = re.compile(r"[^0-9A-Za-z_\u4e00-\u9fff-]+")


class BackupError(RuntimeError):
    """备份/恢复过程中的可预期失败（文件缺失、校验不通过、命令缺失等）。"""


def backup_dir() -> Path:
    """备份目录：`CAMPUS_BACKUP_DIR` 优先，默认 `<data_dir>/backups`。"""
    override = os.environ.get("CAMPUS_BACKUP_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (data_dir() / "backups").resolve()


def _normalize_url(url: str | None) -> str:
    return url or db.database_url()


def _coerce_target(target_url: str | None) -> str | None:
    """`--to` 既可以是连接串，也可以直接给 SQLite 文件路径。"""
    if target_url and "://" not in target_url:
        path = Path(target_url).expanduser().resolve()
        return f"sqlite:///{path.as_posix()}"
    return target_url


def _backend(url: str) -> str:
    name = make_url(url).get_backend_name()
    if name == "sqlite":
        return "sqlite"
    if name in ("postgresql", "postgres"):
        return "postgresql"
    raise BackupError(f"不支持的数据库后端: {name}")


def _sqlite_path(url: str) -> Path:
    database = make_url(url).database
    if not database or database == ":memory:" or database.startswith("file::memory:"):
        raise BackupError("内存 SQLite 库无法备份或恢复，请使用文件库")
    path = Path(database).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def _pg_dsn(url: str) -> str:
    """SQLAlchemy 连接串转 libpq DSN（去掉 `+psycopg` 驱动后缀，保留密码）。"""
    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)


def _known_tables() -> set[str]:
    return set(db.Base.metadata.tables)


# 0001 初始 schema 的九张核心表：升级前（如 0001）的旧库备份也至少要有这些表；
# 之后新增的表（如 session_drafts）属于增量迁移，缺失时仍允许备份，恢复后再 alembic upgrade。
_LEGACY_CORE_TABLES = frozenset(
    {"users", "sessions", "drafts", "traces", "runs", "jobs", "finals", "feedback", "audit"}
)


# 0001 初始 schema 的九张核心表：升级前（如 0001）的旧库备份也至少要有这些表；
# 之后新增的表（如 session_drafts）属于增量迁移，缺失时仍允许备份，恢复后再 alembic upgrade。
_LEGACY_CORE_TABLES = frozenset(
    {"users", "sessions", "drafts", "traces", "runs", "jobs", "finals", "feedback", "audit"}
)


def _sanitize_label(label: str) -> str:
    cleaned = _LABEL_RE.sub("-", (label or "").strip()).strip("-")
    return cleaned[:40]


def _unique_path(directory: Path, stem: str, suffix: str) -> Path:
    candidate = directory / f"{stem}{suffix}"
    n = 2
    while candidate.exists():
        candidate = directory / f"{stem}-{n}{suffix}"
        n += 1
    return candidate


def _verify_sqlite_file(path: Path) -> dict[str, Any]:
    """校验一个 SQLite 文件：完整性检查、枚举各表行数、核对应用模型表齐全。"""
    errors: list[str] = []
    tables: dict[str, int] = {}
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            if not rows or rows[0][0] != "ok":
                errors.append("integrity_check 未通过: " + "; ".join(str(r[0]) for r in rows[:3]))
            names = [
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            for name in names:
                quoted = name.replace('"', '""')
                tables[name] = int(conn.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()[0])
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        errors.append(f"不是有效的 SQLite 数据库: {exc}")
        tables = {}
    required = _LEGACY_CORE_TABLES & _known_tables()
    missing = sorted(required - set(tables))
    if not errors and missing:
        errors.append("缺少表: " + ", ".join(missing))
    return {"ok": not errors, "tables": tables, "errors": errors}


def _verify_postgres_dump(path: Path) -> dict[str, Any]:
    errors: list[str] = []
    try:
        header = path.read_bytes()[: len(POSTGRES_MAGIC)]
    except OSError as exc:
        header = b""
        errors.append(f"无法读取文件: {exc}")
    if not errors and header != POSTGRES_MAGIC:
        errors.append("不是有效的 PostgreSQL 自定义格式备份（缺少 PGDMP 文件头）")
    if not errors and path.stat().st_size == 0:
        errors.append("备份文件为空")
    pg_restore = shutil.which("pg_restore")
    if not errors and pg_restore:
        proc = subprocess.run([pg_restore, "--list", str(path)], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            errors.append(f"pg_restore --list 失败: {proc.stderr.strip() or proc.stdout.strip()}")
    return {"ok": not errors, "tables": {}, "errors": errors}


def verify_backup(path: str | Path) -> dict[str, Any]:
    """校验备份文件是否完整可用；不抛异常，失败原因放在 `errors`。"""
    p = Path(path).expanduser()
    if not p.is_file():
        return {
            "ok": False,
            "path": str(p),
            "backend": None,
            "bytes": 0,
            "tables": {},
            "errors": [f"文件不存在: {p}"],
        }
    if p.suffix.lower() == ".dump":
        check = _verify_postgres_dump(p)
        backend = "postgresql"
    else:
        check = _verify_sqlite_file(p)
        backend = "sqlite"
    return {
        "ok": check["ok"],
        "path": str(p),
        "backend": backend,
        "bytes": p.stat().st_size,
        "tables": check["tables"],
        "errors": check["errors"],
    }


def _snapshot_name(label: str, ts: str) -> str:
    stem = f"{SNAPSHOT_PREFIX}{ts}"
    if label:
        stem = f"{stem}-{label}"
    return stem


def _backup_sqlite(url: str, directory: Path, label: str, ts: str) -> Path:
    source = _sqlite_path(url)
    if not source.is_file():
        raise BackupError(f"数据库文件不存在: {source}")
    directory.mkdir(parents=True, exist_ok=True)
    final = _unique_path(directory, _snapshot_name(label, ts), ".db")
    tmp = directory / f".{final.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        src = sqlite3.connect(str(source))
        try:
            src.execute("VACUUM INTO ?", (str(tmp),))
        finally:
            src.close()
        check = _verify_sqlite_file(tmp)
        if not check["ok"]:
            raise BackupError("备份快照校验失败: " + "; ".join(check["errors"]))
        os.replace(tmp, final)
    finally:
        if tmp.exists():
            tmp.unlink()
    return final


def _backup_postgres(url: str, directory: Path, label: str, ts: str) -> Path:
    pg_dump = shutil.which("pg_dump")
    if not pg_dump:
        raise BackupError("未找到 pg_dump，请安装 PostgreSQL 客户端后再备份")
    directory.mkdir(parents=True, exist_ok=True)
    final = _unique_path(directory, _snapshot_name(label, ts), ".dump")
    tmp = directory / f".{final.name}.{uuid.uuid4().hex[:8]}.tmp"
    cmd = [pg_dump, "--dbname", _pg_dsn(url), "--format=custom", "--no-owner", "--file", str(tmp)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise BackupError(f"pg_dump 失败: {proc.stderr.strip() or proc.stdout.strip()}")
        os.replace(tmp, final)
    finally:
        if tmp.exists():
            tmp.unlink()
    return final


def backup_database(
    url: str | None = None,
    out_dir: str | Path | None = None,
    label: str = "",
    keep: int = DEFAULT_KEEP,
) -> dict[str, Any]:
    """生成一份备份快照并返回摘要；`keep>0` 时顺带清理超出保留数的旧快照。"""
    target_url = _normalize_url(url)
    backend = _backend(target_url)
    directory = Path(out_dir).expanduser().resolve() if out_dir else backup_dir()
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_label = _sanitize_label(label)
    if backend == "sqlite":
        path = _backup_sqlite(target_url, directory, safe_label, ts)
    else:
        path = _backup_postgres(target_url, directory, safe_label, ts)
    report = verify_backup(path)
    if not report["ok"]:
        raise BackupError("备份校验失败: " + "; ".join(report["errors"]))
    pruned = prune_backups(directory, keep) if keep and keep > 0 else []
    return {
        "path": str(path),
        "backend": backend,
        "bytes": path.stat().st_size,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tables": report.get("tables", {}),
        "pruned": [str(p) for p in pruned],
    }


def prune_backups(directory: str | Path, keep: int) -> list[Path]:
    """只保留最近 `keep` 份普通快照；`pre-restore` 备份不参与清理。"""
    d = Path(directory)
    if keep <= 0 or not d.is_dir():
        return []
    candidates = [
        p
        for p in d.iterdir()
        if p.is_file()
        and p.name.startswith(SNAPSHOT_PREFIX)
        and p.suffix.lower() in (".db", ".dump")
        and PRE_RESTORE_TAG not in p.stem
    ]
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.name))
    removed: list[Path] = []
    for p in candidates[: max(0, len(candidates) - keep)]:
        p.unlink()
        removed.append(p)
    return removed


def list_backups(out_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """列出备份目录里的快照（新→旧），区分普通快照与恢复前自动备份。"""
    directory = Path(out_dir).expanduser().resolve() if out_dir else backup_dir()
    if not directory.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for p in directory.iterdir():
        if not p.is_file() or not p.name.startswith(SNAPSHOT_PREFIX):
            continue
        if p.suffix.lower() not in (".db", ".dump"):
            continue
        stat = p.stat()
        items.append(
            {
                "path": str(p),
                "name": p.name,
                "bytes": stat.st_size,
                "mtime": stat.st_mtime,
                "created_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec="seconds"),
                "kind": "pre-restore" if PRE_RESTORE_TAG in p.stem else "snapshot",
            }
        )
    items.sort(key=lambda x: (x["mtime"], x["name"]), reverse=True)
    return items


def _pre_restore_backup(target_url: str, directory: Path, warnings: list[str]) -> str | None:
    """恢复前给当前库留一份快照；当前库本身已损坏时跳过并记警告，不阻塞恢复。"""
    try:
        info = backup_database(target_url, out_dir=directory, label=PRE_RESTORE_TAG, keep=0)
    except (BackupError, sqlite3.Error, OSError) as exc:
        warnings.append(f"恢复前备份当前库失败，已跳过: {exc}")
        return None
    return str(info["path"])


def _restore_sqlite(
    backup: Path,
    target_url: str,
    directory: Path,
    pre_backup: bool,
) -> dict[str, Any]:
    target = _sqlite_path(target_url)
    pre_path: str | None = None
    warnings: list[str] = []
    if target.exists():
        if pre_backup:
            pre_path = _pre_restore_backup(target_url, directory, warnings)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".restore-{target.name}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            shutil.copy2(backup, tmp)
            check = _verify_sqlite_file(tmp)
            if not check["ok"]:
                raise BackupError("复制后的快照校验失败: " + "; ".join(check["errors"]))
            db.dispose_engines()
            for suffix in ("-wal", "-shm"):
                side = Path(f"{target}{suffix}")
                if side.exists():
                    side.unlink()
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                tmp.unlink()
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup, target)
    db.dispose_engines()
    return {"restored_to": str(target), "pre_backup": pre_path, "warnings": warnings}


def _restore_postgres(backup: Path, target_url: str, directory: Path, pre_backup: bool) -> dict[str, Any]:
    pg_restore = shutil.which("pg_restore")
    if not pg_restore:
        raise BackupError("未找到 pg_restore，请安装 PostgreSQL 客户端后再恢复")
    pre_path: str | None = None
    warnings: list[str] = []
    if pre_backup:
        pre_path = _pre_restore_backup(target_url, directory, warnings)
    cmd = [
        pg_restore,
        "--clean",
        "--if-exists",
        "--no-owner",
        "--dbname",
        _pg_dsn(target_url),
        str(backup),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise BackupError(f"pg_restore 失败: {proc.stderr.strip() or proc.stdout.strip()}")
    return {
        "restored_to": make_url(target_url).render_as_string(hide_password=True),
        "pre_backup": pre_path,
        "warnings": warnings,
    }


def restore_database(
    backup_path: str | Path,
    target_url: str | None = None,
    pre_backup: bool = True,
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """从备份恢复数据库。`target_url` 可指向临时实例做演练，默认当前库。"""
    backup = Path(backup_path).expanduser().resolve()
    report = verify_backup(backup)
    if not report["ok"]:
        raise BackupError("备份校验失败: " + "; ".join(report["errors"]))
    url = _normalize_url(_coerce_target(target_url))
    backend = _backend(url)
    if (report["backend"] == "sqlite") != (backend == "sqlite"):
        raise BackupError("备份类型与目标数据库类型不匹配")
    directory = Path(out_dir).expanduser().resolve() if out_dir else backup_dir()
    if backend == "sqlite":
        detail = _restore_sqlite(backup, url, directory, pre_backup)
    else:
        detail = _restore_postgres(backup, url, directory, pre_backup)
    return {
        **detail,
        "backend": backend,
        "tables": report["tables"],
        "source": str(backup),
    }
