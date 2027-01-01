#!/usr/bin/env python3
"""数据保留与清理命令行（T2.2）。

在 campus-kb/ 下运行：
  uv run python tools/retention.py policy                 # 查看当前保留策略
  uv run python tools/retention.py run --dry-run          # 只统计将清理多少，不删除
  uv run python tools/retention.py run                    # 按策略清理全部目标
  uv run python tools/retention.py run --only traces,runs,snapshots
  uv run python tools/retention.py run --trace-days 180 --snapshots 30

默认策略见 `api/retention.py`；`--trace-days` 等参数只影响本次执行。
定时任务示例见 `deploy/campus-maintenance.cron`（数据库备份 + 每日清理）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from api import retention  # noqa: E402


ENV_OVERRIDES = (
    ("trace_days", "CAMPUS_RETENTION_TRACE_DAYS"),
    ("job_days", "CAMPUS_RETENTION_JOBS_DAYS"),
    ("audit_days", "CAMPUS_RETENTION_AUDIT_DAYS"),
    ("session_days", "CAMPUS_RETENTION_SESSION_DAYS"),
    ("snapshots", "CAMPUS_RETENTION_SNAPSHOTS"),
    ("log_days", "CAMPUS_RETENTION_LOG_DAYS"),
)


def _apply_overrides(args: argparse.Namespace) -> None:
    for attr, env_name in ENV_OVERRIDES:
        value = getattr(args, attr, None)
        if value is not None:
            os.environ[env_name] = str(value)


def _print_policy(policy: dict[str, object]) -> None:
    print("当前保留策略：")
    print(f"  traces / runs 保留天数: {policy.get('traceDays')}")
    print(f"  jobs 终态记录保留天数: {policy.get('jobDays')}")
    print(f"  audit 审计记录保留天数: {policy.get('auditDays')}")
    print(f"  会话（含跨轮草稿）保留天数: {policy.get('sessionDays')}")
    print(f"  知识库快照保留份数: {policy.get('snapshotKeep')}")
    print(f"  轮转日志保留天数: {policy.get('logDays')}")
    print(f"  日志文件: {policy.get('logFile') or '（未启用文件日志）'}")
    print(
        f"  日志轮转: 单文件上限 {policy.get('logMaxBytes')} 字节 / 保留 {policy.get('logBackups')} 份"
    )


def _print_report(report: dict[str, object]) -> None:
    results = report.get("results")
    results = results if isinstance(results, dict) else {}
    mode = "预演（不删除）" if report.get("dryRun") else "已执行"
    print(f"清理{mode}，耗时 {report.get('durationMs')} ms：")
    for name, raw in results.items():
        item = raw if isinstance(raw, dict) else {}
        if item.get("error"):
            print(f"  {name}: 失败 - {item.get('error')}")
            continue
        if "deleted" in item:
            skipped = "（已停用）" if item.get("skipped") else ""
            print(f"  {name}: 清理 {item.get('deleted')} 条（保留 {item.get('days')} 天）{skipped}")
        elif "removed" in item:
            removed = item.get("removed")
            count = len(removed) if isinstance(removed, list) else 0
            freed = item.get("freedBytes", 0)
            print(f"  {name}: 删除 {count} 个文件（释放 {freed} 字节）")
        else:
            print(f"  {name}: {item}")


def _cmd_policy(args: argparse.Namespace) -> int:
    _apply_overrides(args)
    policy = retention.policy()
    if args.json:
        print(json.dumps(policy, ensure_ascii=False, indent=2))
    else:
        _print_policy(policy)
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    _apply_overrides(args)
    targets = [t.strip() for t in args.only.split(",") if t.strip()] if args.only else None
    try:
        report = retention.run_cleanup(targets=targets, dry_run=args.dry_run, actor=args.actor)
    except ValueError as exc:
        print(f"执行失败: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_report(report)
    results = report.get("results")
    failed = isinstance(results, dict) and any(
        isinstance(item, dict) and item.get("error") for item in results.values()
    )
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="数据保留与清理（traces/runs/jobs/audit/sessions/快照/日志）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_overrides(p: argparse.ArgumentParser) -> None:
        p.add_argument("--trace-days", type=int, default=None, help="traces/runs 保留天数（0 不清理）")
        p.add_argument("--job-days", type=int, default=None, help="终态 jobs 保留天数（0 不清理）")
        p.add_argument("--audit-days", type=int, default=None, help="audit 保留天数（0 不清理）")
        p.add_argument("--session-days", type=int, default=None, help="会话保留天数（0 不清理）")
        p.add_argument("--snapshots", type=int, default=None, help="知识库快照保留份数（至少 1）")
        p.add_argument("--log-days", type=int, default=None, help="轮转日志保留天数（0 不清理）")
        p.add_argument("--json", action="store_true", help="输出 JSON")

    p_policy = sub.add_parser("policy", help="查看当前保留策略")
    add_overrides(p_policy)
    p_policy.set_defaults(func=_cmd_policy)

    p_run = sub.add_parser("run", help="执行清理")
    add_overrides(p_run)
    p_run.add_argument("--dry-run", action="store_true", help="只统计不删除")
    p_run.add_argument(
        "--only",
        default="",
        help="只清理指定目标，逗号分隔：traces,runs,jobs,audit,sessions,snapshots,logs",
    )
    p_run.add_argument("--actor", default="cli", help="操作者标识（写入结构化日志）")
    p_run.set_defaults(func=_cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
