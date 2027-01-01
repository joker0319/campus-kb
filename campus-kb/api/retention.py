"""数据保留与清理策略（T2.2 / T3.1）。

三件事：

1. **关系库保留期**：按时间清理过期的运行追踪与日志、审计记录、终态任务、会话与知识库快照：
   - `traces` / `runs`：`CAMPUS_RETENTION_TRACE_DAYS`，默认 90 天；
   - `jobs`：只清理终态（done / failed / dead）且超过 `CAMPUS_RETENTION_JOBS_DAYS`（默认 30 天）的记录，
     pending / running 永不清理；`kind=kb` 的运维记录同样适用；
   - `audit`：`CAMPUS_RETENTION_AUDIT_DAYS`，默认 365 天；
   - `sessions`（T3.1 会话 TTL）：清理超过 `CAMPUS_RETENTION_SESSION_DAYS`（默认 180 天）未更新的会话，
     连同其 `session_drafts` 跨轮草稿一并删除；
   - 知识库快照：只保留最近 `CAMPUS_RETENTION_SNAPSHOTS`（默认 20）份，至少保留 1 份。
   任一保留天数设为 0 表示该目标不自动清理。
2. **日志轮转**：`api/telemetry.py` 在设置 `CAMPUS_LOG_FILE` 时挂 `RotatingFileHandler`
   （单文件上限 `CAMPUS_LOG_MAX_BYTES` 默认 10 MB，保留 `CAMPUS_LOG_BACKUPS` 默认 5 份）；
   这里的 `prune_logs()` 再按 `CAMPUS_RETENTION_LOG_DAYS`（默认 30 天）清掉超期的轮转文件，
   当前正在写的日志文件不删。
3. **备份 cron**：定时任务示例见 `deploy/campus-maintenance.cron`（备份保留 14 份 + 每日清理），
   命令行入口为 `tools/retention.py`；管理端 `POST /api/admin/maintenance/run` 可手动触发（支持 dry-run）。

清理失败不会中断其它目标：每个目标独立执行，异常写入结果的 `error` 字段并记日志。
每次执行写一条 `retention.complete` 结构化日志。
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.engine import CursorResult

from . import db, kb as kb_store, models, telemetry

logger = logging.getLogger(__name__)

DEFAULT_TRACE_DAYS = 90
DEFAULT_JOB_DAYS = 30
DEFAULT_AUDIT_DAYS = 365
DEFAULT_SESSION_DAYS = 180
DEFAULT_SNAPSHOT_KEEP = 20
DEFAULT_LOG_DAYS = 30

TARGETS = ("traces", "runs", "jobs", "audit", "sessions", "snapshots", "logs")
_TERMINAL_JOB_STATUSES = ("done", "failed", "dead")


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    """读取整数环境变量；空值/非法值回落到默认值，低于下限取默认值。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if value < minimum:
        return default
    return value


def policy() -> dict[str, Any]:
    """当前生效的保留策略（每次读取环境变量，便于测试与运行期调整）。"""
    trace_days = _env_int("CAMPUS_RETENTION_TRACE_DAYS", DEFAULT_TRACE_DAYS)
    return {
        "traceDays": trace_days,
        "runDays": trace_days,
        "jobDays": _env_int("CAMPUS_RETENTION_JOBS_DAYS", DEFAULT_JOB_DAYS),
        "auditDays": _env_int("CAMPUS_RETENTION_AUDIT_DAYS", DEFAULT_AUDIT_DAYS),
        "sessionDays": _env_int("CAMPUS_RETENTION_SESSION_DAYS", DEFAULT_SESSION_DAYS),
        "snapshotKeep": _env_int("CAMPUS_RETENTION_SNAPSHOTS", DEFAULT_SNAPSHOT_KEEP, minimum=1),
        "logDays": _env_int("CAMPUS_RETENTION_LOG_DAYS", DEFAULT_LOG_DAYS),
        "logFile": os.environ.get("CAMPUS_LOG_FILE", "").strip(),
        "logMaxBytes": _env_int("CAMPUS_LOG_MAX_BYTES", 10_000_000, minimum=1024),
        "logBackups": _env_int("CAMPUS_LOG_BACKUPS", 5),
    }


def _now_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _cutoff(days: int, now: datetime) -> datetime:
    return now - timedelta(days=days)


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _delete_or_count(model: type[Any], condition: Any, *, dry_run: bool) -> int:
    """按条件删除并返回行数；dry_run 只统计不删除。"""
    with db.session_scope() as session:
        if dry_run:
            count = session.scalar(select(func.count()).select_from(model).where(condition))
            return int(count or 0)
        result = session.execute(delete(model).where(condition))
        return int(cast(CursorResult[Any], result).rowcount or 0)


