"""健康检查与指标端点。"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response

from ..deps import require_metrics
from ..services import metrics as metrics_service

router = APIRouter()


@router.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/api/metrics")
def api_metrics(
    request: Request,
    _verified: Annotated[None, Depends(require_metrics)],
    format: Literal["prometheus", "json"] | None = Query(default=None),
) -> Response:
    """指标与告警端点：默认 Prometheus 文本，`?format=json` 或 Accept: application/json 返回 JSON。"""
    content, media_type = metrics_service.metrics_payload(format, request.headers.get("accept", ""))
    return Response(content=content, media_type=media_type, headers={"Cache-Control": "no-store"})
