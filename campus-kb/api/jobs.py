"""任务队列（批量成稿）：一次提交一批选题，后台逐个跑流水线并记录进度。

平台化第六步：从「一次写一篇」升级为「排队写一批」。

设计：
- Job：{id, topics[], platform, style, autoRevise, status, createdAt, items[]}
  - item：{topic, status: pending|running|done|failed, runId, draftId, title, error}
- 后台用 FastAPI BackgroundTasks 或 asyncio 任务逐个执行，每条复用
  `pipeline.run_pipeline_stream` + `trace.RunRecorder`；单条失败不中断整批。
- 输入风险闸门对每条选题各自生效：命中即该条 failed（原因带 risk 命中项），不调模型。
- 存储：data/jobs/<jobId>.json，整份读写，与 drafts/traces 同一套原子写纪律。
- 接口（全部要求登录）：
  POST /api/jobs           提交一批选题（1–10 条）
  GET  /api/jobs           最近任务（摘要）
  GET  /api/jobs/{jobId}   任务详情（各条状态 + 结果摘要）
- 运行：每条结果只留摘要（标题/规范计数/runId/draftId），完整结果在 trace 与草稿箱。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import drafts as drafts_store
from . import pipeline, risk, styles
from .feedback import data_dir
from .trace import RunRecorder, new_run_id

JOB_ID_RE = re.compile(r"^job-[A-Za-z0-9_-]{4,60}$")
MAX_TOPICS = 10


def jobs_dir() -> Path:
    return data_dir() / "jobs"


def _job_path(job_id: str) -> Path:
    if not JOB_ID_RE.fullmatch(job_id or ""):
        raise ValueError("jobId 格式不正确")
    return jobs_dir() / f"{job_id}.json"


def new_job_id() -> str:
    return f"job-{int(time.time() * 1000)}-{os.urandom(2).hex()}"


def _write(record: dict[str, Any]) -> dict[str, Any]:
    target = _job_path(str(record.get("id") or ""))
    target.parent.mkdir(parents=True, exist_ok=True)
    record["updatedAt"] = datetime.now(timezone.utc).isoformat()
    tmp = target.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return record


def load_job(job_id: str) -> dict[str, Any] | None:
    path = _job_path(job_id)  # 先校验 id，非法抛 ValueError（与 trace/drafts 一致）
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    return raw


def list_jobs(limit: int = 20) -> list[dict[str, Any]]:
    """最近任务（摘要，按创建时间倒序）。"""
    try:
        files = list(jobs_dir().glob("*.json"))
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for p in files:
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict) and raw.get("id"):
            out.append(summarize(raw))
    out.sort(key=lambda x: x.get("createdAt") or "", reverse=True)
    return out[: max(0, limit)]


def summarize(job: dict[str, Any]) -> dict[str, Any]:
    items = job.get("items") or []
    counts = {"pending": 0, "running": 0, "done": 0, "failed": 0}
    for it in items:
        st = it.get("status") or "pending"
        if st in counts:
            counts[st] += 1
    return {
        "id": job.get("id"),
        "topics": len(items) or len(job.get("topics") or []),
        "platform": job.get("platform") or "wechat",
        "status": job.get("status") or "pending",
        "counts": counts,
        "createdAt": job.get("createdAt") or "",
    }


def create_job(
    topics: list[str],
    *,
    platform: str = styles.DEFAULT_PLATFORM,
    style: str = "auto",
    auto_revise: bool = True,
    word_limit: int | None = None,
) -> dict[str, Any]:
    """登记一批任务；校验选题数量与长度。"""
    clean = [t.strip() for t in topics if t and t.strip()]
    if not clean:
        raise ValueError("至少需要一条选题")
    if len(clean) > MAX_TOPICS:
        raise ValueError(f"一次最多提交 {MAX_TOPICS} 条选题")
    for t in clean:
        if len(t) < 2 or len(t) > 400:
            raise ValueError("选题长度需在 2–400 字之间")
    job: dict[str, Any] = {
        "id": new_job_id(),
        "topics": clean,
        "platform": platform,
        "style": style,
        "autoRevise": auto_revise,
        "wordLimit": word_limit,
        "status": "pending",
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "items": [
            {"topic": t, "status": "pending", "runId": None, "draftId": None, "title": "", "error": None}
            for t in clean
        ],
    }
    return _write(job)


def _add_to_drafts(email: str, topic: str, result: dict[str, Any]) -> str | None:
    """把一条批量成稿写入该用户草稿箱（最多 MAX_DRAFTS 篇，最新的在前）。

    失败（邮箱为空 / 写盘异常）返回 None，不中断任务。
    """
    if not email:
        return None
    try:
        draft_id = f"d{int(time.time() * 1000)}-{os.urandom(1).hex()}"
        existing = drafts_store.load_drafts(email)
        drafts_store.save_drafts(
            email,
            [{"id": draft_id, "at": int(time.time() * 1000), "topic": topic, "result": result}]
            + existing,
        )
        return draft_id
    except Exception:
        return None


async def run_job(job_id: str, rules: list[dict[str, Any]], *, email: str = "") -> dict[str, Any]:
    """后台逐步执行：逐条跑流水线；单条失败不影响其它条。

    每条结果留摘要（标题/规范计数/runId）并写入该用户草稿箱（draftId），
    完整成稿可通过 draftId 在写文章页继续改稿、导入校稿台。
    """
    job = load_job(job_id)
    if job is None:
        raise ValueError("任务不存在")
    job["status"] = "running"
    _write(job)

    for idx, item in enumerate(job["items"]):
        topic = item["topic"]
        # 输入侧风险闸门：命中即该条失败，不调模型
        risk_res = risk.check_topic(topic)
        if risk_res.blocked:
            item["status"] = "failed"
            item["error"] = "输入风险拦截：" + "；".join(h.message for h in risk_res.hits)
            _write(job)
            continue

        item["status"] = "running"
        _write(job)
        recorder = RunRecorder(
            topic=topic,
            platform=job.get("platform") or styles.DEFAULT_PLATFORM,
            style=job.get("style") or "auto",
            auto_revise=bool(job.get("autoRevise", True)),
        )
        try:
            result: dict[str, Any] | None = None
            async for event in pipeline.run_pipeline_stream(
                topic,
                rules,
                style=job.get("style") or "auto",
                auto_revise=bool(job.get("autoRevise", True)),
                platform=job.get("platform") or styles.DEFAULT_PLATFORM,
                recorder=recorder,
                outline_above=pipeline.OUTLINE_ABOVE_CHARS.get(
                    job.get("platform") or styles.DEFAULT_PLATFORM
                ),
                word_limit=job.get("wordLimit"),
            ):
                if event.get("type") == "done":
                    result = event.get("result")
            if result is None:
                raise RuntimeError("流水线未产出结果")
            recorder.finish(result)
            item["status"] = "done"
            item["runId"] = recorder.run_id
            item["title"] = ((result.get("article") or {}).get("title")) or topic
            item["counts"] = (result.get("review") or {}).get("counts")
            item["error"] = None
            draft_id = _add_to_drafts(email, topic, result)
            if draft_id:
                item["draftId"] = draft_id
        except pipeline.RiskBlocked as exc:
            recorder.fail("; ".join(h.message for h in exc.result.hits))
            item["status"] = "failed"
            item["error"] = "输入风险拦截：" + "；".join(h.message for h in exc.result.hits)
        except Exception as exc:  # 单条失败继续下一条
            recorder.fail(str(exc))
            item["status"] = "failed"
            item["error"] = str(exc)
        _write(job)

    job["status"] = "done"
    _write(job)
    return job
