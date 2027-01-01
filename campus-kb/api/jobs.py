"""任务队列（批量成稿）：一次提交一批选题，后台逐个跑流水线并记录进度。

平台化第六步：从「一次写一篇」升级为「排队写一批」；第七步补异步任务治理：
- 幂等：可选 Idempotency-Key；同一 key 重复提交只建一条任务（指纹不同则报错），
  幂等键与指纹直接存 `jobs` 表的唯一索引列，并发重复提交由数据库唯一约束兜底；
- 状态机：任务 pending → running → done；条目 pending → running → done；
  失败可重试：running → pending（退避后重试）→ … → dead（死信）/ 风险拦截直接 failed；
- 重试退避：默认最多 3 次，指数退避 0.5s → 1s → 2s …（封顶 8s），
  可用 CAMPUS_JOB_MAX_ATTEMPTS / CAMPUS_JOB_RETRY_BASE_DELAY 调整；
- 死信：重试耗尽记为 dead，保留 attempts / error / runId / deadAt；
  GET /api/jobs/dead 查看，POST /api/jobs/{id}/retry 重新入队；
- 恢复：run_job 跳过已完成条目，崩溃/重启后可从 pending 条目续跑；
- 独立执行（T3.3）：`claim_job` 用条件 UPDATE（pending → running）原子认领，避免 API 进程
  与 worker 或多 worker 重复执行；`process_next_job` 认领并跑一条；`CAMPUS_INPROCESS_JOBS=0`
  时 API 只入队，由 `python -m api.worker` 轮询执行；
- 指标：每次新建任务在 `jobs.enqueue_ms` 记入队耗时，
  GET /api/jobs/stats 返回任务/条目计数、重试次数、死信数与入队 P95。

设计：
- Job：{id, topics[], platform, style, autoRevise, status, createdAt, items[]}
  - item：{topic, status, attempts, runId, draftId, title, error, finishedAt}
- 后台用 FastAPI BackgroundTasks 或 asyncio 任务逐个执行，每条复用
  `pipeline.run_pipeline_stream` + `trace.RunRecorder`；单条失败不中断整批。
- 输入风险闸门对每条选题各自生效：命中即该条 failed（原因带 risk 命中项），不调模型。
- 存储：关系库 `jobs` 表（摘要列 + payload JSON），每次状态变化单事务 upsert。
- 接口（全部要求登录）：
  POST /api/jobs           提交一批选题（1–10 条，可带 Idempotency-Key 头）
  GET  /api/jobs           最近任务（摘要）
  GET  /api/jobs/stats     队列指标（计数/重试/死信/入队 P95）
  GET  /api/jobs/dead      死信列表
  GET  /api/jobs/{jobId}   任务详情（各条状态 + 结果摘要）
  POST /api/jobs/{jobId}/retry  重试失败/死信条目
- 运行：每条结果只留摘要（标题/规范计数/runId/draftId），完整结果在 trace 与草稿箱。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from sqlalchemy import or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError

from . import db, drafts as drafts_store, models, pipeline, risk, styles
from .trace import RunRecorder

logger = logging.getLogger(__name__)

JOB_ID_RE = re.compile(r"^job-[A-Za-z0-9_-]{4,60}$")
IDEM_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
MAX_TOPICS = 10
TERMINAL_ITEM = frozenset({"done", "failed", "dead"})
KIND_KB = "kb"  # 知识库在线运维操作记录（T1.4），同步执行、复用 jobs 表持久化耗时与结果


def inprocess_jobs_enabled() -> bool:
    """API 进程内是否后台执行任务。

    `CAMPUS_INPROCESS_JOBS` 默认开启（兼容单机/本地开发）；设为 `0` / `false` / `off` / `no`
    后接口只入队，由独立 worker（`python -m api.worker`）轮询执行。
    """
    raw = os.environ.get("CAMPUS_INPROCESS_JOBS", "1").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _max_attempts() -> int:
    try:
        value = int(os.environ.get("CAMPUS_JOB_MAX_ATTEMPTS", "3"))
    except ValueError:
        value = 3
    return max(1, min(value, 10))


def _retry_base_delay() -> float:
    try:
        value = float(os.environ.get("CAMPUS_JOB_RETRY_BASE_DELAY", "0.5"))
    except ValueError:
        value = 0.5
    return max(0.0, min(value, 30.0))


def retry_delay(attempt: int) -> float:
    """第 attempt 次失败后的退避时长：base × 2^(attempt-1)，封顶 8s。"""
    return min(_retry_base_delay() * (2 ** max(0, attempt - 1)), 8.0)


async def _sleep(seconds: float) -> None:
    """独立成函数便于单测替换，避免真实等待。"""
    await asyncio.sleep(seconds)


def _check_job_id(job_id: str) -> str:
    if not JOB_ID_RE.fullmatch(job_id or ""):
        raise ValueError("jobId 格式不正确")
    return job_id


def new_job_id() -> str:
    return f"job-{int(time.time() * 1000)}-{os.urandom(2).hex()}"


def _apply_row(row: models.Job, record: dict[str, Any]) -> None:
    """把任务 dict 同步到 ORM 行的摘要列（payload 保留完整原文）。"""
    kind = str(record.get("kind") or "article")
    now = db.parse_datetime(record.get("updatedAt")) or datetime.now(timezone.utc)
    created = db.parse_datetime(record.get("createdAt")) or now
    row.kind = kind[:20]
    row.skill = str(record.get("skill") or "")[:40]
    row.platform = str(record.get("platform") or ("skill" if kind == "skill" else "wechat"))[:20]
    row.style = str(record.get("style") or "auto")[:40]
    row.status = str(record.get("status") or "pending")[:16]
    row.owner = db.normalize_owner(record.get("owner"))
    row.created_at = created
    row.updated_at = now
    row.payload = record


def _row_payload(row: models.Job) -> dict[str, Any]:
    payload = dict(row.payload or {}) if isinstance(row.payload, dict) else {}
    if not payload.get("id"):
        payload["id"] = row.id
    if row.owner:
        payload["owner"] = row.owner
    return payload


def _write(record: dict[str, Any]) -> dict[str, Any]:
    job_id = _check_job_id(str(record.get("id") or ""))
    record["updatedAt"] = _now()
    with db.session_scope() as session:
        row = session.get(models.Job, job_id)
        if row is None:
            row = models.Job(id=job_id, payload=record)
            _apply_row(row, record)
            key = record.get("idempotencyKey")
            if isinstance(key, str) and key:
                row.idempotency_key = key
            session.add(row)
        else:
            if not row.idempotency_key and isinstance(record.get("idempotencyKey"), str):
                row.idempotency_key = record["idempotencyKey"] or None
            _apply_row(row, record)
    return record


def _owner_visible(row_owner: str | None, owner: str | None) -> bool:
    if owner is None:
        return True
    return row_owner is None or row_owner == owner.strip().lower()


def _visible(job: dict[str, Any], owner: str | None) -> bool:
    if owner is None:
        return True
    return job.get("owner") in (None, owner.strip().lower())


def load_job(job_id: str, owner: str | None = None) -> dict[str, Any] | None:
    """读取任务；不存在返回 None；`owner` 非空时不属于该用户且非无主的任务也返回 None。"""
    _check_job_id(job_id)
    with db.session_scope() as session:
        row = session.get(models.Job, job_id)
        if row is None:
            return None
        if not _owner_visible(row.owner, owner):
            return None
        return _row_payload(row)


def _load_all() -> list[dict[str, Any]]:
    with db.session_scope() as session:
        rows = session.scalars(select(models.Job)).all()
        return [_row_payload(row) for row in rows]


def list_jobs(limit: int = 20, owner: str | None = None) -> list[dict[str, Any]]:
    """最近任务（摘要，按创建时间倒序）；`owner` 非空时只返回该用户与无主记录。"""
    if limit <= 0:
        return []
    stmt = select(models.Job)
    if owner is not None:
        norm = owner.strip().lower()
        stmt = stmt.where(or_(models.Job.owner.is_(None), models.Job.owner == norm))
    stmt = stmt.order_by(models.Job.created_at.desc()).limit(limit)
    with db.session_scope() as session:
        rows = session.scalars(stmt).all()
        return [summarize(_row_payload(row)) for row in rows]


def summarize(job: dict[str, Any]) -> dict[str, Any]:
    items = job.get("items") or []
    counts = {"pending": 0, "running": 0, "done": 0, "failed": 0, "dead": 0}
    for it in items:
        st = it.get("status") or "pending"
        if st in counts:
            counts[st] += 1
    return {
        "id": job.get("id"),
        "kind": job.get("kind") or "article",
        "skill": job.get("skill") or "",
        "topics": len(items) or len(job.get("topics") or []),
        "platform": job.get("platform") or ("skill" if job.get("kind") == "skill" else "wechat"),
        "status": job.get("status") or "pending",
        "counts": counts,
        "createdAt": job.get("createdAt") or "",
    }


# ---------- 知识库运维操作记录（T1.4）----------


def start_kb_operation(action: str, target: str, *, actor: str = "") -> dict[str, Any]:
    """登记一条知识库运维操作（jobs 表 kind=kb），返回含操作 id 的记录。"""
    now = _now()
    op_id = new_job_id()
    label = f"{action} {target}".strip()
    record: dict[str, Any] = {
        "id": op_id,
        "kind": KIND_KB,
        "action": action[:60],
        "target": target[:200],
        "actor": actor,
        "platform": KIND_KB,
        "style": "auto",
        "status": "running",
        "createdAt": now,
        "startedAt": now,
        "items": [
            {
                "topic": label[:400],
                "status": "running",
                "attempts": 1,
                "runId": None,
                "draftId": None,
                "title": label[:200],
                "error": None,
            }
        ],
    }
    owner = db.normalize_owner(actor)
    if owner:
        record["owner"] = owner
    _write(record)
    return record


def finish_kb_operation(
    op_id: str,
    *,
    status: str,
    duration_ms: float,
    result: dict[str, Any] | None = None,
    error: str = "",
) -> dict[str, Any]:
    """收尾一条知识库运维操作：写入耗时、状态与结果（失败也保留现场）。"""
    record = load_job(op_id)
    if record is None:
        raise ValueError("操作记录不存在")
    now = _now()
    elapsed = round(max(0.0, float(duration_ms)), 2)
    record["status"] = status
    record["finishedAt"] = now
    record["durationMs"] = elapsed
    if result is not None:
        record["result"] = result
    if error:
        record["error"] = error
    items = record.get("items") or []
    if items:
        item = items[0]
        item["status"] = status
        item["error"] = error or None
        item["finishedAt"] = now
        item["durationMs"] = elapsed
    _write(record)
    return record


def list_kb_operations(limit: int = 50, action: str = "") -> list[dict[str, Any]]:
    """最近知识库运维操作（完整记录：action / target / durationMs / result / error）。"""
    if limit <= 0:
        return []
    with db.session_scope() as session:
        rows = session.scalars(
            select(models.Job)
            .where(models.Job.kind == KIND_KB)
            .order_by(models.Job.created_at.desc())
            .limit(max(limit, 200))
        ).all()
        out: list[dict[str, Any]] = []
        for row in rows:
            payload = _row_payload(row)
            if action and payload.get("action") != action:
                continue
            out.append(payload)
            if len(out) >= limit:
                break
        return out


# ---------- 幂等 ----------

def _validate_idem_key(idempotency_key: str | None) -> str | None:
    key = (idempotency_key or "").strip() or None
    if key is not None and not IDEM_KEY_RE.fullmatch(key):
        raise ValueError("幂等键格式不正确（仅支持字母、数字、_ . : -，最多 128 位）")
    return key


def _fingerprint(
    topics: list[str],
    platform: str,
    style: str,
    auto_revise: bool,
    word_limit: int | None,
    *,
    kind: str = "article",
    skill: str = "",
    params: dict[str, Any] | None = None,
    owner: str = "",
) -> str:
    payload: dict[str, Any] = {
        "topics": topics,
        "platform": platform,
        "style": style,
        "autoRevise": auto_revise,
        "wordLimit": word_limit,
    }
    if owner:
        # 归属进指纹：不同用户碰巧用同一个幂等键时不能重放到别人的任务
        payload["owner"] = owner
    if kind != "article" or skill or params is not None:
        payload.update({"kind": kind, "skill": skill, "params": params or {}})
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------- 入队指标 ----------

def _enqueue_samples() -> list[float]:
    with db.session_scope() as session:
        rows = session.scalars(
            select(models.Job.enqueue_ms).where(models.Job.enqueue_ms.is_not(None))
        ).all()
    return [float(v) for v in rows if v is not None]


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(0.95 * len(ordered)))
    return round(ordered[rank - 1], 2)


# ---------- 创建与执行 ----------

def _persist_new_job(
    job: dict[str, Any],
    *,
    key: str | None,
    fingerprint: str,
    started: float,
) -> dict[str, Any]:
    """单事务落库新任务 + 占幂等键；并发冲突由 idempotency_key 唯一索引兜底。"""
    if key is not None:
        job["idempotencyKey"] = key
    job["updatedAt"] = _now()
    enqueue_ms = round((time.perf_counter() - started) * 1000, 3)
    for attempt in range(3):
        try:
            with db.session_scope() as session:
                if key is not None:
                    existing = session.scalar(
                        select(models.Job).where(models.Job.idempotency_key == key)
                    )
                    if existing is not None:
                        if (
                            existing.idempotency_fingerprint
                            and existing.idempotency_fingerprint != fingerprint
                        ):
                            raise ValueError("幂等键已被不同的请求使用")
                        replayed = _row_payload(existing)
                        replayed["replayed"] = True
                        return replayed
                row = models.Job(id=job["id"], payload=job)
                _apply_row(row, job)
                row.idempotency_key = key
                row.idempotency_fingerprint = fingerprint if key is not None else None
                row.enqueue_ms = enqueue_ms
                session.add(row)
                session.flush()
            return job
        except IntegrityError:
            if attempt == 2:
                raise ValueError("幂等键正在处理中，请稍后重试") from None
    raise ValueError("幂等键正在处理中，请稍后重试")


def _new_item(topic: str) -> dict[str, Any]:
    return {
        "topic": topic,
        "status": "pending",
        "attempts": 0,
        "runId": None,
        "draftId": None,
        "title": "",
        "error": None,
    }


def create_job(
    topics: list[str],
    *,
    platform: str = styles.DEFAULT_PLATFORM,
    style: str = "auto",
    auto_revise: bool = True,
    word_limit: int | None = None,
    idempotency_key: str | None = None,
    owner: str = "",
) -> dict[str, Any]:
    """登记一批成稿任务；校验选题数量与长度；带 idempotency_key 时重复提交返回原任务。

    `owner` 为发起者邮箱，写进任务记录用于归属过滤与结果草稿归属。
    """
    started = time.perf_counter()
    clean = [t.strip() for t in topics if t and t.strip()]
    if not clean:
        raise ValueError("至少需要一条选题")
    if len(clean) > MAX_TOPICS:
        raise ValueError(f"一次最多提交 {MAX_TOPICS} 条选题")
    for t in clean:
        if len(t) < 2 or len(t) > 400:
            raise ValueError("选题长度需在 2–400 字之间")

    owner_norm = db.normalize_owner(owner)
    key = _validate_idem_key(idempotency_key)
    fingerprint = _fingerprint(
        clean, platform, style, auto_revise, word_limit, owner=owner_norm or ""
    )

    job: dict[str, Any] = {
        "id": new_job_id(),
        "kind": "article",
        "topics": clean,
        "platform": platform,
        "style": style,
        "autoRevise": auto_revise,
        "wordLimit": word_limit,
        "status": "pending",
        "createdAt": _now(),
        "items": [_new_item(t) for t in clean],
    }
    if owner_norm:
        job["owner"] = owner_norm
    return _persist_new_job(job, key=key, fingerprint=fingerprint, started=started)


def create_skill_job(
    skill: str,
    params: dict[str, Any] | None = None,
    *,
    label: str = "",
    idempotency_key: str | None = None,
    owner: str = "",
) -> dict[str, Any]:
    """登记一条 skill 异步任务（单条目）。

    入队前经 skill_registry 校验 skill 存在/启用/必填参数齐全并清洗参数，
    入队后复用同一套幂等键、指数退避重试、死信与恢复机制。
    """
    from . import skill_registry

    started = time.perf_counter()
    name = str(skill or "").strip()
    if not name:
        raise ValueError("缺少 skill 名称")
    meta = skill_registry.get_skill(name)
    if meta is None:
        raise ValueError(f"未注册的 skill：{name}")
    clean_params = skill_registry.validate_call(name, params or {})
    title_label = (label or "").strip()
    if not title_label:
        hint = ""
        for key in ("node", "occasion", "what", "topic", "focus", "title"):
            value = clean_params.get(key)
            if isinstance(value, str) and value.strip():
                hint = value.strip()[:30]
                break
        title_label = f"{name}：{hint}" if hint else f"{name} 异步任务"
    if len(title_label) > 400:
        title_label = title_label[:400]

    owner_norm = db.normalize_owner(owner)
    key = _validate_idem_key(idempotency_key)
    fingerprint = _fingerprint(
        [title_label], "", "", False, None, kind="skill", skill=name,
        params=clean_params, owner=owner_norm or "",
    )

    job: dict[str, Any] = {
        "id": new_job_id(),
        "kind": "skill",
        "skill": name,
        "params": clean_params,
        "label": title_label,
        "topics": [title_label],
        "platform": meta.get("platform") or "",
        "style": "",
        "autoRevise": False,
        "wordLimit": None,
        "status": "pending",
        "createdAt": _now(),
        "items": [_new_item(title_label)],
    }
    if owner_norm:
        job["owner"] = owner_norm
    return _persist_new_job(job, key=key, fingerprint=fingerprint, started=started)


def _add_to_drafts(email: str, topic: str, result: dict[str, Any]) -> str | None:
    """把一条批量成稿写入该用户草稿箱（最多 MAX_DRAFTS 篇，最新的在前）。

    失败（邮箱为空 / 落库异常）返回 None，不中断任务。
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


