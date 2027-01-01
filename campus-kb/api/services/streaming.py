"""SSE 流式响应工具：统一媒体类型与反代防缓冲响应头。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi.responses import StreamingResponse

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    # 关掉 nginx 一类反代的缓冲，否则增量会被攒着一起下发
    "X-Accel-Buffering": "no",
}


def sse_line(payload: dict[str, Any]) -> str:
    """单条 SSE data 帧（JSON，保留中文）。"""
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def sse_response(frames: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(frames, media_type="text/event-stream", headers=SSE_HEADERS)