def prune_traces(
    days: int | None = None, *, now: datetime | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """清理超过保留期的运行追踪（`Trace.at` 为毫秒时间戳；at=0 的历史记录不清理）。"""
    effective = policy()["traceDays"] if days is None else days
    at = _now_utc(now)
    if effective <= 0:
        return {"days": effective, "deleted": 0, "skipped": True}
    cutoff = _cutoff(effective, at)
    cutoff_ms = int(cutoff.timestamp() * 1000)
    condition = and_(models.Trace.at > 0, models.Trace.at < cutoff_ms)
    deleted = _delete_or_count(models.Trace, condition, dry_run=dry_run)
    return {
        "days": effective,
        "cutoff": _iso(cutoff),
        "deleted": deleted,
        "skipped": False,
    }


def prune_runs(
    days: int | None = None, *, now: datetime | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """清理超过保留期的多 Agent 运行日志（无 started_at 的旧记录按 updated_at 判断）。"""
    effective = policy()["runDays"] if days is None else days
    at = _now_utc(now)
    if effective <= 0:
        return {"days": effective, "deleted": 0, "skipped": True}
    cutoff = _cutoff(effective, at)
    cutoff_ms = int(cutoff.timestamp() * 1000)
    condition = or_(
        and_(models.RunLog.started_at > 0, models.RunLog.started_at < cutoff_ms),
        and_(models.RunLog.started_at <= 0, models.RunLog.updated_at < cutoff),
    )
    deleted = _delete_or_count(models.RunLog, condition, dry_run=dry_run)
    return {
        "days": effective,
        "cutoff": _iso(cutoff),
        "deleted": deleted,
        "skipped": False,
    }


def prune_jobs(
    days: int | None = None, *, now: datetime | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """只清理终态（done / failed / dead）且超期的任务；pending / running 永不清理。"""
    effective = policy()["jobDays"] if days is None else days
    at = _now_utc(now)
    if effective <= 0:
        return {"days": effective, "deleted": 0, "skipped": True}
    cutoff = _cutoff(effective, at)
    condition = and_(
        models.Job.status.in_(_TERMINAL_JOB_STATUSES),
        models.Job.updated_at < cutoff,
    )
    deleted = _delete_or_count(models.Job, condition, dry_run=dry_run)
    return {
        "days": effective,
        "cutoff": _iso(cutoff),
        "deleted": deleted,
        "skipped": False,
    }


def prune_audit(
    days: int | None = None, *, now: datetime | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """清理超过保留期的工具调用 / 审批审计记录。"""
    effective = policy()["auditDays"] if days is None else days
    at = _now_utc(now)
    if effective <= 0:
        return {"days": effective, "deleted": 0, "skipped": True}
    cutoff = _cutoff(effective, at)
    condition = models.AuditRecord.at < cutoff
    deleted = _delete_or_count(models.AuditRecord, condition, dry_run=dry_run)
    return {
        "days": effective,
        "cutoff": _iso(cutoff),
        "deleted": deleted,
        "skipped": False,
    }


def prune_sessions(
    days: int | None = None, *, now: datetime | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """清理超过保留期未更新的会话，并连带删除其跨轮草稿（按 `ChatSession.updated_at` 判断）。"""
    effective = policy()["sessionDays"] if days is None else days
    at = _now_utc(now)
    if effective <= 0:
        return {"days": effective, "deleted": 0, "skipped": True}
    cutoff = _cutoff(effective, at)
    stale_ids = select(models.ChatSession.id).where(models.ChatSession.updated_at < cutoff)
    draft_condition = models.SessionDraft.session_id.in_(stale_ids)
    session_condition = models.ChatSession.updated_at < cutoff
    with db.session_scope() as session:
        if dry_run:
            deleted = int(
                session.scalar(
                    select(func.count()).select_from(models.ChatSession).where(session_condition)
                )
                or 0
            )
            drafts_deleted = int(
                session.scalar(
                    select(func.count()).select_from(models.SessionDraft).where(draft_condition)
                )
                or 0
            )
        else:
            # 先删关联草稿再删会话，避免留下孤立草稿
            draft_result = session.execute(delete(models.SessionDraft).where(draft_condition))
            drafts_deleted = int(cast(CursorResult[Any], draft_result).rowcount or 0)
            result = session.execute(delete(models.ChatSession).where(session_condition))
            deleted = int(cast(CursorResult[Any], result).rowcount or 0)
    return {
        "days": effective,
        "cutoff": _iso(cutoff),
        "deleted": deleted,
        "draftsDeleted": drafts_deleted,
        "skipped": False,
    }


def prune_snapshots(
    keep: int | None = None, *, dry_run: bool = False
) -> dict[str, Any]:
    """知识库快照只保留最近 `keep` 份（至少 1 份）；按快照名（含 UTC 时间）排序。"""
    effective = policy()["snapshotKeep"] if keep is None else max(1, keep)
    root = kb_store.snapshots_dir()
    if not root.is_dir():
        return {"keep": effective, "kept": 0, "removed": [], "freedBytes": 0}
    files = sorted(
        (p for p in root.glob("kb-*.zip") if p.is_file()),
        key=lambda p: p.name,
        reverse=True,
    )
    kept = files[:effective]
    stale = files[effective:]
    removed: list[str] = []
    freed = 0
    for path in stale:
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        if not dry_run:
            try:
                path.unlink()
            except OSError:
                logger.warning("删除旧知识库快照失败：%s", path, exc_info=True)
                continue
        removed.append(path.stem)
        freed += size
    return {
        "keep": effective,
        "kept": len(kept),
        "removed": removed,
        "freedBytes": freed,
    }


def prune_logs(
    days: int | None = None, *, now: datetime | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """清理超过保留期的轮转日志文件（正在写的 `CAMPUS_LOG_FILE` 本体永不删除）。"""
    effective = policy()["logDays"] if days is None else days
    log_file = os.environ.get("CAMPUS_LOG_FILE", "").strip()
    if not log_file:
        return {"enabled": False, "days": effective, "removed": [], "freedBytes": 0}
    if effective <= 0:
        return {"enabled": True, "days": effective, "removed": [], "freedBytes": 0, "skipped": True}
    path = Path(log_file).expanduser()
    directory = path.parent
    if not directory.is_dir():
        return {"enabled": True, "days": effective, "removed": [], "freedBytes": 0}
    at = _now_utc(now)
    cutoff = _cutoff(effective, at)
    prefix = path.name + "."
    removed: list[str] = []
    freed = 0
    for candidate in sorted(directory.iterdir()):
        if not candidate.is_file() or not candidate.name.startswith(prefix):
            continue
        try:
            mtime = datetime.fromtimestamp(candidate.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if mtime >= cutoff:
            continue
        size = candidate.stat().st_size
        if not dry_run:
            try:
                candidate.unlink()
            except OSError:
                logger.warning("删除旧日志文件失败：%s", candidate, exc_info=True)
                continue
        removed.append(candidate.name)
        freed += size
    return {
        "enabled": True,
        "days": effective,
        "cutoff": _iso(cutoff),
        "removed": removed,
        "freedBytes": freed,
    }


def _normalize_targets(targets: list[str] | tuple[str, ...] | None) -> list[str]:
    if targets is None:
        return list(TARGETS)
    chosen: list[str] = []
    for item in targets:
        name = str(item).strip().lower()
        if not name:
            continue
        if name not in TARGETS:
            raise ValueError(f"未知清理目标：{item}（可选：{', '.join(TARGETS)}）")
        if name not in chosen:
            chosen.append(name)
    if not chosen:
        raise ValueError("至少指定一个清理目标")
    return chosen


def _summary_count(result: dict[str, Any]) -> int:
    if "deleted" in result:
        return int(result.get("deleted") or 0)
    removed = result.get("removed")
    if isinstance(removed, list):
        return len(cast(list[Any], removed))
    return 0


def run_cleanup(
    targets: list[str] | None = None,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    actor: str = "",
) -> dict[str, Any]:
    """按策略执行清理，返回每个目标的处理结果与耗时；单个目标失败不影响其它目标。"""
    chosen = _normalize_targets(targets)
    at = _now_utc(now)
    started = time.perf_counter()
    results: dict[str, dict[str, Any]] = {}
    for name in chosen:
        try:
            if name == "traces":
                results[name] = prune_traces(now=at, dry_run=dry_run)
            elif name == "runs":
                results[name] = prune_runs(now=at, dry_run=dry_run)
            elif name == "jobs":
                results[name] = prune_jobs(now=at, dry_run=dry_run)
            elif name == "audit":
                results[name] = prune_audit(now=at, dry_run=dry_run)
            elif name == "sessions":
                results[name] = prune_sessions(now=at, dry_run=dry_run)
            elif name == "snapshots":
                results[name] = prune_snapshots(dry_run=dry_run)
            else:
                results[name] = prune_logs(now=at, dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001 - 单目标失败不阻断其它清理
            logger.exception("清理目标 %s 执行失败", name)
            results[name] = {"error": str(exc)}
    duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
    report: dict[str, Any] = {
        "startedAt": _iso(at),
        "durationMs": duration_ms,
        "dryRun": dry_run,
        "actor": actor,
        "policy": policy(),
        "results": results,
    }
    counts = {name: _summary_count(res) for name, res in results.items()}
    telemetry.log_event(
        logger,
        logging.INFO,
        "retention.complete",
        dryRun=dry_run,
        actor=actor,
        durationMs=duration_ms,
        targets=chosen,
        affected=counts,
    )
    return report