def _recorder(job: dict[str, Any], topic: str) -> RunRecorder:
    return RunRecorder(
        topic=topic,
        platform=job.get("platform") or styles.DEFAULT_PLATFORM,
        style=job.get("style") or "auto",
        auto_revise=bool(job.get("autoRevise", True)),
        owner=str(job.get("owner") or ""),
    )


async def _run_once(
    job: dict[str, Any], topic: str, rules: list[dict[str, Any]], recorder: RunRecorder
) -> dict[str, Any]:
    result: dict[str, Any] | None = None
    platform = job.get("platform") or styles.DEFAULT_PLATFORM
    async for event in pipeline.run_pipeline_stream(
        topic,
        rules,
        style=job.get("style") or "auto",
        auto_revise=bool(job.get("autoRevise", True)),
        platform=platform,
        recorder=recorder,
        outline_above=pipeline.OUTLINE_ABOVE_CHARS.get(platform),
        word_limit=job.get("wordLimit"),
    ):
        if event.get("type") == "done":
            result = event.get("result")
    if result is None:
        raise RuntimeError("流水线未产出结果")
    return result


async def _run_skill_once(
    job: dict[str, Any], rules: list[dict[str, Any]], settings: Any
) -> dict[str, Any]:
    from . import deepseek, skill_registry

    return await skill_registry.run_skill(
        str(job.get("skill") or ""),
        job.get("params") or {},
        rules=rules,
        settings=settings if settings is not None else deepseek.get_settings(),
    )


