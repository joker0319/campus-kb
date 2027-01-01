"""内容助手 API（RAG 知识库 + Agent）。

只做薄封装：规则加载与校验逻辑全部复用 checker.py，
本文件不写任何校验规则。跨域放行 Vite 开发端口（5173）。

启动（在 campus-kb/ 下）：
  uv run uvicorn api.main:app --reload --port 8000
"""

import asyncio
import hmac
import json
import logging
import os
import sys
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import BackgroundTasks, Depends, FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse

# checker.py 与 api/ 同级，保证 uvicorn 任意 cwd 启动都能导入
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import checker  # noqa: E402  # sys.path 调整必须在前
from . import agent  # noqa: E402
from . import approvals  # noqa: E402
from . import archive  # noqa: E402
from . import audit  # noqa: E402
from . import backup as backup_store  # noqa: E402
from . import auth  # noqa: E402
from . import db as db_store  # noqa: E402
from . import deepseek  # noqa: E402
from .compose import (
    _prepare as compose_prepare,
    compose_article,
    compose_article_stream,
    normalize_outline,
    plan_outline,
    revise_article,
    revise_section,
    revise_outline,
)  # noqa: E402
from . import docx_io  # noqa: E402
from . import drafts as drafts_store  # noqa: E402
from . import jobs as jobs_store  # noqa: E402
from . import kb as kb_store  # noqa: E402
from . import mail  # noqa: E402
from . import ratelimit  # noqa: E402
from . import feedback  # noqa: E402
from . import figures  # noqa: E402
from . import memory  # noqa: E402
from . import multi_agent  # noqa: E402
from . import pipeline  # noqa: E402
from . import retention  # noqa: E402
from . import runlog  # noqa: E402
from . import search as corpus_search  # noqa: E402
from . import skill_registry  # noqa: E402
from . import skills as skill_services  # noqa: E402
from . import style_profile  # noqa: E402
from . import telemetry  # noqa: E402
from . import trace as trace_store  # noqa: E402
from . import users as users_store  # noqa: E402

from .schemas import (  # noqa: E402
    OutlineRequest,
    OutlineReviseRequest,
    AgentRequest,
    AgentResponse,
    AgentsResponse,
    MultiAgentResponse,
    ApprovalDecisionRequest,
    ApprovalListResponse,
    ApprovalOut,
    ArchiveArticleResponse,
    ArchiveResponse,
    AuditEventOut,
    AuditListResponse,
    AuthCodeRequest,
    AuthCodeResponse,
    AuthMeResponse,
    AuthSession,
    AuthVerifyRequest,
    ChatRequest,
    ChatResponse,
    ComposeRequest,
    ComposeResponse,
    Counts,
    DraftItem,
    DraftListResponse,
    DeadLetterItem,
    DeadLetterListResponse,
    JobCreateRequest,
    JobCreateResponse,
    JobDetail,
    JobListResponse,
    JobRetryResponse,
    JobResumeResponse,
    JobSummary,
    KbDocDetail,
    KbDocListResponse,
    KbDocSaveRequest,
    KbDocSaveResponse,
    KbDocSummary,
    KbOperationListResponse,
    KbOperationOut,
    KbRebuildRequest,
    KbRebuildResponse,
    KbRollbackResponse,
    KbSnapshotCreateRequest,
    KbSnapshotCreateResponse,
    KbSnapshotListResponse,
    KbSnapshotOut,
    MaintenanceBackupRequest,
    MaintenanceBackupResponse,
    MaintenanceRunRequest,
    MaintenanceRunResponse,
    SkillRunRequest,
    DraftsSaveRequest,
    ExportDocxRequest,
    FeedbackRequest,
    FeedbackResponse,
    FeedbackSummary,
    FinalDetail,
    FinalListResponse,
    FinalVersion,
    SaveFinalRequest,
    SessionDetail,
    SessionListResponse,
    SessionRenameRequest,
    SessionSummary,
    Finding,
    PipelineRequest,
    RunListResponse,
    RunStatsResponse,
    RunSummary,
    TraceListResponse,
    TraceRun,
    ReviewFileResponse,
    ReviewRequest,
    ReviewResponse,
    ReviseRequest,
    ReviseResponse,
    RuleOut,
    RulesResponse,
    SkillNewsRequest,
    SkillPlanRequest,
    SkillSpeechRequest,
    UserListResponse,
    UserOut,
    UserRoleRequest,
)

# 本地没配 CAMPUS_AUTH_SECRET 时，把随机密钥落进 .env：否则每次重启旧登录 token 全失效，
# 用户正用着就弹「请先登录后再使用」。生产环境由部署注入环境变量，不会触发。
auth.ensure_secret_persisted()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    telemetry.configure_logging()
    telemetry.log_event(logger, logging.INFO, "app.startup", dataDir=str(db_store.data_dir()))
    # 空库启动自动建表；已有库不动。需要版本化迁移时在 campus-kb/ 下跑 `alembic upgrade head`
    db_store.init_db()
    # 启动自恢复：上次进程中断的任务（running/pending）在后台续跑，不阻塞服务启动
    recover_task = None
    if jobs_store.unfinished_jobs():
        rules, _skipped = checker.load_rules()
        recover_task = asyncio.create_task(jobs_store.recover_unfinished_jobs(rules))
    try:
        yield
    finally:
        if recover_task is not None and not recover_task.done():
            recover_task.cancel()
            with suppress(asyncio.CancelledError):
                await recover_task
        telemetry.log_event(logger, logging.INFO, "app.shutdown")


app = FastAPI(
    title="内容助手 API",
    description="RAG 知识库 + Agent 助手 → 生成可溯源公众号文章；规范校验为其中一项功能",
    version="0.2.0",
    lifespan=_lifespan,
)

# 默认放行：本地 dev（5173）与线上同源部署都要能调；allow_credentials=False。
# Docker 部署时后端不对外暴露端口，公网只能经 nginx（已加 Basic Auth 与限流）。
# 若需要收紧，设置 CAMPUS_ALLOW_ORIGINS="https://your-domain.com,http://127.0.0.1:5173"。
_allowed_origins = [
    origin.strip()
    for origin in os.environ.get("CAMPUS_ALLOW_ORIGINS", "*").split(",")
    if origin.strip()
] or ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

# 请求 ID / 访问日志 / HTTP 指标（纯 ASGI 中间件；后注册者最先执行，覆盖 CORS 预检）
app.add_middleware(telemetry.RequestContextMiddleware)


def get_engine() -> tuple[list[dict], list[str]]:
    """规则集启动后不变；FastAPI 依赖默认按调用缓存（lru_cache 语义）。"""
    return checker.load_rules()


EngineDep = Annotated[tuple[list[dict], list[str]], Depends(get_engine)]


def _bearer(request: Request) -> str | None:
    """从 Authorization: Bearer <token> 取 token；缺失或格式不对返回 None。"""
    raw = request.headers.get("authorization", "")
    prefix = "bearer "
    if raw[: len(prefix)].lower() != prefix:
        return None
    return raw[len(prefix) :].strip() or None


