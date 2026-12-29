#!/usr/bin/env python3
"""数据库备份 / 恢复命令行（T0.3）。

在 campus-kb/ 下运行：
  uv run python tools/backup_db.py backup                  # 备份当前库到 <data_dir>/backups/
  uv run python tools/backup_db.py backup --label nightly --keep 7
  uv run python tools/backup_db.py list                    # 列出备份快照
  uv run python tools/backup_db.py verify <FILE>           # 校验备份完整性
  uv run python tools/backup_db.py restore <FILE>          # 恢复当前库（先自动留一份 pre-restore）
  uv run python tools/backup_db.py restore <FILE> --to sqlite:////tmp/rehearsal.db  # 恢复到临时实例

SQLite 用 `VACUUM INTO` 做一致性快照；PostgreSQL（CAMPUS_DATABASE_URL=postgresql+psycopg://...）
分别封装 `pg_dump --format=custom` 与 `pg_restore --clean --if-exists`。
定时快照交给系统计划任务，例如 cron：
  0 3 * * * cd /srv/campus-kb/campus-kb && uv run python tools/backup_db.py backup --keep 14 >> /var/log/campus-backup.log 2>&1
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from api import backup  # noqa: E402


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def _print_tables(tables: dict[str, int]) -> None:
    if not tables:
        return
    parts = [f"{name} {count}" for name, count in tables.items()]
    print("  表: " + " / ".join(parts))


def _cmd_backup(args: argparse.Namespace) -> int:
    try:
        info = backup.backup_database(
            url=args.database_url or None,
            out_dir=args.out or None,
            label=args.label,
            keep=args.keep,
        )
    except backup.BackupError as exc:
        print(f"备份失败: {exc}", file=sys.stderr)
        return 1
    print(f"备份完成: {info['path']} ({_human_size(info['bytes'])})")
    _print_tables(info["tables"])
    if info["pruned"]:
        print(f"已清理旧快照 {len(info['pruned'])} 个")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    items = backup.list_backups(args.out or None)
    if not items:
        print("没有备份快照")
        return 0
    for it in items:
        local = it["created_at"]
        print(f"{local}  {_human_size(it['bytes']):>10}  {it['kind']:<11}  {it['name']}")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    report = backup.verify_backup(args.file)
    status = "通过" if report["ok"] else "失败"
    print(f"校验{status}: {report['path']}")
    if report["backend"]:
        print(f"  类型: {report['backend']}  大小: {_human_size(report['bytes'])}")
    _print_tables(report["tables"])
    for err in report["errors"]:
        print(f"  错误: {err}", file=sys.stderr)
    return 0 if report["ok"] else 1


def _cmd_restore(args: argparse.Namespace) -> int:
    try:
        info = backup.restore_database(
            args.file,
            target_url=args.to or args.database_url or None,
            pre_backup=not args.no_pre_backup,
            out_dir=args.out or None,
        )
    except backup.BackupError as exc:
        print(f"恢复失败: {exc}", file=sys.stderr)
        return 1
    print(f"恢复完成: {info['source']} -> {info['restored_to']}")
    if info.get("pre_backup"):
        print(f"恢复前已自动备份当前库: {info['pre_backup']}")
    for warning in info.get("warnings", []):
        print(f"警告: {warning}", file=sys.stderr)
    _print_tables(info["tables"])
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="关系数据库备份 / 恢复（SQLite 与 PostgreSQL）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_backup = sub.add_parser("backup", help="生成一份备份快照")
    p_backup.add_argument("--out", default="", help="备份目录，默认 CAMPUS_BACKUP_DIR 或 <data_dir>/backups")
    p_backup.add_argument("--label", default="", help="快照标签，写进文件名（如 nightly / pre-release）")
    p_backup.add_argument("--keep", type=int, default=backup.DEFAULT_KEEP, help="保留最近多少份普通快照（0 不清理）")
    p_backup.add_argument("--database-url", default="", help="数据库连接串，默认 CAMPUS_DATABASE_URL 或 SQLite")
    p_backup.set_defaults(func=_cmd_backup)

    p_list = sub.add_parser("list", help="列出备份快照")
    p_list.add_argument("--out", default="", help="备份目录，默认 CAMPUS_BACKUP_DIR 或 <data_dir>/backups")
    p_list.set_defaults(func=_cmd_list)

    p_verify = sub.add_parser("verify", help="校验备份文件")
    p_verify.add_argument("file", help="备份文件路径")
    p_verify.set_defaults(func=_cmd_verify)

    p_restore = sub.add_parser("restore", help="从备份恢复（默认当前库）")
    p_restore.add_argument("file", help="备份文件路径")
    p_restore.add_argument("--to", default="", help="恢复到哪个实例：连接串或 SQLite 文件路径（演练用临时库）")
    p_restore.add_argument("--no-pre-backup", action="store_true", help="恢复前不自动备份当前库")
    p_restore.add_argument("--out", default="", help="恢复前自动备份的存放目录，默认备份目录")
    p_restore.add_argument("--database-url", default="", help="当前库连接串，默认 CAMPUS_DATABASE_URL 或 SQLite")
    p_restore.set_defaults(func=_cmd_restore)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