async def run_job(
    job_id: str,
    rules: list[dict[str, Any]],
    *,
    email: str = "",
    settings: Any = None,
) -> dict[str, Any]:
    """后台逐步执行：成稿任务逐条跑流水线，skill 任务执行对应 handler；单条失败不中断其它条。

    失败条目按指数退避自动重试，超过上限记为死信（dead）；
    风险拦截（成稿选题）与 skill 参数/状态错误为确定性失败，不重试。
    已完成的条目跳过（支持崩溃后重跑续作）。
    """
    job = load_job(job_id)
    if job is None:
        raise ValueError("任务不存在")
    if (job.get("kind") or "article") == KIND_KB:
        raise ValueError("知识库运维记录不支持后台重跑")
    if job.get("status") == "done" and all(
        it.get("status") in TERMINAL_ITEM for it in job.get("items") or []
    ):
        return job
    owner_email = email or str(job.get("owner") or "")
    job["status"] = "running"
    job.setdefault("startedAt", _now())
    _write(job)

    kind = job.get("kind") or "article"
    limit = _max_attempts()
    for item in job["items"]:
        if item.get("status") in TERMINAL_ITEM:
            continue
        topic = item["topic"]
        if kind != "skill":
            # 输入侧风险闸门：命中即该条失败，不调模型，也不重试
            risk_res = risk.check_topic(topic)
            if risk_res.blocked:
                item["status"] = "failed"
                item["error"] = "输入风险拦截：" + "；".join(h.message for h in risk_res.hits)
                item.setdefault("attempts", 0)
                item["finishedAt"] = _now()
                _write(job)
                continue

        attempt = int(item.get("attempts") or 0)
        while True:
            attempt += 1
            item["attempts"] = attempt
            item["status"] = "running"
            item.pop("nextRetryAt", None)
            _write(job)
            recorder: RunRecorder | None = None
            try:
                if kind == "skill":
                    result = await _run_skill_once(job, rules, settings)
                    item["status"] = "done"
                    item["title"] = str(result.get("title") or topic)
                    if result.get("draftPath"):
                        item["draftPath"] = result.get("draftPath")
                    item["result"] = result
                    item["error"] = None
                    item["finishedAt"] = _now()
                    _write(job)
                    break
                recorder = _recorder(job, topic)
                result = await _run_once(job, topic, rules, recorder)
                recorder.finish(result)
                item["status"] = "done"
                item["runId"] = recorder.run_id
                item["title"] = ((result.get("article") or {}).get("title")) or topic
                item["counts"] = (result.get("review") or {}).get("counts")
                item["error"] = None
                item["finishedAt"] = _now()
                draft_id = _add_to_drafts(owner_email, topic, result)
                if draft_id:
                    item["draftId"] = draft_id
                _write(job)
                break
            except pipeline.RiskBlocked as exc:
                message = "；".join(h.message for h in exc.result.hits)
                if recorder is not None:
                    recorder.fail(message)
                    item["runId"] = recorder.run_id
                item["status"] = "failed"
                item["error"] = "输入风险拦截：" + message
                item["finishedAt"] = _now()
                _write(job)
                break
            except Exception as exc:  # 单条失败继续下一条；可重试则退避后重试
                if kind == "skill" and isinstance(exc, ValueError):
                    # skill 已停用/缺参数等确定性错误：直接失败，不重试
                    item["status"] = "failed"
                    item["error"] = str(exc) or exc.__class__.__name__
                    item["finishedAt"] = _now()
                    _write(job)
                    break
                message = str(exc) or exc.__class__.__name__
                if recorder is not None:
                    recorder.fail(message)
                    item["runId"] = recorder.run_id
                item["error"] = message
                if attempt < limit:
                    delay = retry_delay(attempt)
                    item["status"] = "pending"
                    item["nextRetryAt"] = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
                    _write(job)
                    await _sleep(delay)
                    continue
                item["status"] = "dead"
                item["deadAt"] = _now()
                item["finishedAt"] = item["deadAt"]
                _write(job)
                break

    job["status"] = "done"
    job["finishedAt"] = _now()
    _write(job)
    return job