def require_user(request: Request) -> str:
    """成稿/Agent 接口的登录校验：返回登录邮箱，未登录 401。"""
    email = auth.token_email(_bearer(request) or "")
    if not email:
        raise HTTPException(status_code=401, detail="请先登录后再使用")
    return email


UserDep = Annotated[str, Depends(require_user)]


@dataclass(frozen=True)
class AuthUser:
    """已登录用户 + 当前角色（角色以 users 表为准，不信任 token 里的旧声明）。"""

    email: str
    role: str


def current_user(request: Request) -> AuthUser:
    email = require_user(request)
    return AuthUser(email=email, role=users_store.get_role(email))


AuthUserDep = Annotated[AuthUser, Depends(current_user)]


def require_role(*allowed: str) -> Callable[[Request], AuthUser]:
    """角色依赖工厂：未登录 401；已登录但角色不在允许集合返回 403。"""
    allowed_set = frozenset(allowed)

    def dependency(request: Request) -> AuthUser:
        user = current_user(request)
        if user.role not in allowed_set:
            raise HTTPException(status_code=403, detail="当前角色无权访问该接口")
        return user

    return dependency


AdminDep = Annotated[AuthUser, Depends(require_role("admin"))]
EditorDep = Annotated[AuthUser, Depends(require_role("admin", "editor"))]


def require_metrics(request: Request) -> None:
    """指标端点鉴权：配置 CAMPUS_METRICS_TOKEN 时只认令牌；未配置时要求 admin 登录。"""
    token = os.environ.get("CAMPUS_METRICS_TOKEN", "").strip()
    if token:
        provided = request.headers.get("x-metrics-token", "").strip()
        auth_header = request.headers.get("authorization", "")
        if not provided and auth_header[:7].lower() == "bearer ":
            provided = auth_header[7:].strip()
        if provided and hmac.compare_digest(provided.encode("utf-8"), token.encode("utf-8")):
            return
        raise HTTPException(status_code=401, detail="指标访问令牌无效")
    user = current_user(request)
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="当前角色无权访问该接口")


def _owner_scope(user: AuthUser) -> str | None:
    """归属过滤范围：admin 看全部（None）；其余用户只看自己与无主历史记录。"""
    return None if user.role == "admin" else user.email


def _session_guard(session_id: str, user: AuthUser) -> None:
    """会话归属校验：属于他人返回 403；无主历史会话允许访问（写入时认领）。"""
    if user.role == "admin":
        return
    owner = memory.owner_of(session_id)
    if owner is not None and owner != user.email:
        raise HTTPException(status_code=403, detail="无权访问该会话")


