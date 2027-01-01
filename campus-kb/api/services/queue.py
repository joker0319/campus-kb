"""任务队列域服务：跨用户可见性校验（他人任务按不存在处理，不泄露存在性）。"""

from __future__ import annotations

from fastapi import HTTPException

from .. import jobs as jobs_store


def ensure_job_visible(job_id: str, scope: str | None) -> None:
    """有主且属于他人的任务返回 404；非法 id 保持原有 400 语义。"""
    if scope is None:
        return
    try:
        visible = jobs_store.load_job(job_id, owner=scope)
        exists = jobs_store.load_job(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if visible is None and exists is not None:
        raise HTTPException(status_code=404, detail="任务不存在")