def claim_job(job_id: str) -> bool:
    """原子认领待执行任务：仅当库中状态仍为 pending 时改为 running，返回是否认领成功。

    条件 UPDATE 由数据库保证互斥：API 进程、worker 或多 worker 同时认领同一任务时只有一方成功。
    """
    _check_job_id(job_id)
    with db.session_scope() as session:
        result = session.execute(
            update(models.Job)
            .where(
                models.Job.id == job_id,
                models.Job.status == "pending",
                models.Job.kind != KIND_KB,
            )
            .values(status="running")
        )
        return cast(CursorResult[Any], result).rowcount == 1


def pending_job_ids(limit: int = 10) -> list[str]:
    """待执行任务 id（pending 且非知识库运维记录），按创建时间正序。"""
    if limit <= 0:
        return []
    stmt = (
        select(models.Job.id)
        .where(models.Job.status == "pending", models.Job.kind != KIND_KB)
        .order_by(models.Job.created_at.asc())
        .limit(limit)
    )
    with db.session_scope() as session:
        return list(session.scalars(stmt).all())


async def claim_and_run(
    job_id: str, rules: list[dict[str, Any]], *, email: str = "", settings: Any = None
) -> dict[str, Any] | None:
    """先原子认领再执行；已被其它执行者认领或状态不是 pending 时返回 None（不重复跑）。"""
    if not claim_job(job_id):
        return None
    return await run_job(job_id, rules, email=email, settings=settings)


