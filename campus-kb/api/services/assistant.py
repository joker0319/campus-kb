"""助手域服务：会话上下文、模型配置检查、助手/多 Agent 流式事件。"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator

from fastapi import HTTPException

from .. import agent, deepseek, memory, multi_agent
from ..deps import AuthUser, session_guard
from ..schemas import AgentRequest
from .streaming import sse_line

logger = logging.getLogger(__name__)

# 流式响应开始后无法改状态码，这些异常统一转成 error 事件下发
STREAM_ERRORS = (
    deepseek.DeepSeekUnavailable,
    deepseek.DeepSeekNotConfigured,
    KeyError,
    IndexError,
    TypeError,
    ValueError,
)


def ensure_model_configured() -> None:
    """需要调用模型的接口统一前置检查：未配置密钥返回 503。"""
    if not deepseek.get_settings().configured:
        raise HTTPException(
            status_code=503,
            detail="未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥",
        )


def agent_context(req: AgentRequest, user: AuthUser) -> tuple[list[dict], str]:
    """受限上下文：返回（最近若干轮原文, 早前对话摘要 brief）。

    有服务端会话记忆时用 memory.context()：最近轮次原文 + 受限摘要；
    首次会话或无 sessionId 时用前端传入 history，摘要为空。
    会话属于他人时直接 403（不返回对方历史，也不允许继续写入）。
    """
    if req.sessionId:
        session_guard(req.sessionId, user)
        ctx = memory.context(req.sessionId)
        if ctx["turns"]:
            return ctx["turns"], ctx["brief"]
    return [m.model_dump() for m in req.history], ""


def save_turn(session_id: str, message: str, answer: str, owner: str) -> None:
    """把一问一答写入服务端会话记忆（无主会话首次写入时认领归属）。"""
    memory.append(session_id, message, answer, owner=owner)


async def agent_events(
    req: AgentRequest,
    engine: tuple[list[dict], list[str]],
    user: AuthUser,
    history: list[dict],
    brief: str,
) -> AsyncIterator[dict]:
    """单 Agent 流式事件；done 时落会话记忆，事件原样透传给 SSE 层。"""
    async for event in agent.run_agent_stream(
        req.message, engine[0], history, session_id=req.sessionId or None, brief=brief
    ):
        if event.get("type") == "done" and req.sessionId:
            answer = (event.get("result") or {}).get("answer", "")
            memory.append(req.sessionId, req.message, answer, owner=user.email)
        yield event


async def multi_agent_events(
    req: AgentRequest,
    engine: tuple[list[dict], list[str]],
    user: AuthUser,
    history: list[dict],
    brief: str,
) -> AsyncIterator[dict]:
    """多 Agent 流式事件；done 时落会话记忆。"""
    async for event in multi_agent.run_multi_agent_stream(
        req.message,
        engine[0],
        history=history,
        session_id=req.sessionId or None,
        brief=brief,
        owner=user.email,
    ):
        if event.get("type") == "done" and req.sessionId:
            answer = (event.get("result") or {}).get("answer", "")
            memory.append(req.sessionId, req.message, answer, owner=user.email)
        yield event


async def safe_sse_frames(source: AsyncIterator[dict]) -> AsyncIterator[str]:
    """把事件流编码成 SSE 帧；流中异常转成一条 error 事件（不中断已开始的响应）。"""
    try:
        async for event in source:
            yield sse_line(event)
    except STREAM_ERRORS as exc:
        yield sse_line({"type": "error", "message": str(exc)})
