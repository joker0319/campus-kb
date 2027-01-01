"""维护域服务：保留策略查询、清理执行与数据库备份响应组装。"""

from __future__ import annotations

from typing import Any

from .. import backup as backup_store, retention
from ..schemas import (
    MaintenanceBackupRequest,
    MaintenanceBackupResponse,
    MaintenanceRunRequest,
    MaintenanceRunResponse,
)


def maintenance_policy() -> dict[str, Any]:
    """当前数据保留策略（traces/runs、jobs、audit、sessions、快照、日志与轮转配置）。"""
    return retention.policy()


def run_maintenance(
    req: MaintenanceRunRequest | None, actor: str
) -> MaintenanceRunResponse:
    """执行一次数据清理（dryRun 只统计不删除，targets 可指定子集）；参数非法抛 ValueError。"""
    dry_run = bool(req.dryRun) if req else False
    targets = req.targets if req else None
    report = retention.run_cleanup(targets=targets, dry_run=dry_run, actor=actor)
    return MaintenanceRunResponse(**report)


def backup_response(req: MaintenanceBackupRequest | None) -> MaintenanceBackupResponse:
    """立即生成一份数据库备份（默认保留最近 10 份普通快照）；失败抛 BackupError。"""
    info = backup_store.backup_database(
        label=req.label if req else "",
        keep=req.keep if req else backup_store.DEFAULT_KEEP,
    )
    raw_tables = info.get("tables")
    tables: dict[str, int] = {}
    if isinstance(raw_tables, dict):
        for key, value in raw_tables.items():
            tables[str(key)] = int(value)
    raw_pruned = info.get("pruned")
    pruned = [str(item) for item in raw_pruned] if isinstance(raw_pruned, list) else []
    return MaintenanceBackupResponse(
        path=str(info.get("path") or ""),
        backend=str(info.get("backend") or ""),
        bytes=int(info.get("bytes") or 0),
        createdAt=str(info.get("created_at") or ""),
        tables=tables,
        pruned=pruned,
    )