async def process_next_job(
    rules: list[dict[str, Any]], *, settings: Any = None
) -> str | None:
    """认领并执行一条 pending 任务，返回其 jobId；当前没有待执行任务返回 None。"""
    for job_id in pending_job_ids():
        if not claim_job(job_id):
            continue
        try:
            await run_job(job_id, rules, settings=settings)
        except Exception:  # noqa: BLE001 - 单任务异常不阻断 worker 继续轮询
            logger.exception("后台执行任务异常：%s", job_id)
        return job_id
    return None


def list_dead_letters(limit: int = 50, owner: str | None = None) -> list[dict[str, Any]]:
    """跨任务汇总死信条目（重试耗尽的条目），按时间倒序；`owner` 非空时按归属过滤。"""
    out: list[dict[str, Any]] = []
    for job in _load_all():
        if not _visible(job, owner):
            continue
        for idx, it in enumerate(job.get("items") or []):
            if it.get("status") != "dead":
                continue
            out.append(
                {
                    "jobId": job["id"],
                    "index": idx,
                    "topic": it.get("topic") or "",
                    "attempts": int(it.get("attempts") or 0),
                    "error": it.get("error") or "",
                    "deadAt": it.get("deadAt") or job.get("updatedAt") or "",
                }
            )
    out.sort(key=lambda x: x.get("deadAt") or "", reverse=True)
    return out[: max(0, limit)]