def _source_by_id() -> dict[str, str]:
    """规则 id → 所属规范文件名与章节（rules/*.json 的顶层 source）。"""
    out: dict[str, str] = {}
    for p in sorted(checker.RULES_DIR.glob("*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        for r in data.get("rules", []):
            out[r["id"]] = data.get("source", p.stem)
    return out


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


# ---------- 登录（邮箱验证码）----------


def _enforce_rate_limit(request: Request, bucket: str) -> None:
    """接口级滑动窗口限流（按客户端 IP）；超限抛 429 并带 Retry-After。"""
    retry_after = ratelimit.hit(bucket, ratelimit.client_ip(request))
    if retry_after is not None:
        seconds = int(retry_after)
        raise HTTPException(
            status_code=429,
            detail=f"请求过于频繁，请 {seconds} 秒后再试",
            headers={"Retry-After": str(seconds)},
        )


@app.post("/api/auth/code", response_model=AuthCodeResponse)
def auth_code(req: AuthCodeRequest, request: Request) -> AuthCodeResponse:
    """获取邮箱登录验证码。开发环境把验证码放在 dev_code 里回显，便于本地联调。"""
    _enforce_rate_limit(request, "auth_code")
    try:
        result = auth.request_code(req.email)
    except mail.MailError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=429 if "频繁" in str(exc) else 400, detail=str(exc)) from exc
    return AuthCodeResponse(**result)


@app.post("/api/auth/verify", response_model=AuthSession)
def auth_verify(req: AuthVerifyRequest, request: Request) -> AuthSession:
    """校验验证码，签发带角色的登录 token（首次登录自动建用户）。"""
    _enforce_rate_limit(request, "auth_verify")
    try:
        token, expires_at = auth.verify_code(req.email, req.code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AuthSession(
        email=req.email.strip().lower(),
        role=auth.token_role(token) or users_store.DEFAULT_ROLE,
        token=token,
        expiresAt=expires_at,
        dev=auth.dev_mode(),
    )


@app.get("/api/auth/me", response_model=AuthMeResponse)
def auth_me(user: AuthUserDep) -> AuthMeResponse:
    """当前登录态（含当前角色）；token 无效、过期返回 401。"""
    return AuthMeResponse(email=user.email, role=user.role)


@app.post("/api/auth/logout")
def auth_logout() -> dict[str, bool]:
    """无状态 token：登出由前端丢弃本地 token，这里只给一个成功应答。"""
    return {"ok": True}


# ---------- 用户与角色管理（仅 admin）----------


@app.get("/api/admin/users", response_model=UserListResponse)
def admin_list_users(_admin: AdminDep) -> UserListResponse:
    rows = users_store.list_users()
    return UserListResponse(total=len(rows), users=[UserOut(**row) for row in rows])


@app.post("/api/admin/users/{email}/role", response_model=UserOut)
def admin_set_user_role(email: str, req: UserRoleRequest, _admin: AdminDep) -> UserOut:
    """改用户角色，立即生效（鉴权按 users 表当前角色判定）；不允许降级最后一名管理员。"""
    try:
        row = users_store.set_role(email, req.role)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return UserOut(**row)


# ---------- destructive 工具调用审批（仅 admin，T1.3）----------


@app.get("/api/admin/approvals", response_model=ApprovalListResponse)
def admin_list_approvals(
    _admin: AdminDep,
    status: str | None = Query(
        default=None, pattern="^(pending|approved|rejected|consumed|expired)$"
    ),
    limit: int = Query(default=50, ge=1, le=200),
) -> ApprovalListResponse:
    """列出 destructive 级 MCP 工具调用的审批单（最近优先，可按状态过滤）。"""
    rows = approvals.list_approvals(status=status, limit=limit)
    return ApprovalListResponse(total=len(rows), items=[ApprovalOut(**row) for row in rows])


@app.post("/api/admin/approvals/{approval_id}/approve", response_model=ApprovalOut)
def admin_approve_tool_call(
    approval_id: str, _admin: AdminDep, req: ApprovalDecisionRequest | None = None
) -> ApprovalOut:
    """审批通过：pending → approved；原调用主体以相同参数重调时执行一次。"""
    try:
        row = approvals.approve(approval_id, _admin.email, reason=req.reason if req else "")
    except approvals.ApprovalNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except approvals.ApprovalConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ApprovalOut(**row)


@app.post("/api/admin/approvals/{approval_id}/reject", response_model=ApprovalOut)
def admin_reject_tool_call(
    approval_id: str, _admin: AdminDep, req: ApprovalDecisionRequest | None = None
) -> ApprovalOut:
    """驳回：pending → rejected；被驳回的审批单不能再用于执行。"""
    try:
        row = approvals.reject(approval_id, _admin.email, reason=req.reason if req else "")
    except approvals.ApprovalNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except approvals.ApprovalConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ApprovalOut(**row)


# ---------- 工具调用审计（仅 admin，T1.2）----------


@app.get("/api/admin/audit", response_model=AuditListResponse)
def admin_list_audit(
    _admin: AdminDep,
    action: str | None = Query(default=None, max_length=80),
    status: str | None = Query(default=None, pattern="^(ok|error|denied)$"),
    actor: str | None = Query(default=None, max_length=120, description="调用主体（模糊匹配）"),
    tool: str | None = Query(default=None, max_length=80, description="工具名（模糊匹配）"),
    risk: str | None = Query(default=None, pattern="^(read|write|destructive)$"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> AuditListResponse:
    """分页查询审计事件（默认全部 action，可传 action=tool.call 只看工具调用）。"""
    total, rows = audit.list_events(
        action=action,
        status=status,
        actor=actor,
        tool=tool,
        risk=risk,
        limit=limit,
        offset=offset,
    )
    return AuditListResponse(total=total, items=[AuditEventOut(**row) for row in rows])


# ---------- 知识库在线运维（仅 admin，T1.4）----------


@app.get("/api/admin/kb/docs", response_model=KbDocListResponse)
def admin_list_kb_docs(
    _admin: AdminDep,
    scope: str = Query(default="public", pattern="^(public|internal|all)$"),
) -> KbDocListResponse:
    """列出语料文档（默认公开档；scope=all 含内部档案）。"""
    try:
        rows = kb_store.list_docs(scope)
    except kb_store.KbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return KbDocListResponse(total=len(rows), items=[KbDocSummary(**row) for row in rows])


@app.get("/api/admin/kb/docs/{name}", response_model=KbDocDetail)
def admin_read_kb_doc(name: str, _admin: AdminDep) -> KbDocDetail:
    """读取单个语料文档全文。"""
    try:
        row = kb_store.read_doc(name)
    except kb_store.KbNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except kb_store.KbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return KbDocDetail(**row)


@app.put("/api/admin/kb/docs/{name}", response_model=KbDocSaveResponse)
def admin_save_kb_doc(name: str, req: KbDocSaveRequest, _admin: AdminDep) -> KbDocSaveResponse:
    """新建或更新语料文档：原子写盘并清检索缓存，改动下一次检索即可见。"""
    try:
        res = kb_store.save_doc(name, req.content, actor=_admin.email)
    except kb_store.KbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return KbDocSaveResponse(**res)


@app.delete("/api/admin/kb/docs/{name}")
def admin_delete_kb_doc(name: str, _admin: AdminDep) -> dict:
    """删除语料文档（仅 admin；MCP 侧对应 destructive 工具有人工审批）。"""
    try:
        return kb_store.delete_doc(name, actor=_admin.email)
    except kb_store.KbNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except kb_store.KbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/admin/kb/rebuild", response_model=KbRebuildResponse)
def admin_rebuild_kb(_admin: AdminDep, req: KbRebuildRequest | None = None) -> KbRebuildResponse:
    """清空并全量重建检索索引（分块 / BM25 / 可选向量），返回各 scope 统计与耗时。"""
    try:
        res = kb_store.rebuild_index(
            actor=_admin.email, warm_vectors=req.warmVectors if req else True
        )
    except kb_store.KbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return KbRebuildResponse(**res)


@app.get("/api/admin/kb/snapshots", response_model=KbSnapshotListResponse)
def admin_list_kb_snapshots(_admin: AdminDep) -> KbSnapshotListResponse:
    """列出知识库快照（最新在前）。"""
    rows = kb_store.list_snapshots()
    return KbSnapshotListResponse(total=len(rows), items=[KbSnapshotOut(**row) for row in rows])


@app.post("/api/admin/kb/snapshots", response_model=KbSnapshotCreateResponse)
def admin_create_kb_snapshot(
    _admin: AdminDep, req: KbSnapshotCreateRequest | None = None
) -> KbSnapshotCreateResponse:
    """创建知识库快照（语料正文打包为 zip，带 sha256 清单）。"""
    try:
        res = kb_store.create_snapshot(req.label if req else "", actor=_admin.email)
    except kb_store.KbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return KbSnapshotCreateResponse(**res)


@app.post("/api/admin/kb/snapshots/{snapshot_id}/rollback", response_model=KbRollbackResponse)
def admin_rollback_kb_snapshot(snapshot_id: str, _admin: AdminDep) -> KbRollbackResponse:
    """回滚到指定快照：先自动备份当前状态，再整体替换语料正文。"""
    try:
        res = kb_store.rollback_snapshot(snapshot_id, actor=_admin.email)
    except kb_store.KbNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except kb_store.KbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return KbRollbackResponse(**res)


@app.get("/api/admin/kb/operations", response_model=KbOperationListResponse)
def admin_list_kb_operations(
    _admin: AdminDep,
    action: str | None = Query(default=None, max_length=60),
    limit: int = Query(default=50, ge=1, le=200),
) -> KbOperationListResponse:
    """知识库运维操作记录（含操作耗时、状态与结果，最新在前）。"""
    rows = kb_store.list_operations(limit=limit, action=action or "")
    items: list[KbOperationOut] = []
    for row in rows:
        raw_result = row.get("result")
        items.append(
            KbOperationOut(
                id=str(row.get("id") or ""),
                action=str(row.get("action") or ""),
                target=str(row.get("target") or ""),
                actor=str(row.get("actor") or ""),
                status=str(row.get("status") or ""),
                createdAt=str(row.get("createdAt") or ""),
                finishedAt=str(row.get("finishedAt") or ""),
                durationMs=float(row.get("durationMs") or 0.0),
                result=raw_result if isinstance(raw_result, dict) else {},
                error=str(row.get("error") or ""),
            )
        )
    return KbOperationListResponse(total=len(items), items=items)


# ---------- 数据保留与维护（仅 admin，T2.2）----------


@app.get("/api/admin/maintenance/policy")
def admin_maintenance_policy(_admin: AdminDep) -> dict[str, Any]:
    """当前数据保留策略（traces/runs、jobs、audit、快照、日志与轮转配置）。"""
    return retention.policy()


@app.post("/api/admin/maintenance/run", response_model=MaintenanceRunResponse)
def admin_run_maintenance(
    _admin: AdminDep, req: MaintenanceRunRequest | None = None
) -> MaintenanceRunResponse:
    """按策略执行一次数据清理；`dryRun` 只统计不删除，可按 `targets` 指定子集。"""
    dry_run = bool(req.dryRun) if req else False
    targets = req.targets if req else None
    try:
        report = retention.run_cleanup(targets=targets, dry_run=dry_run, actor=_admin.email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return MaintenanceRunResponse(**report)


@app.post("/api/admin/maintenance/backup", response_model=MaintenanceBackupResponse)
def admin_run_backup(
    _admin: AdminDep, req: MaintenanceBackupRequest | None = None
) -> MaintenanceBackupResponse:
    """立即生成一份数据库备份（默认保留最近 10 份普通快照），与 cron 使用同一实现。"""
    try:
        info = backup_store.backup_database(
            label=req.label if req else "",
            keep=req.keep if req else backup_store.DEFAULT_KEEP,
        )
    except backup_store.BackupError as exc:
        raise HTTPException(status_code=500, detail=f"备份失败：{exc}") from exc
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


def _alert_inputs() -> dict[str, float]:
    """告警评估需要的 DB / 磁盘输入：死信数、数据盘使用率。"""
    inputs: dict[str, float] = {
        "diskUsedPercent": telemetry.disk_usage_percent(db_store.data_dir()),
    }
    try:
        stats = jobs_store.stats()
        inputs["jobDeadLetters"] = float(stats.get("deadLetters") or 0)
    except Exception:  # 指标接口不能因统计查询失败而不可用
        logger.warning("读取任务统计失败，死信告警按 0 处理", exc_info=True)
    return inputs


@app.get("/api/metrics")
def api_metrics(
    request: Request,
    _verified: Annotated[None, Depends(require_metrics)],
    format: Literal["prometheus", "json"] | None = Query(default=None),
) -> Response:
    """指标与告警端点：默认 Prometheus 文本，`?format=json` 或 Accept: application/json 返回 JSON。"""
    alerts = telemetry.evaluate_alerts(_alert_inputs())
    telemetry.log_alert_transitions(alerts)
    chosen = format or (
        "json" if "application/json" in request.headers.get("accept", "").lower() else "prometheus"
    )
    headers = {"Cache-Control": "no-store"}
    if chosen == "json":
        payload = {
            "metrics": telemetry.snapshot(),
            "alerts": alerts,
            "thresholds": telemetry.thresholds(),
            "windowStats": telemetry.window_stats(),
        }
        return Response(
            content=json.dumps(payload, ensure_ascii=False),
            media_type="application/json",
            headers=headers,
        )
    return Response(
        content=telemetry.prometheus_text(alerts=alerts),
        media_type="text/plain; version=0.0.4; charset=utf-8",
        headers=headers,
    )


@app.get("/api/rules")
def list_rules(engine: EngineDep) -> RulesResponse:
    rules, skipped = engine
    sources = _source_by_id()
    out = [
        RuleOut(
            id=r["id"],
            category=r["category"],
            severity=r["severity"],
            type=r["type"],
            desc=r["desc"],
            suggestion=r.get("suggestion", ""),
            source=sources.get(r["id"], ""),
            file=sources.get(r["id"], "").split("｜")[0],
        )
        for r in rules
    ]
    return RulesResponse(total=len(out), skipped=skipped, rules=out)


def to_findings(findings: list[dict]) -> tuple[list[Finding], Counts]:
    """引擎 finding → API Finding + 计数；稳定 key 的规则集中在一处。"""
    seen: Counter = Counter()
    out: list[Finding] = []
    for f in findings:
        seen[(f["rule_id"], f["line"])] += 1
        n = seen[(f["rule_id"], f["line"])]
        # 同规则同线多次命中（如一段里错多个词）追加 -2/-3
        key = f"{f['rule_id']}@{f['line']}" if n == 1 else f"{f['rule_id']}@{f['line']}-{n}"
        out.append(Finding(
            key=key,
            ruleId=f["rule_id"],
            severity=f["severity"],
            line=f["line"],
            message=f["message"],
            excerpt=f["excerpt"],
            suggestion=f.get("suggestion", ""),
            hit=f.get("hit", ""),
        ))
    sev = Counter(f["severity"] for f in findings)
    return out, Counts(
        total=len(findings),
        error=sev["error"],
        warn=sev["warn"],
        info=sev["info"],
    )


@app.post("/api/review")
def review(req: ReviewRequest, engine: EngineDep) -> ReviewResponse:
    rules, _skipped = engine
    findings = checker.run(req.content, rules, mode=req.mode)
    applied = sum(1 for r in rules if not r.get("context") or req.mode == "submission")
    out, counts = to_findings(findings)
    return ReviewResponse(findings=out, counts=counts, ruleCount=applied)


@app.get("/api/search")
def search(
    q: Annotated[str, Query(min_length=1, max_length=100, description="关键词或自然语言提问")],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    mode: Annotated[
        str, Query(description="hybrid / keyword / semantic / strict")
    ] = "hybrid",
    scope: Annotated[
        str, Query(description="public（默认，排除内部档案）/ all（含内部档案，仅供内部核查）")
    ] = corpus_search.SCOPE_PUBLIC,
) -> dict:
    """语料库混合检索：BM25 + 本地语义向量 → 文件名 + 行号 + 摘录 + 召回方式。

    结果里的 retrieval 字段说明本次是否真的启用了语义路（模型缺失时自动降级 BM25）。
    scope 默认 public，外部成稿与问答链路不会把内部档案当素材。
    """
    try:
        return corpus_search.search(q, limit=limit, mode=mode, scope=scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/review-file")
async def review_file(engine: EngineDep, file: UploadFile = File(...)) -> ReviewFileResponse:
    """上传 docx → 提取纯文本 → 规则校验 → 返回命中与可下载的 Markdown 报告。

    只接受 .docx；损坏或空文档返回 400。规则与报告生成复用 checker.py，不重写。
    """
    filename = file.filename or "upload.docx"
    if not filename.lower().endswith(".docx"):
        raise HTTPException(status_code=400, detail="仅支持 .docx 文件")
    data = await file.read()
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="文件超过 20MB 限制")

    try:
        text = docx_io.extract_text(data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rules = engine[0]
    findings = checker.run(text, rules, mode="submission")
    applied = len(rules)  # submission 模式全量规则生效
    out, counts = to_findings(findings)
    report = docx_io.build_report(filename, findings, applied)
    return ReviewFileResponse(
        filename=filename,
        text=text,
        findings=out,
        counts=counts,
        ruleCount=applied,
        report=report,
    )


@app.post("/api/export/docx")
def export_docx(req: ExportDocxRequest) -> Response:
    """把当前稿件导出为 .docx（校稿台「导出 docx」）。返回文件字节流。"""
    from urllib.parse import quote

    data = docx_io.build_docx(req.content, req.title)
    name = (req.title.strip() or "稿件")[:60] + ".docx"
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"},
    )


@app.post("/api/chat")
async def chat(req: ChatRequest, engine: EngineDep, user: UserDep) -> ChatResponse:
    """AI 问答：检索知识库片段作为上下文，再交给 DeepSeek 解读。

    与确定性工具分开：本接口不产出校验结论，规则命中一律以 /api/review 为准。
    未配置密钥 503；上游调用失败 502。
    """
    try:
        result = await deepseek.ask(
            req.message,
            engine[0],
            [m.model_dump() for m in req.history],
        )
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ChatResponse(**result)


def _agent_history(req: AgentRequest, user: AuthUser) -> list[dict]:
    """有会话记忆时以服务端为准；首次会话或无 sessionId 时兼容前端传入的 history。"""
    if not req.sessionId:
        return [m.model_dump() for m in req.history]
    _session_guard(req.sessionId, user)
    stored = memory.load(req.sessionId)
    return stored or [m.model_dump() for m in req.history]


def _agent_context(req: AgentRequest, user: AuthUser) -> tuple[list[dict], str]:
    """受限上下文：返回（最近若干轮原文, 早前对话摘要 brief）。

    有服务端会话记忆时用 memory.context()：最近轮次原文 + 受限摘要；
    首次会话或无 sessionId 时用前端传入 history，摘要为空。
    会话属于他人时直接 403（不返回对方历史，也不允许继续写入）。
    """
    if req.sessionId:
        _session_guard(req.sessionId, user)
        ctx = memory.context(req.sessionId)
        if ctx["turns"]:
            return ctx["turns"], ctx["brief"]
    return [m.model_dump() for m in req.history], ""


@app.post("/api/agent")
async def agent_chat(req: AgentRequest, engine: EngineDep, user: EditorDep) -> AgentResponse:
    """Agent 助手：模型自选工具，工具在后端确定性执行，结果回灌后生成回答。

    工具轨迹（steps）一并返回前端展示；校验类结论以规则引擎输出为准。
    未配置密钥 503；上游失败 502。
    """
    try:
        history, brief = _agent_context(req, user)
        result = await agent.run_agent(
            req.message, engine[0], history, session_id=req.sessionId or None, brief=brief
        )
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if req.sessionId:
        memory.append(req.sessionId, req.message, result["answer"], owner=user.email)
    return AgentResponse(**result)


@app.post("/api/agent/stream")
async def agent_stream(req: AgentRequest, engine: EngineDep, user: EditorDep) -> StreamingResponse:
    """助手流式问答（SSE）：工具轨迹与回答增量实时下发。

    事件序列：`meta`（模型名）→ 每次工具调用先 `toolstart`、完成再 `step` →
    若干 `delta`（回答文本增量）→ `done`（完整结果，字段同 /api/agent）。
    响应开始后无法改状态码，上游失败改发 `error` 事件。
    """
    if not deepseek.get_settings().configured:
        raise HTTPException(
            status_code=503,
            detail="未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥",
        )

    history, brief = _agent_context(req, user)

    async def frames():
        try:
            async for event in agent.run_agent_stream(
                req.message, engine[0], history, session_id=req.sessionId or None, brief=brief
            ):
                if event.get("type") == "done" and req.sessionId:
                    answer = (event.get("result") or {}).get("answer", "")
                    memory.append(req.sessionId, req.message, answer, owner=user.email)
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except (
            deepseek.DeepSeekUnavailable,
            deepseek.DeepSeekNotConfigured,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
        ) as exc:
            payload = {"type": "error", "message": str(exc)}
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.delete("/api/agent/memory/{session_id}")
async def clear_agent_memory(session_id: str, user: EditorDep) -> dict[str, bool]:
    """清空会话记忆，供前端「新对话」调用；非法 id 视为无记录，不报错；他人会话返回 403。"""
    _session_guard(session_id, user)
    memory.clear(session_id)
    return {"ok": True}


# ---------- 会话管理（T2.3）：列表 / 详情 / 标题 / 删除 ----------


@app.get("/api/agent/sessions", response_model=SessionListResponse)
def list_agent_sessions(
    user: AuthUserDep,
    query: str = Query(default="", max_length=200, description="按标题/内容模糊筛选"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> SessionListResponse:
    """会话列表（按更新时间倒序）；普通用户只看本人与无主历史会话，admin 看全部。"""
    result = memory.list_sessions(
        owner=_owner_scope(user), query=query, limit=limit, offset=offset
    )
    items = [SessionSummary(**x) for x in result["items"]]
    return SessionListResponse(total=int(result["total"]), items=items)


@app.get("/api/agent/sessions/{session_id}", response_model=SessionDetail)
def get_agent_session(session_id: str, user: AuthUserDep) -> SessionDetail:
    """会话详情（完整问答轮次与摘要）；不存在 404，他人会话 403。"""
    record = memory.get_session(session_id)
    if record is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    _session_guard(session_id, user)
    return SessionDetail(**record)


@app.patch("/api/agent/sessions/{session_id}", response_model=SessionDetail)
def rename_agent_session(
    session_id: str, req: SessionRenameRequest, user: EditorDep
) -> SessionDetail:
    """修改会话标题（editor/admin）；viewer 只读 403，他人会话 403。"""
    record = memory.get_session(session_id)
    if record is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    _session_guard(session_id, user)
    try:
        updated = memory.rename_session(session_id, req.title)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return SessionDetail(**updated)


@app.delete("/api/agent/sessions/{session_id}")
async def delete_agent_session(session_id: str, user: EditorDep) -> dict[str, bool]:
    """删除会话（含跨轮草稿）；不存在 404，他人会话 403，viewer 403。"""
    record = memory.get_session(session_id)
    if record is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    _session_guard(session_id, user)
    memory.clear(session_id)
    return {"ok": True}


@app.get("/api/agents", response_model=AgentsResponse)
def list_agents(user: UserDep) -> AgentsResponse:
    """多 Agent 协作注册表：每个 Agent 的职责与能力声明、默认预算与轮次上限。"""
    return AgentsResponse(**multi_agent.registry())


@app.post("/api/agent/multi", response_model=MultiAgentResponse)
async def agent_multi(req: AgentRequest, engine: EngineDep, user: EditorDep) -> MultiAgentResponse:
    """多 Agent 协作（event_driven_multi_agent）：共享任务板 + 能力声明 + 协调器控制。

    与 /api/agent 并存：这里固定走事件驱动多 Agent 运行时，返回任务板、事件流与最终验收。
    未配置密钥 503；上游失败 502；参数校验失败 400。
    """
    try:
        history, brief = _agent_context(req, user)
        result = await multi_agent.run_multi_agent(
            req.message, engine[0], history=history, session_id=req.sessionId or None, brief=brief,
            owner=user.email,
        )
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if req.sessionId:
        memory.append(req.sessionId, req.message, result["answer"], owner=user.email)
    return MultiAgentResponse(**result)


@app.post("/api/agent/multi/stream")
async def agent_multi_stream(req: AgentRequest, engine: EngineDep, user: EditorDep) -> StreamingResponse:
    """多 Agent 协作流式版（SSE）：meta → 任务板事件 → acceptance → done。

    事件类型：run.started / task.published / task.claimed / task.completed /
    task.failed / task.skipped / task.cancelled / budget.exhausted / run.vetoed /
    acceptance / run.finished / done / error。
    """
    if not deepseek.get_settings().configured:
        raise HTTPException(
            status_code=503,
            detail="未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥",
        )

    history, brief = _agent_context(req, user)

    async def frames():
        try:
            async for event in multi_agent.run_multi_agent_stream(
                req.message, engine[0], history=history, session_id=req.sessionId or None, brief=brief,
                owner=user.email,
            ):
                if event.get("type") == "done" and req.sessionId:
                    answer = (event.get("result") or {}).get("answer", "")
                    memory.append(req.sessionId, req.message, answer, owner=user.email)
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except (
            deepseek.DeepSeekUnavailable,
            deepseek.DeepSeekNotConfigured,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
        ) as exc:
            payload = {"type": "error", "message": str(exc)}
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/compose")
async def compose(req: ComposeRequest, engine: EngineDep, user: EditorDep) -> ComposeResponse:
    """文章生成：检索知识库 → DeepSeek 成稿 → 后端校验出处与规范。

    模型只用检索到的编号素材写稿；无出处的段落会被标记，不冒充有据。
    成稿另经规则引擎做发前检查（校验是项目的一个功能）。
    未配置密钥 503；上游失败 502。
    """
    try:
        result = await compose_article(
            req.topic, engine[0], style=req.style, platform=req.platform, word_limit=req.wordLimit
        )
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ComposeResponse(**result)


@app.post("/api/compose/stream")
async def compose_stream(req: ComposeRequest, engine: EngineDep, user: EditorDep) -> StreamingResponse:
    """流式成稿（SSE），让写文章页能边生成边显示。

    事件序列：`meta`（定下的文体）→ 若干 `delta`（模型原始 JSON 片段）→ `done`（完整结果，
    字段同 `/api/compose`）。检索在首帧前完成，所以开头会静默一两秒。
    出错不换 HTTP 状态（响应已经开始了），而是发一条 `error` 事件。
    """
    if not deepseek.get_settings().configured:
        raise HTTPException(
            status_code=503,
            detail="未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥",
        )

    async def frames():
        try:
            async for event in compose_article_stream(
                req.topic, engine[0], style=req.style, platform=req.platform, word_limit=req.wordLimit
            ):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except deepseek.DeepSeekUnavailable as exc:
            payload = {"type": "error", "message": str(exc)}
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # 关掉 nginx 一类反代的缓冲，否则增量会被攒着一起下发
            "X-Accel-Buffering": "no",
        },
    )


# ---------- 大纲确认（两段式：先生成大纲 → 用户确认/修改 → 再成稿） ----------


@app.post("/api/pipeline/outline")
async def pipeline_outline(req: OutlineRequest, engine: EngineDep, user: EditorDep) -> dict:
    """只生成大纲（不调成稿模型）：给前端「确认后再输出」用。"""
    if not deepseek.get_settings().configured:
        raise HTTPException(status_code=503, detail="未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")
    try:
        ctx = compose_prepare(
            req.topic, engine[0], req.style, platform=req.platform, word_limit=req.wordLimit,
        )
        outline = await plan_outline(ctx, topic=req.topic)
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"outline": outline}


@app.post("/api/pipeline/outline/revise")
async def pipeline_outline_revise(req: OutlineReviseRequest, engine: EngineDep, user: EditorDep) -> dict:
    """按用户要求改大纲（不写正文），返回修改后的完整大纲。"""
    if not deepseek.get_settings().configured:
        raise HTTPException(status_code=503, detail="未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")
    try:
        outline = normalize_outline(req.outline)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        ctx = compose_prepare(
            req.topic, engine[0], req.style, platform=req.platform, word_limit=req.wordLimit,
        )
        revised = await revise_outline(ctx, outline, req.instruction, topic=req.topic)
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"outline": revised}


@app.post("/api/pipeline/stream")
async def pipeline_stream(req: PipelineRequest, engine: EngineDep, user: EditorDep) -> StreamingResponse:
    """一键成稿（SSE）：检索 → 成稿 → 发前检查 → 自动修订 → 导出，全程可见。

    事件序列：`meta`（步骤清单 + 文体）→ `step`（每步完成）与 `delta`（成稿增量）
    交错 → `done`（完整结果，字段同 `/api/compose`，另带 pipeline 轨迹）。
    error 级规范命中时自动修订一轮，避免把稿子的问题留给用户兜底。
    出错不换 HTTP 状态（响应已开始），改发 `error` 事件。
    """
    if not deepseek.get_settings().configured:
        raise HTTPException(
            status_code=503,
            detail="未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥",
        )

    recorder = trace_store.RunRecorder(
        topic=req.topic,
        platform=req.platform,
        style=req.style,
        auto_revise=req.autoRevise,
        owner=user.email,
    )

    async def frames():
        try:
            async for event in pipeline.run_pipeline_stream(
                req.topic, engine[0], style=req.style, auto_revise=req.autoRevise,
                platform=req.platform, recorder=recorder, use_outline=req.useOutline,
                outline_above=(
                    req.outlineAboveChars
                    if req.outlineAboveChars is not None
                    else pipeline.OUTLINE_ABOVE_CHARS.get(req.platform)
                ),
                word_limit=req.wordLimit,
                confirmed_outline=(
                    normalize_outline(req.confirmedOutline)
                    if req.confirmedOutline
                    else None
                ),
            ):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except pipeline.RiskBlocked as exc:
            recorder.fail("; ".join(h.message for h in exc.result.hits))
            payload = {
                "type": "error",
                "code": "risk_blocked",
                "message": "选题未通过输入风险检查：" + "；".join(h.message for h in exc.result.hits),
                "risk": exc.result.summary(),
                "runId": recorder.run_id,
            }
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        except (
            deepseek.DeepSeekUnavailable,
            deepseek.DeepSeekNotConfigured,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
        ) as exc:
            recorder.fail(str(exc))
            payload = {"type": "error", "message": str(exc), "runId": recorder.run_id}
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------- 运行追踪（Run / Step Trace）----------


@app.get("/api/traces", response_model=TraceListResponse)
def list_traces(user: AuthUserDep, limit: int = Query(default=20, ge=1, le=100)) -> TraceListResponse:
    """最近 N 次成稿流水线运行（摘要，按时间倒序）；只返回本人与无主历史记录（admin 看全部）。"""
    runs = [
        TraceRun(**x)
        for x in trace_store.list_runs(limit=limit, owner=_owner_scope(user))
    ]
    return TraceListResponse(total=len(runs), items=runs)


@app.get("/api/traces/{run_id}")
def get_trace(run_id: str, user: AuthUserDep) -> dict:
    """一次运行的完整步骤（含每步耗时与摘要）；看不到不属于自己的记录（404）。"""
    try:
        record = trace_store.load_run(run_id, owner=_owner_scope(user))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if record is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    return record


# ---------- 多 Agent 运行日志（JSONL 落盘 + runId 查询 + 指标聚合）----------


@app.get("/api/runs", response_model=RunListResponse)
def list_agent_runs(user: AuthUserDep, limit: int = Query(default=20, ge=1, le=100)) -> RunListResponse:
    """最近 N 次多 Agent 运行摘要（按开始时间倒序）；只返回本人与无主历史记录（admin 看全部）。"""
    items = [
        RunSummary(**x)
        for x in runlog.list_runs(limit=limit, owner=_owner_scope(user))
    ]
    return RunListResponse(total=len(items), items=items)


@app.get("/api/runs/stats", response_model=RunStatsResponse)
def agent_run_stats(user: AuthUserDep) -> RunStatsResponse:
    """多 Agent 运行聚合指标（按归属过滤）：采纳率、平均轮次/耗时、token、分布。"""
    return RunStatsResponse(**runlog.stats(owner=_owner_scope(user)))


@app.get("/api/runs/{run_id}")
def get_agent_run(run_id: str, user: AuthUserDep) -> dict:
    """一次多 Agent 运行的完整记录：头部信息 + 事件流 + 收尾汇总；非本人记录 404。"""
    try:
        record = runlog.load_run(run_id, owner=_owner_scope(user))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if record is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    return record


@app.post("/api/compose/revise")
async def revise(req: ReviseRequest, engine: EngineDep, user: EditorDep) -> ReviseResponse:
    """改稿：在已有草稿上按指令继续改，沿用原素材编号，只重跑出处与规范检查。

    无状态设计——上一版 article 与 sources 由前端带回，服务端不缓存草稿。
    未配置密钥 503；上游失败 502。
    """
    sources = [s.model_dump() for s in req.sources]
    try:
        if req.sectionIndex is not None:
            # 只重写某一节：其余小节、标题、导语原样保留
            result = await revise_section(
                req.topic,
                req.article,
                req.sectionIndex,
                req.instruction,
                sources,
                req.rules,
                engine[0],
                style=req.style,
                platform=req.platform,
            )
        else:
            result = await revise_article(
                req.topic,
                req.article,
                req.instruction,
                sources,
                req.rules,
                engine[0],
                style=req.style,
                platform=req.platform,
            )
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ReviseResponse(**result)


# ---------- skill：内容策划 / 新闻稿 / 校长致辞 ----------
# 三个 skill 共用：自有语料检索做事实、对标库（13 校推文）只做写法参考，
# 结果落成 Markdown 草稿文件（data/skill-drafts/）并在响应里返回 draftPath。


@app.post("/api/skills/plan")
async def skill_plan(req: SkillPlanRequest, engine: EngineDep, user: EditorDep) -> dict:
    """内容策划：按节点给选题清单，落草稿文件。"""
    try:
        return await skill_services.plan_content(
            req.node, period=req.period, platform=req.platform,
            count=req.count, focus=req.focus, rules=engine[0],
        )
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/skills/news")
async def skill_news(req: SkillNewsRequest, engine: EngineDep, user: EditorDep) -> dict:
    """新闻稿：要素卡走现有成稿流水线（news 文体），落草稿文件。"""
    try:
        return await skill_services.write_news(
            req.who, req.what, when=req.when, where=req.where, result=req.result,
            background=req.background, requirements=req.requirements,
            platform=req.platform, rules=engine[0],
        )
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/skills/speech")
async def skill_speech(req: SkillSpeechRequest, engine: EngineDep, user: EditorDep) -> dict:
    """校长致辞：按活动要素写致辞稿，落草稿文件。"""
    try:
        return await skill_services.write_speech(
            req.occasion, event=req.event, speaker=req.speaker, speaker_name=req.speakerName,
            date=req.date, place=req.place, audience=req.audience, highlights=req.highlights,
            length=req.length, requirements=req.requirements, rules=engine[0],
        )
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/skills")
def list_skills(user: UserDep) -> dict:
    """动态 skill 注册表：扫描 SKILL.md 得到的可用 skill 元数据（含版本、来源）。"""
    items = skill_registry.list_skills()
    return {"total": len(items), "items": items}


@app.post("/api/skills/run")
async def run_skill(req: SkillRunRequest, engine: EngineDep, user: EditorDep) -> dict:
    """按注册名执行 skill（动态分发）；停用、未注册或参数缺失返回 422。"""
    try:
        return await skill_registry.run_skill(req.skill, req.params, rules=engine[0])
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/figure/{figure_id}")
def get_figure(figure_id: str) -> FileResponse:
    """按 id 下发往期推文里的真实配图。

    语料图片目录不在 git 里（含真实师生影像），只在本机存在；索引缺失或图被删时
    返回 404，前端显示占位，不影响正文阅读。
    """
    path = figures.resolve(figure_id)
    if path is None:
        raise HTTPException(status_code=404, detail=f"配图不存在：{figure_id}")
    return FileResponse(path)


@app.get("/api/figures/stats")
def figure_stats() -> dict:
    """配图库概况：各类图张数，用于确认索引状态。"""
    if not figures.available():
        return {"total": 0, "kinds": {}, "hint": "先执行 uv run python tools/build_figure_index.py"}
    return {"total": figures.available(), "kinds": dict(figures.kind_stats())}


@app.get("/api/archive")
def archive_list(q: str = "", month: str = "") -> ArchiveResponse:
    """往期公众号推文：按发布日期倒序，支持关键词与月份筛选。"""
    return ArchiveResponse(**archive.list_articles(q, month))


@app.get("/api/archive/article")
def archive_article(file: str) -> ArchiveArticleResponse:
    """单篇入库正文预览；文件名走白名单，防止读到语料目录外的文件。"""
    try:
        return ArchiveArticleResponse(**archive.article_detail(file))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

# ---------- 成稿反馈与最终版（P3 闭环） ----------

@app.post("/api/feedback", response_model=FeedbackResponse)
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


@app.get("/api/feedback/summary", response_model=FeedbackSummary)
def feedback_summary(user: AuthUserDep) -> FeedbackSummary:
    """反馈汇总（按归属过滤，admin 看全局）：好评率与按平台/模式的拆分。"""
    return FeedbackSummary(**feedback.summary(owner=_owner_scope(user)))


@app.post("/api/final", response_model=FinalDetail)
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


@app.get("/api/final", response_model=FinalListResponse)
def list_finals(user: AuthUserDep) -> FinalListResponse:
    """列出最终版（摘要，按保存时间倒序）；只返回本人与无主历史记录（admin 看全部）。"""
    items = [FinalVersion(**x) for x in feedback.list_finals(owner=_owner_scope(user))]
    return FinalListResponse(total=len(items), items=items)


@app.get("/api/final/{final_id}", response_model=FinalDetail)
def get_final(final_id: str, user: AuthUserDep) -> FinalDetail:
    """读取最终版全文；不属于当前用户返回 404（admin 可看全部）。"""
    record = feedback.get_final(final_id, owner=_owner_scope(user))
    if record is None:
        raise HTTPException(status_code=404, detail="最终版不存在")
    return FinalDetail(**record)


# ---------- 草稿：按登录用户隔离持久化 ----------


@app.get("/api/drafts", response_model=DraftListResponse)
def list_drafts(user: AuthUserDep) -> DraftListResponse:
    """当前登录用户的草稿列表（按时间倒序，最多 5 篇）。"""
    items = [DraftItem(**d) for d in drafts_store.load_drafts(user.email)]
    return DraftListResponse(total=len(items), items=items)


@app.put("/api/drafts", response_model=DraftListResponse)
def put_drafts(req: DraftsSaveRequest, user: EditorDep) -> DraftListResponse:
    """整份覆盖当前用户的草稿列表（viewer 只读，403）。"""
    payload = [d.model_dump() for d in req.drafts]
    try:
        saved = drafts_store.save_drafts(user.email, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    items = [DraftItem(**d) for d in saved]
    return DraftListResponse(total=len(items), items=items)


@app.delete("/api/drafts/{draft_id}", response_model=DraftListResponse)
def delete_draft(draft_id: str, user: EditorDep) -> DraftListResponse:
    """删除一篇草稿（幂等：不存在也返回剩余列表）；viewer 只读，403。"""
    try:
        remaining = drafts_store.delete_draft(user.email, draft_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    items = [DraftItem(**d) for d in remaining]
    return DraftListResponse(total=len(items), items=items)


# ---------- 任务队列（批量成稿） ----------


# ---------- 账号风格画像（按平台） ----------


@app.get("/api/style-profile")
def style_profile_list() -> dict:
    """列出各平台的账号画像摘要（统计约定 + 待确认/已生效的文风）。"""
    return {
        "updated": style_profile.load().get("updated", ""),
        "platforms": {
            "wechat": style_profile.meta("wechat"),
            "xhs": style_profile.meta("xhs"),
        },
    }


@app.post("/api/style-profile/{platform}/approve")
def style_profile_approve(platform: str, user: EditorDep) -> dict:
    """人工确认待审文风：pending → active，确认后才进提示词。"""
    if platform not in ("wechat", "xhs"):
        raise HTTPException(status_code=400, detail="未知平台")
    try:
        profile = style_profile.approve(platform)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"platform": platform, "status": profile.get("status", ""), "persona": profile.get("persona", "")}


@app.post("/api/style-profile/{platform}/reject")
def style_profile_reject(platform: str, user: EditorDep, clear: bool = True) -> dict:
    """驳回待审文风：默认清空 persona；clear=false 只保留待审状态。"""
    if platform not in ("wechat", "xhs"):
        raise HTTPException(status_code=400, detail="未知平台")
    try:
        profile = style_profile.reject(platform, clear=clear)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"platform": platform, "status": profile.get("status", ""), "persona": profile.get("persona", "")}


@app.post("/api/jobs", response_model=JobCreateResponse)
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


@app.get("/api/jobs", response_model=JobListResponse)
def list_jobs(user: AuthUserDep, limit: int = Query(default=20, ge=1, le=100)) -> JobListResponse:
    """最近任务列表（摘要，按创建时间倒序）；只返回本人与无主历史任务（admin 看全部）。"""
    items = [
        JobSummary(**x)
        for x in jobs_store.list_jobs(limit=limit, owner=_owner_scope(user))
    ]
    return JobListResponse(total=len(items), items=items)


@app.get("/api/jobs/stats")
def get_job_stats(user: AuthUserDep) -> dict:
    """队列指标（按归属过滤）：任务/条目状态计数、重试次数、死信数；入队耗时为全局。"""
    return jobs_store.stats(owner=_owner_scope(user))


@app.get("/api/jobs/dead", response_model=DeadLetterListResponse)
def list_dead_letters(user: AuthUserDep, limit: int = Query(default=50, ge=1, le=200)) -> DeadLetterListResponse:
    """死信列表（按归属过滤）：重试耗尽仍失败的条目（含异常原因与尝试次数）。"""
    items = [DeadLetterItem.model_validate(item) for item in jobs_store.list_dead_letters(limit=limit, owner=_owner_scope(user))]
    return DeadLetterListResponse(total=len(items), items=items)


@app.get("/api/jobs/{job_id}", response_model=JobDetail)
def get_job(job_id: str, user: AuthUserDep) -> JobDetail:
    """任务详情：每条选题的状态、runId、结果摘要；不属于当前用户返回 404（admin 可看全部）。"""
    try:
        job = jobs_store.load_job(job_id, owner=_owner_scope(user))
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


@app.post("/api/jobs/{job_id}/retry", response_model=JobRetryResponse)
async def retry_job(
    job_id: str,
    engine: EngineDep,
    user: EditorDep,
    background_tasks: BackgroundTasks,
) -> JobRetryResponse:
    """死信重放：把失败/死信条目重置为待办并在后台重跑（已完成条目跳过）；他人任务 404。"""
    if not deepseek.get_settings().configured:
        raise HTTPException(status_code=503, detail="未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")
    scope = _owner_scope(user)
    if scope is not None:
        # 有主且属于他人的任务按不存在处理（404，不泄露存在性）；真不存在仍走原 400 语义
        try:
            visible = jobs_store.load_job(job_id, owner=scope)
            exists = jobs_store.load_job(job_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if visible is None and exists is not None:
            raise HTTPException(status_code=404, detail="任务不存在")
    try:
        out = jobs_store.requeue_failed(job_id, owner=scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def _run() -> None:
        await jobs_store.run_job(job_id, engine[0], email=user.email)

    background_tasks.add_task(_run)
    return JobRetryResponse(id=out["id"], status=out["status"], requeued=out["requeued"])


@app.post("/api/jobs/{job_id}/resume", response_model=JobResumeResponse)
async def resume_job(
    job_id: str,
    engine: EngineDep,
    user: EditorDep,
    background_tasks: BackgroundTasks,
) -> JobResumeResponse:
    """恢复中断任务：把非终态条目重置为待办并在后台续跑（已完成条目跳过）；他人任务 404。"""
    if not deepseek.get_settings().configured:
        raise HTTPException(status_code=503, detail="未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")
    scope = _owner_scope(user)
    if scope is not None:
        try:
            visible = jobs_store.load_job(job_id, owner=scope)
            exists = jobs_store.load_job(job_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if visible is None and exists is not None:
            raise HTTPException(status_code=404, detail="任务不存在")
    try:
        out = jobs_store.resume_job(job_id, owner=scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def _run() -> None:
        await jobs_store.run_job(job_id, engine[0], email=user.email)

    background_tasks.add_task(_run)
    return JobResumeResponse(id=out["id"], status=out["status"], resumed=out["resumed"])
