#!/usr/bin/env python3
"""把 `data/` 下的 JSON/JSONL 元数据一次性导入关系库（幂等，可 dry-run）。

在 campus-kb/ 下运行：
  uv run python tools/migrate_json_to_db.py --dry-run   # 只统计，不连库
  uv run python tools/migrate_json_to_db.py             # 导入默认库（<data_dir>/campus.db）
  CAMPUS_DATABASE_URL=postgresql+psycopg://... uv run python tools/migrate_json_to_db.py

幂等：按主键 `session.merge()`，重复执行不会产生重复行。
覆盖：sessions / session_drafts（跨轮续稿草稿）/ drafts（用户草稿箱）/
traces / runs / jobs（含 jobs/idem 幂等键映射到 jobs 表）/ finals / feedback。
不迁移：`data/eval-reports/`、`data/skill-drafts/`。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from api import db, models  # noqa: E402
from api.feedback import data_dir as default_data_dir  # noqa: E402

TABLE_ORDER = (
    "users",
    "sessions",
    "session_drafts",
    "drafts",
    "traces",
    "runs",
    "jobs",
    "finals",
    "feedback",
    "audit",
)

MODEL_BY_TABLE: dict[str, type[Any]] = {
    "users": models.User,
    "sessions": models.ChatSession,
    "session_drafts": models.SessionDraft,
    "drafts": models.Draft,
    "traces": models.Trace,
    "runs": models.RunLog,
    "jobs": models.Job,
    "finals": models.Final,
    "feedback": models.Feedback,
    "audit": models.AuditRecord,
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _owner_of(raw: dict[str, Any]) -> str | None:
    """归属邮箱（T0.5 起记录里带 owner）；无主历史数据返回 None。"""
    owner = raw.get("owner")
    return owner.strip().lower() if isinstance(owner, str) and owner.strip() else None


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _parse_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value))
        except ValueError:
            return default
    return default


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _json_files(root: Path, pattern: str = "*.json") -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(p for p in root.glob(pattern) if p.is_file())


def _collect_sessions(root: Path) -> tuple[list[dict[str, Any]], int]:
    rows: list[dict[str, Any]] = []
    skipped = 0
    for path in _json_files(root / "sessions"):
        raw = _read_json(path)
        if raw is None or not isinstance(raw.get("turns"), list):
            skipped += 1
            continue
        turns = [
            {"role": t["role"], "content": t["content"]}
            for t in raw["turns"]
            if isinstance(t, dict)
            and t.get("role") in ("user", "assistant")
            and isinstance(t.get("content"), str)
        ]
        brief = raw.get("brief")
        rows.append(
            {
                "id": path.stem,
                "owner": _owner_of(raw),
                "turns": turns,
                "brief": brief if isinstance(brief, str) else "",
                "updated_at": _parse_ts(raw.get("updatedAt")) or _utcnow(),
            }
        )
    return rows, skipped


def _collect_drafts(root: Path) -> tuple[list[dict[str, Any]], int]:
    rows: list[dict[str, Any]] = []
    skipped = 0
    for path in _json_files(root / "drafts"):
        raw = _read_json(path)
        if raw is None:
            skipped += 1
            continue
        updated = _parse_ts(raw.get("updatedAt")) or _utcnow()
        if not isinstance(raw.get("drafts"), list):
            # 跨轮续稿草稿（单对象 topic/style/platform/result）由 _collect_session_drafts 处理
            continue
        for item in raw["drafts"]:
            if not isinstance(item, dict):
                skipped += 1
                continue
            draft_id = str(item.get("id") or "")
            result = item.get("result")
            if not draft_id or not isinstance(result, dict) or not result:
                skipped += 1
                continue
            rows.append(
                {
                    "owner_key": path.stem,
                    "id": draft_id,
                    "position": len(rows),
                    "at": _parse_int(item.get("at")),
                    "topic": str(item.get("topic") or ""),
                    "result": result,
                    "owner": _owner_of(raw),
                    "updated_at": updated,
                }
            )
    return rows, skipped


def _collect_session_drafts(root: Path) -> tuple[list[dict[str, Any]], int]:
    """导入 `data/drafts/<sessionId>.json` 跨轮续稿草稿到 session_drafts 表。"""
    rows: list[dict[str, Any]] = []
    skipped = 0
    for path in _json_files(root / "drafts"):
        raw = _read_json(path)
        if raw is None:
            skipped += 1
            continue
        if isinstance(raw.get("drafts"), list):
            continue  # 用户草稿箱文件，由 _collect_drafts 处理
        result = raw.get("result")
        if not isinstance(result, dict) or not result:
            skipped += 1
            continue
        saved_at = _parse_ts(raw.get("savedAt")) or _parse_ts(raw.get("updatedAt")) or _utcnow()
        rows.append(
            {
                "session_id": path.stem,
                "owner": _owner_of(raw),
                "topic": str(raw.get("topic") or ""),
                "style": str(raw.get("style") or "auto"),
                "platform": str(raw.get("platform") or "wechat"),
                "result": result,
                "saved_at": saved_at,
                "updated_at": _parse_ts(raw.get("updatedAt")) or saved_at,
            }
        )
    return rows, skipped


def _collect_traces(root: Path) -> tuple[list[dict[str, Any]], int]:
    rows: list[dict[str, Any]] = []
    skipped = 0
    for path in _json_files(root / "traces"):
        raw = _read_json(path)
        if raw is None or not raw.get("runId"):
            skipped += 1
            continue
        steps = raw.get("steps")
        error = raw.get("error")
        rows.append(
            {
                "run_id": str(raw["runId"]),
                "at": _parse_int(raw.get("at")),
                "topic": str(raw.get("topic") or ""),
                "platform": str(raw.get("platform") or "wechat"),
                "style": str(raw.get("style") or "auto"),
                "ok": bool(raw.get("ok")),
                "error": None if error is None else str(error),
                "step_count": len(steps) if isinstance(steps, list) else 0,
                "total_ms": _parse_int(raw.get("totalMs")),
                "owner": _owner_of(raw),
                "payload": raw,
                "updated_at": _parse_ts(raw.get("updatedAt")) or _utcnow(),
            }
        )
    return rows, skipped


def _parse_run_lines(text: str) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
    """解析 JSONL：兼容现行 `record` 字段与旧版 `kind` 字段（run / event / summary）。

    旧版日志里 `kind` 既标记 run/summary，也标记事件来源类别（如 `safety.input`），
    只有 `kind=run` 且无 seq 的是头、`kind=summary` 且无 seq 的是尾，其余都算事件。
    """
    meta: dict[str, Any] = {}
    events: list[dict[str, Any]] = []
    summary: dict[str, Any] | None = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        record = rec.get("record")
        if record is None:
            kind = rec.get("kind")
            if kind == "run" and "seq" not in rec:
                record = "run"
            elif kind == "summary" and "seq" not in rec:
                record = "summary"
            elif kind or "seq" in rec or "type" in rec:
                record = "event"
        if record == "run" and not meta:
            meta = {k: v for k, v in rec.items() if k != "record"}
        elif record == "event":
            events.append({k: v for k, v in rec.items() if k != "record"})
        elif record == "summary":
            summary = {k: v for k, v in rec.items() if k != "record"}
    return meta, events, summary


def _collect_runs(root: Path) -> tuple[list[dict[str, Any]], int]:
    rows: list[dict[str, Any]] = []
    skipped = 0
    for path in _json_files(root / "runs", "*.jsonl"):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            skipped += 1
            continue
        meta, events, summary = _parse_run_lines(text)
        if not meta and not events and summary is None:
            skipped += 1
            continue
        finished = summary.get("at") if isinstance(summary, dict) else None
        rows.append(
            {
                "run_id": path.stem,
                "question": str(meta.get("question") or ""),
                "runtime": str(meta.get("runtime") or ""),
                "model": str(meta.get("model") or ""),
                "started_at": _parse_int(meta.get("at")),
                "finished_at": None if finished is None else _parse_int(finished),
                "event_count": len(events),
                "owner": _owner_of(meta),
                "meta": meta,
                "events": events,
                "summary": summary,
                "updated_at": _parse_ts(meta.get("startedAt")) or _utcnow(),
            }
        )
    return rows, skipped


def _collect_idem_map(root: Path) -> dict[str, dict[str, str]]:
    """读取 `jobs/idem/*.json`：jobId → {key, fingerprint}，用于回填 jobs 表幂等列。"""
    mapping: dict[str, dict[str, str]] = {}
    for path in _json_files(root / "jobs" / "idem"):
        raw = _read_json(path)
        if not raw or not raw.get("jobId"):
            continue
        mapping[str(raw["jobId"])] = {
            "key": str(raw.get("key") or "")[:128],
            "fingerprint": str(raw.get("fingerprint") or "")[:64],
        }
    return mapping


def _collect_jobs(root: Path) -> tuple[list[dict[str, Any]], int]:
    rows: list[dict[str, Any]] = []
    skipped = 0
    idem = _collect_idem_map(root)
    for path in _json_files(root / "jobs"):
        raw = _read_json(path)
        if raw is None or not raw.get("id"):
            skipped += 1
            continue
        created = _parse_ts(raw.get("createdAt")) or _utcnow()
        kind = str(raw.get("kind") or "article")
        job_id = str(raw["id"])
        mapped = idem.get(job_id, {})
        key = str(raw.get("idempotencyKey") or mapped.get("key") or "")[:128] or None
        rows.append(
            {
                "id": job_id,
                "kind": kind,
                "skill": str(raw.get("skill") or ""),
                "platform": str(
                    raw.get("platform") or ("skill" if kind == "skill" else "wechat")
                ),
                "style": str(raw.get("style") or "auto"),
                "status": str(raw.get("status") or "pending"),
                "owner": _owner_of(raw),
                "created_at": created,
                "updated_at": _parse_ts(raw.get("updatedAt")) or created,
                "idempotency_key": key,
                "idempotency_fingerprint": mapped.get("fingerprint") or None,
                "enqueue_ms": None,
                "payload": raw,
            }
        )
    return rows, skipped


def _collect_finals(root: Path) -> tuple[list[dict[str, Any]], int]:
    rows: list[dict[str, Any]] = []
    skipped = 0
    for path in _json_files(root / "finals"):
        raw = _read_json(path)
        if raw is None or not raw.get("id"):
            skipped += 1
            continue
        rows.append(
            {
                "id": str(raw["id"]),
                "created_at": _parse_ts(raw.get("at")) or _utcnow(),
                "topic": str(raw.get("topic") or ""),
                "title": str(raw.get("title") or ""),
                "platform": str(raw.get("platform") or "wechat"),
                "style": str(raw.get("style") or "auto"),
                "mode": str(raw.get("mode") or ""),
                "owner": _owner_of(raw),
                "payload": raw,
            }
        )
    return rows, skipped


def _collect_feedback(root: Path) -> tuple[list[dict[str, Any]], int]:
    path = root / "feedback.jsonl"
    if not path.is_file():
        return [], 0
    rows: dict[str, dict[str, Any]] = {}
    skipped = 0
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return [], 1
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            skipped += 1
            continue
        if (
            not isinstance(entry, dict)
            or entry.get("rating") not in ("up", "down")
            or not entry.get("id")
        ):
            skipped += 1
            continue
        rows[str(entry["id"])] = {
            "id": str(entry["id"])[:40],
            "created_at": _parse_ts(entry.get("at")) or _utcnow(),
            "rating": str(entry["rating"]),
            "title": str(entry.get("title") or ""),
            "platform": str(entry.get("platform") or "")[:20],
            "style": str(entry.get("style") or "")[:40],
            "mode": str(entry.get("mode") or "")[:20],
            "session_id": str(entry.get("sessionId") or "")[:64],
            "instruction": str(entry.get("instruction") or ""),
            "note": str(entry.get("note") or ""),
            "owner": _owner_of(entry),
        }
    return list(rows.values()), skipped


COLLECTORS = {
    "sessions": _collect_sessions,
    "session_drafts": _collect_session_drafts,
    "drafts": _collect_drafts,
    "traces": _collect_traces,
    "runs": _collect_runs,
    "jobs": _collect_jobs,
    "finals": _collect_finals,
    "feedback": _collect_feedback,
}


def collect(root: Path) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    """解析 data 目录，返回各表待导入行与各表跳过的损坏/不迁移条目数。"""
    tables: dict[str, list[dict[str, Any]]] = {name: [] for name in TABLE_ORDER}
    skipped: dict[str, int] = {}
    for name, collector in COLLECTORS.items():
        rows, bad = collector(root)
        tables[name] = rows
        if bad:
            skipped[name] = bad
    return tables, skipped


def write_rows(
    tables: dict[str, list[dict[str, Any]]],
    url: str | None = None,
) -> dict[str, int]:
    """按主键幂等写入（merge）；返回各表写入/更新条数。"""
    db.init_db(url)
    counts: dict[str, int] = {}
    with db.session_scope(url) as session:
        for table in TABLE_ORDER:
            model = MODEL_BY_TABLE[table]
            for row in tables.get(table, []):
                session.merge(model(**row))
                counts[table] = counts.get(table, 0) + 1
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把 data/ 下的 JSON/JSONL 元数据导入关系库（幂等）")
    parser.add_argument("--dry-run", action="store_true", help="只解析统计，不连库不写入")
    parser.add_argument("--data-dir", default="", help="数据目录，默认 CAMPUS_DATA_DIR 或 campus-kb/data")
    parser.add_argument("--database-url", default="", help="目标数据库连接串，默认取 CAMPUS_DATABASE_URL 或 SQLite")
    args = parser.parse_args(argv)

    root = Path(args.data_dir).resolve() if args.data_dir else default_data_dir()
    url = args.database_url or None
    tables, skipped = collect(root)
    print(f"数据目录: {root}")
    print(f"目标数据库: {url or db.database_url()}{'  (dry-run 不写入)' if args.dry_run else ''}")
    if not args.dry_run:
        write_rows(tables, url)
    for table in TABLE_ORDER:
        note = f"  跳过 {skipped[table]}" if table in skipped else ""
        print(f"  {table:<13} {len(tables[table]):>4}{note}")
    if skipped:
        print(f"跳过合计 {sum(skipped.values())} 条（损坏/非法记录）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
