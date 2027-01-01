"""资源类路由：运行追踪、多 Agent 运行日志、反馈与最终版、草稿、风格画像、任务队列。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Query

from .. import (
    deepseek,
    drafts as drafts_store,
    feedback,
    jobs as jobs_store,
    runlog,
    style_profile,
    trace as trace_store,
)
from ..deps import AuthUserDep, EditorDep, EngineDep, enforce_user_quota, owner_scope
from ..schemas import (
    DeadLetterItem,
    DeadLetterListResponse,
    DraftItem,
    DraftListResponse,
    DraftsSaveRequest,
    FeedbackRequest,
    FeedbackResponse,
    FeedbackSummary,
    FinalDetail,
    FinalListResponse,
    FinalVersion,
    JobCreateRequest,
    JobCreateResponse,
    JobDetail,
    JobListResponse,
    JobResumeResponse,
    JobRetryResponse,
    JobSummary,
    RunListResponse,
    RunStatsResponse,
    RunSummary,
    SaveFinalRequest,
    TraceListResponse,
    TraceRun,
)
from ..services.queue import ensure_job_visible

router = APIRouter()


# ---------- 运行追踪（Run / Step Trace）----------


@router.get("/api/traces", response_model=TraceListResponse)
def list_traces(user: AuthUserDep, limit: int = Query(default=20, ge=1, le=100)) -> TraceListResponse:
    """最近 N 次成稿流水线运行（摘要，按时间倒序）；只返回本人与无主历史记录（admin 看全部）。"""
    runs = [
        TraceRun(**x)
        for x in trace_store.list_runs(limit=limit, owner=owner_scope(user))
    ]
    return TraceListResponse(total=len(runs), items=runs)


@router.get("/api/traces/{run_id}")
def get_trace(run_id: str, user: AuthUserDep) -> dict:
    """一次运行的完整步骤（含每步耗时与摘要）；看不到不属于自己的记录（404）。"""
    try:
        record = trace_store.load_run(run_id, owner=owner_scope(user))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if record is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    return record


# ---------- 多 Agent 运行日志（JSONL 落盘 + runId 查询 + 指标聚合）----------


@router.get("/api/runs", response_model=RunListResponse)
def list_agent_runs(user: AuthUserDep, limit: int = Query(default=20, ge=1, le=100)) -> RunListResponse:
    """最近 N 次多 Agent 运行摘要（按开始时间倒序）；只返回本人与无主历史记录（admin 看全部）。"""
    items = [
        RunSummary(**x)
        for x in runlog.list_runs(limit=limit, owner=owner_scope(user))
    ]
    return RunListResponse(total=len(items), items=items)


@router.get("/api/runs/stats", response_model=RunStatsResponse)
def agent_run_stats(user: AuthUserDep) -> RunStatsResponse:
    """多 Agent 运行聚合指标（按归属过滤）：采纳率、平均轮次/耗时、token、分布。"""
    return RunStatsResponse(**runlog.stats(owner=owner_scope(user)))


@router.get("/api/runs/{run_id}")
def get_agent_run(run_id: str, user: AuthUserDep) -> dict:
    """一次多 Agent 运行的完整记录：头部信息 + 事件流 + 收尾汇总；非本人记录 404。"""
    try:
        record = runlog.load_run(run_id, owner=owner_scope(user))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if record is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    return record


# ---------- 成稿反馈与最终版（P3 闭环） ----------


@router.post("/api/feedback", response_model=FeedbackResponse)
def create_feedback(req: FeedbackRequest, user: EditorDep) -> FeedbackResponse:
    """对一版成稿点👍/👎；只记录，不影响生成；归属记当前登录用户。"""
    try:
        entry = feedback.record_feedback(
            req.rating,
            title=req.title, platform=req.platform, style=req.style,
            mode=req.mode, session_id=req.sessionId, instruction=req.instruction,
            note=req.note, owner=user.email,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return FeedbackResponse(id=entry["id"], at=entry["at"], rating=entry["rating"])


@router.get("/api/feedback/summary", response_model=FeedbackSummary)
def feedback_summary(user: AuthUserDep) -> FeedbackSummary:
    """反馈汇总（按归属过滤，admin 看全局）：好评率与按平台/模式的拆分。"""
    return FeedbackSummary(**feedback.summary(owner=owner_scope(user)))


@router.post("/api/final", response_model=FinalDetail)
def create_final(req: SaveFinalRequest, user: EditorDep) -> FinalDetail:
    """把当前这一版保存为最终版（可发布版），归属记当前登录用户。"""
    payload = req.model_dump()
    payload["article"] = req.article
    payload["sources"] = [s.model_dump() for s in req.sources]
    try:
        record = feedback.save_final(payload, owner=user.email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return FinalDetail(**record)


@router.get("/api/final", response_model=FinalListResponse)
def list_finals(user: AuthUserDep) -> FinalListResponse:
    """列出最终版（摘要，按保存时间倒序）；只返回本人与无主历史记录（admin 看全部）。"""
    items = [FinalVersion(**x) for x in feedback.list_finals(owner=owner_scope(user))]
    return FinalListResponse(total=len(items), items=items)


@router.get("/api/final/{final_id}", response_model=FinalDetail)
def get_final(final_id: str, user: AuthUserDep) -> FinalDetail:
    """读取最终版全文；不属于当前用户返回 404（admin 可看全部）。"""
    record = feedback.get_final(final_id, owner=owner_scope(user))
    if record is None:
        raise HTTPException(status_code=404, detail="最终版不存在")
    return FinalDetail(**record)


# ---------- 草稿：按登录用户隔离持久化 ----------


@router.get("/api/drafts", response_model=DraftListResponse)
def list_drafts(user: AuthUserDep) -> DraftListResponse:
    """当前登录用户的草稿列表（按时间倒序，最多 5 篇）。"""
    items = [DraftItem(**d) for d in drafts_store.load_drafts(user.email)]
    return DraftListResponse(total=len(items), items=items)


@router.put("/api/drafts", response_model=DraftListResponse)
def put_drafts(req: DraftsSaveRequest, user: EditorDep) -> DraftListResponse:
    """整份覆盖当前用户的草稿列表（viewer 只读，403）。"""
    payload = [d.model_dump() for d in req.drafts]
    try:
        saved = drafts_store.save_drafts(user.email, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    items = [DraftItem(**d) for d in saved]
    return DraftListResponse(total=len(items), items=items)


@router.delete("/api/drafts/{draft_id}", response_model=DraftListResponse)
def delete_draft(draft_id: str, user: EditorDep) -> DraftListResponse:
    """删除一篇草稿（幂等：不存在也返回剩余列表）；viewer 只读，403。"""
    try:
        remaining = drafts_store.delete_draft(user.email, draft_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    items = [DraftItem(**d) for d in remaining]
    return DraftListResponse(total=len(items), items=items)


# ---------- 账号风格画像（按平台） ----------


@router.get("/api/style-profile")
def style_profile_list() -> dict:
    """列出各平台的账号画像摘要（统计约定 + 待确认/已生效的文风）。"""
    return {
        "updated": style_profile.load().get("updated", ""),
        "platforms": {
            "wechat": style_profile.meta("wechat"),
            "xhs": style_profile.meta("xhs"),
        },
    }


@router.post("/api/style-profile/{platform}/approve")
def style_profile_approve(platform: str, user: EditorDep) -> dict:
    """人工确认待审文风：pending → active，确认后才进提示词。"""
    if platform not in ("wechat", "xhs"):
        raise HTTPException(status_code=400, detail="未知平台")
    try:
        profile = style_profile.approve(platform)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"platform": platform, "status": profile.get("status", ""), "persona": profile.get("persona", "")}


@router.post("/api/style-profile/{platform}/reject")
def style_profile_reject(platform: str, user: EditorDep, clear: bool = True) -> dict:
    """驳回待审文风：默认清空 persona；clear=false 只保留待审状态。"""
    if platform not in ("wechat", "xhs"):
        raise HTTPException(status_code=400, detail="未知平台")
    try:
        profile = style_profile.reject(platform, clear=clear)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"platform": platform, "status": profile.get("status", ""), "persona": profile.get("persona", "")}


# ---------- 任务队列（批量成稿） ----------


@router.post("/api/jobs", response_model=JobCreateResponse)
async def create_job(
    req: JobCreateRequest,
    engine: EngineDep,
    user: EditorDep,
    background_tasks: BackgroundTasks,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JobCreateResponse:
    """提交一批选题，后台逐个排队成稿；立即返回 jobId，进度用 GET /api/jobs/{id} 查。

    带 Idempotency-Key 头时同一请求重复提交只建一条任务并返回原任务（replayed=true）；
    同键不同参数返回 400。
    """
    enforce_user_quota(user, "jobs")
    if not deepseek.get_settings().configured:
        raise HTTPException(status_code=503, detail="未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")
    try:
        job = jobs_store.create_job(
            req.topics, platform=req.platform, style=req.style, auto_revise=req.autoRevise,
            word_limit=req.wordLimit, idempotency_key=idempotency_key, owner=user.email,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    replayed = bool(job.get("replayed"))
    if not replayed:
        async def _run() -> None:
            await jobs_store.run_job(job["id"], engine[0], email=user.email)

        background_tasks.add_task(_run)
    return JobCreateResponse(
        id=job["id"], status=job["status"], items=job["items"], replayed=replayed
    )


@router.get("/api/jobs", response_model=JobListResponse)
def list_jobs(user: AuthUserDep, limit: int = Query(default=20, ge=1, le=100)) -> JobListResponse:
    """最近任务列表（摘要，按创建时间倒序）；只返回本人与无主历史任务（admin 看全部）。"""
    items = [
        JobSummary(**x)
        for x in jobs_store.list_jobs(limit=limit, owner=owner_scope(user))
    ]
    return JobListResponse(total=len(items), items=items)


@router.get("/api/jobs/stats")
def get_job_stats(user: AuthUserDep) -> dict:
    """队列指标（按归属过滤）：任务/条目状态计数、重试次数、死信数；入队耗时为全局。"""
    return jobs_store.stats(owner=owner_scope(user))


@router.get("/api/jobs/dead", response_model=DeadLetterListResponse)
def list_dead_letters(user: AuthUserDep, limit: int = Query(default=50, ge=1, le=200)) -> DeadLetterListResponse:
    """死信列表（按归属过滤）：重试耗尽仍失败的条目（含异常原因与尝试次数）。"""
    items = [DeadLetterItem.model_validate(item) for item in jobs_store.list_dead_letters(limit=limit, owner=owner_scope(user))]
    return DeadLetterListResponse(total=len(items), items=items)


@router.get("/api/jobs/{job_id}", response_model=JobDetail)
def get_job(job_id: str, user: AuthUserDep) -> JobDetail:
    """任务详情：每条选题的状态、runId、结果摘要；不属于当前用户返回 404（admin 可看全部）。"""
    try:
        job = jobs_store.load_job(job_id, owner=owner_scope(user))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return JobDetail(
        id=job["id"],
        platform=job.get("platform", "wechat"),
        style=job.get("style", "auto"),
        status=job.get("status", "pending"),
        createdAt=job.get("createdAt", ""),
        items=job.get("items", []),
    )


@router.post("/api/jobs/{job_id}/retry", response_model=JobRetryResponse)
async def retry_job(
    job_id: str,
    engine: EngineDep,
    user: EditorDep,
    background_tasks: BackgroundTasks,
) -> JobRetryResponse:
    """死信重放：把失败/死信条目重置为待办并在后台重跑（已完成条目跳过）；他人任务 404。"""
    if not deepseek.get_settings().configured:
        raise HTTPException(status_code=503, detail="未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")
    scope = owner_scope(user)
    ensure_job_visible(job_id, scope)
    try:
        out = jobs_store.requeue_failed(job_id, owner=scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def _run() -> None:
        await jobs_store.run_job(job_id, engine[0], email=user.email)

    background_tasks.add_task(_run)
    return JobRetryResponse(id=out["id"], status=out["status"], requeued=out["requeued"])


@router.post("/api/jobs/{job_id}/resume", response_model=JobResumeResponse)
async def resume_job(
    job_id: str,
    engine: EngineDep,
    user: EditorDep,
    background_tasks: BackgroundTasks,
) -> JobResumeResponse:
    """恢复中断任务：把非终态条目重置为待办并在后台续跑（已完成条目跳过）；他人任务 404。"""
    if not deepseek.get_settings().configured:
        raise HTTPException(status_code=503, detail="未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")
    scope = owner_scope(user)
    ensure_job_visible(job_id, scope)
    try:
        out = jobs_store.resume_job(job_id, owner=scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def _run() -> None:
        await jobs_store.run_job(job_id, engine[0], email=user.email)

    background_tasks.add_task(_run)
    return JobResumeResponse(id=out["id"], status=out["status"], resumed=out["resumed"])