def requeue_failed(job_id: str, *, owner: str | None = None) -> dict[str, Any]:
    """把任务里的失败/死信条目重置为待办，返回重排数量；供死信重放。"""
    job = load_job(job_id, owner=owner)
    if job is None:
        raise ValueError("任务不存在")
    if (job.get("kind") or "article") == KIND_KB:
        raise ValueError("知识库运维记录不支持重试")
    count = 0
    for it in job.get("items") or []:
        if it.get("status") in ("failed", "dead"):
            it["status"] = "pending"
            it["attempts"] = 0
            it["error"] = None
            for field in ("deadAt", "finishedAt", "nextRetryAt", "result", "draftPath", "title"):
                it.pop(field, None)
            count += 1
    if count == 0:
        raise ValueError("没有可重试的失败条目")
    job["status"] = "pending"
    job.pop("finishedAt", None)
    _write(job)
    return {"id": job["id"], "status": job["status"], "requeued": count}


def resume_job(job_id: str, *, owner: str | None = None) -> dict[str, Any]:
    """恢复中断任务：把非终态条目统一重置为 pending，等调用方重新 run_job。

    用于进程崩溃/重启后任务停在 running、条目停在 running 的场景（没有 failed/dead
    可重放时）。已完成/失败/死信条目保持原样，不会被重跑。
    """
    job = load_job(job_id, owner=owner)
    if job is None:
        raise ValueError("任务不存在")
    if (job.get("kind") or "article") == KIND_KB:
        raise ValueError("知识库运维记录不支持恢复重跑")
    count = 0
    for it in job.get("items") or []:
        status = it.get("status") or "pending"
        if status in ("running", "pending"):
            count += 1
            it["status"] = "pending"
            it.pop("nextRetryAt", None)
    if count == 0:
        raise ValueError("没有中断的条目可恢复")
    job["status"] = "pending"
    job.pop("finishedAt", None)
    _write(job)
    return {"id": job["id"], "status": job["status"], "resumed": count}


