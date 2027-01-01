"""管理端路由（仅 admin）：审批、审计、知识库在线运维、数据保留与维护。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from .. import approvals, audit, backup as backup_store, kb as kb_store
from ..deps import AdminDep
from ..schemas import (
    ApprovalDecisionRequest,
    ApprovalListResponse,
    ApprovalOut,
    AuditEventOut,
    AuditListResponse,
    KbDocDetail,
    KbDocListResponse,
    KbDocSaveRequest,
    KbDocSaveResponse,
    KbDocSummary,
    KbOperationListResponse,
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
)
from ..services import kb_ops
from ..services.maintenance import backup_response, maintenance_policy, run_maintenance

router = APIRouter()


# ---------- destructive 工具调用审批（仅 admin，T1.3）----------


@router.get("/api/admin/approvals", response_model=ApprovalListResponse)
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


@router.post("/api/admin/approvals/{approval_id}/approve", response_model=ApprovalOut)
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


@router.post("/api/admin/approvals/{approval_id}/reject", response_model=ApprovalOut)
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


@router.get("/api/admin/audit", response_model=AuditListResponse)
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


@router.get("/api/admin/kb/docs", response_model=KbDocListResponse)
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


@router.get("/api/admin/kb/docs/{name}", response_model=KbDocDetail)
def admin_read_kb_doc(name: str, _admin: AdminDep) -> KbDocDetail:
    """读取单个语料文档全文。"""
    try:
        row = kb_store.read_doc(name)
    except kb_store.KbNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except kb_store.KbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return KbDocDetail(**row)


@router.put("/api/admin/kb/docs/{name}", response_model=KbDocSaveResponse)
def admin_save_kb_doc(name: str, req: KbDocSaveRequest, _admin: AdminDep) -> KbDocSaveResponse:
    """新建或更新语料文档：原子写盘并清检索缓存，改动下一次检索即可见。"""
    try:
        res = kb_store.save_doc(name, req.content, actor=_admin.email)
    except kb_store.KbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return KbDocSaveResponse(**res)


@router.delete("/api/admin/kb/docs/{name}")
def admin_delete_kb_doc(name: str, _admin: AdminDep) -> dict:
    """删除语料文档（仅 admin；MCP 侧对应 destructive 工具有人工审批）。"""
    try:
        return kb_store.delete_doc(name, actor=_admin.email)
    except kb_store.KbNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except kb_store.KbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/admin/kb/rebuild", response_model=KbRebuildResponse)
def admin_rebuild_kb(_admin: AdminDep, req: KbRebuildRequest | None = None) -> KbRebuildResponse:
    """清空并全量重建检索索引（分块 / BM25 / 可选向量），返回各 scope 统计与耗时。"""
    try:
        res = kb_store.rebuild_index(
            actor=_admin.email, warm_vectors=req.warmVectors if req else True
        )
    except kb_store.KbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return KbRebuildResponse(**res)


@router.get("/api/admin/kb/snapshots", response_model=KbSnapshotListResponse)
def admin_list_kb_snapshots(_admin: AdminDep) -> KbSnapshotListResponse:
    """列出知识库快照（最新在前）。"""
    rows = kb_store.list_snapshots()
    return KbSnapshotListResponse(total=len(rows), items=[KbSnapshotOut(**row) for row in rows])


@router.post("/api/admin/kb/snapshots", response_model=KbSnapshotCreateResponse)
def admin_create_kb_snapshot(
    _admin: AdminDep, req: KbSnapshotCreateRequest | None = None
) -> KbSnapshotCreateResponse:
    """创建知识库快照（语料正文打包为 zip，带 sha256 清单）。"""
    try:
        res = kb_store.create_snapshot(req.label if req else "", actor=_admin.email)
    except kb_store.KbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return KbSnapshotCreateResponse(**res)


@router.post("/api/admin/kb/snapshots/{snapshot_id}/rollback", response_model=KbRollbackResponse)
def admin_rollback_kb_snapshot(snapshot_id: str, _admin: AdminDep) -> KbRollbackResponse:
    """回滚到指定快照：先自动备份当前状态，再整体替换语料正文。"""
    try:
        res = kb_store.rollback_snapshot(snapshot_id, actor=_admin.email)
    except kb_store.KbNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except kb_store.KbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return KbRollbackResponse(**res)


@router.get("/api/admin/kb/operations", response_model=KbOperationListResponse)
def admin_list_kb_operations(
    _admin: AdminDep,
    action: str | None = Query(default=None, max_length=60),
    limit: int = Query(default=50, ge=1, le=200),
) -> KbOperationListResponse:
    """知识库运维操作记录（含操作耗时、状态与结果，最新在前）。"""
    rows = kb_store.list_operations(limit=limit, action=action or "")
    items = kb_ops.operation_items(rows)
    return KbOperationListResponse(total=len(items), items=items)


# ---------- 数据保留与维护（仅 admin，T2.2）----------


@router.get("/api/admin/maintenance/policy")
def admin_maintenance_policy(_admin: AdminDep) -> dict[str, Any]:
    """当前数据保留策略（traces/runs、jobs、audit、快照、日志与轮转配置）。"""
    return maintenance_policy()


@router.post("/api/admin/maintenance/run", response_model=MaintenanceRunResponse)
def admin_run_maintenance(
    _admin: AdminDep, req: MaintenanceRunRequest | None = None
) -> MaintenanceRunResponse:
    """按策略执行一次数据清理；`dryRun` 只统计不删除，可按 `targets` 指定子集。"""
    try:
        return run_maintenance(req, _admin.email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/admin/maintenance/backup", response_model=MaintenanceBackupResponse)
def admin_run_backup(
    _admin: AdminDep, req: MaintenanceBackupRequest | None = None
) -> MaintenanceBackupResponse:
    """立即生成一份数据库备份（默认保留最近 10 份普通快照），与 cron 使用同一实现。"""
    try:
        return backup_response(req)
    except backup_store.BackupError as exc:
        raise HTTPException(status_code=500, detail=f"备份失败：{exc}") from exc
