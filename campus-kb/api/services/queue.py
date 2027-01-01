"""任务队列域服务：跨用户可见性校验（他人任务按不存在处理，不泄露存在性）与后台执行调度。"""

from __future__ import annotations

from typing import Any

from fastapi import BackgroundTasks, HTTPException

from .. import jobs as jobs_store


def schedule_job_run(
    background_tasks: BackgroundTasks,
    job_id: str,
    rules: list[dict[str, Any]],
    *,
    email: str = "",
) -> bool:
    """按 `CAMPUS_INPROCESS_JOBS` 决定是否在 API 进程内后台执行该任务。

    关闭时只入队（保持 pending），由独立 worker 轮询认领；返回是否已挂后台任务。
    """
    if not jobs_store.inprocess_jobs_enabled():
        return False

    async def _run() -> None:
        await jobs_store.claim_and_run(job_id, rules, email=email)

    background_tasks.add_task(_run)
    return True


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