def unfinished_jobs() -> list[dict[str, Any]]:
    """重启后需要恢复的任务：状态非 done，或仍有未终结条目；按创建时间正序。

    知识库运维记录（kind=kb）是同步执行的，状态 failed 也算终态，不会被重启续跑。
    """
    out: list[dict[str, Any]] = []
    for job in _load_all():
        open_items = [
            it for it in (job.get("items") or []) if (it.get("status") or "pending") not in TERMINAL_ITEM
        ]
        kind = job.get("kind") or "article"
        status = job.get("status") or "pending"
        done_statuses = ("done", "failed") if kind == KIND_KB else ("done",)
        if status not in done_statuses or open_items:
            out.append(job)
    out.sort(key=lambda x: x.get("createdAt") or "")
    return out


def mark_interrupted_failed(job_id: str, reason: str) -> dict[str, Any]:
    """无法续跑时把中断条目记为 failed 并写明原因（任务收尾为 done，可用 retry 重排）。"""
    job = load_job(job_id)
    if job is None:
        raise ValueError("任务不存在")
    count = 0
    for it in job.get("items") or []:
        if (it.get("status") or "pending") not in TERMINAL_ITEM:
            it["status"] = "failed"
            it["error"] = reason
            it["finishedAt"] = _now()
            count += 1
    job["status"] = "done"
    job["finishedAt"] = _now()
    _write(job)
    return {"id": job_id, "status": "done", "failed": count, "error": reason}


async def recover_unfinished_jobs(
    rules: list[dict[str, Any]], *, settings: Any = None, include_pending: bool = True
) -> list[dict[str, Any]]:
    """启动自恢复：中断任务重置后逐个续跑；模型未配置时标记失败原因。

    单个任务异常不影响其它任务；已完成条目不会重跑。
    `include_pending=False` 只接管已中断（running）任务与知识库运维记录，pending 留给
    worker 轮询用条件 UPDATE 原子认领，避免多 worker 同时启动时重复执行同一任务。
    """
    from . import deepseek

    cfg = settings if settings is not None else deepseek.get_settings()
    results: list[dict[str, Any]] = []
    for job in unfinished_jobs():
        job_id = str(job.get("id") or "")
        kind = job.get("kind") or "article"
        if not include_pending and kind != KIND_KB and (job.get("status") or "pending") == "pending":
            continue
        if kind == KIND_KB:
            # 同步运维操作无法续跑：重启后统一标为失败，避免卡在 running
            try:
                rec = finish_kb_operation(
                    job_id, status="failed", duration_ms=0.0, error="服务重启，运维操作被中断"
                )
                results.append({"id": job_id, "status": rec.get("status"), "error": rec.get("error")})
            except Exception as exc:  # noqa: BLE001
                results.append({"id": job_id, "status": "error", "error": str(exc)})
            continue
        try:
            try:
                info = resume_job(job_id)
            except ValueError:
                # 条目都已终结、只是任务状态没收尾（崩溃发生在收尾前）：直接收敛
                job["status"] = "done"
                job["finishedAt"] = _now()
                _write(job)
                results.append({"id": job_id, "status": "done", "resumed": 0})
                continue
            if not getattr(cfg, "configured", False):
                out = mark_interrupted_failed(job_id, "服务重启后未配置模型密钥，中断任务未续跑")
                results.append({"id": job_id, **out})
                continue
            done = await run_job(job_id, rules, settings=cfg)
            results.append(
                {"id": job_id, "status": done.get("status"), "resumed": info.get("resumed", 0)}
            )
        except Exception as exc:  # noqa: BLE001 - 恢复失败的任务保留现场并继续其它任务
            logger.exception("启动恢复任务失败：%s", job_id)
            results.append({"id": job_id, "status": "error", "error": str(exc) or exc.__class__.__name__})
    return results


def stats(owner: str | None = None) -> dict[str, Any]:
    """队列指标：任务/条目状态计数、重试总次数、死信数与入队耗时 P95。

    `owner` 非空时只统计该用户与无主任务；入队耗时是进程级指标不做归属拆分。
    """
    jobs = [job for job in _load_all() if _visible(job, owner)]
    items = [it for job in jobs for it in (job.get("items") or [])]
    job_status = Counter((job.get("status") or "pending") for job in jobs)
    item_status = Counter((it.get("status") or "pending") for it in items)
    retries = sum(max(0, int(it.get("attempts") or 0) - 1) for it in items)
    samples = _enqueue_samples()
    return {
        "jobs": len(jobs),
        "jobStatus": dict(job_status),
        "items": {
            "total": len(items),
            "done": item_status.get("done", 0),
            "failed": item_status.get("failed", 0),
            "dead": item_status.get("dead", 0),
            "pending": item_status.get("pending", 0),
            "running": item_status.get("running", 0),
        },
        "retries": retries,
        "deadLetters": item_status.get("dead", 0),
        "enqueue": {
            "samples": len(samples),
            "p95Ms": _p95(samples),
            "avgMs": round(sum(samples) / len(samples), 2) if samples else 0.0,
        },
    }
