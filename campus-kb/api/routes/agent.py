"""助手路由：单/多 Agent 问答与流式、会话记忆与会话管理。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse

from .. import agent, deepseek, memory, multi_agent
from ..deps import (
    AuthUserDep,
    EditorDep,
    EngineDep,
    enforce_user_quota,
    owner_scope,
    session_guard,
)
from ..schemas import (
    AgentRequest,
    AgentResponse,
    AgentsResponse,
    MultiAgentResponse,
    SessionDetail,
    SessionListResponse,
    SessionRenameRequest,
    SessionSummary,
)
from ..services import assistant as assistant_service
from ..services.streaming import sse_response

router = APIRouter()


@router.post("/api/agent")
async def agent_chat(req: AgentRequest, engine: EngineDep, user: EditorDep) -> AgentResponse:
    """Agent 助手：模型自选工具，工具在后端确定性执行，结果回灌后生成回答。

    工具轨迹（steps）一并返回前端展示；校验类结论以规则引擎输出为准。
    未配置密钥 503；上游失败 502。
    """
    enforce_user_quota(user, "agent")
    try:
        history, brief = assistant_service.agent_context(req, user)
        result = await agent.run_agent(
            req.message, engine[0], history, session_id=req.sessionId or None, brief=brief
        )
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if req.sessionId:
        assistant_service.save_turn(req.sessionId, req.message, result["answer"], user.email)
    return AgentResponse(**result)


@router.post("/api/agent/stream")
async def agent_stream(req: AgentRequest, engine: EngineDep, user: EditorDep) -> StreamingResponse:
    """助手流式问答（SSE）：工具轨迹与回答增量实时下发。

    事件序列：`meta`（模型名）→ 每次工具调用先 `toolstart`、完成再 `step` →
    若干 `delta`（回答文本增量）→ `done`（完整结果，字段同 /api/agent）。
    响应开始后无法改状态码，上游失败改发 `error` 事件。
    """
    enforce_user_quota(user, "agent")
    assistant_service.ensure_model_configured()
    history, brief = assistant_service.agent_context(req, user)
    source = assistant_service.agent_events(req, engine, user, history, brief)
    return sse_response(assistant_service.safe_sse_frames(source))


@router.delete("/api/agent/memory/{session_id}")
async def clear_agent_memory(session_id: str, user: EditorDep) -> dict[str, bool]:
    """清空会话记忆，供前端「新对话」调用；非法 id 视为无记录，不报错；他人会话返回 403。"""
    session_guard(session_id, user)
    memory.clear(session_id)
    return {"ok": True}


# ---------- 会话管理（T2.3）：列表 / 详情 / 标题 / 删除 ----------


@router.get("/api/agent/sessions", response_model=SessionListResponse)
def list_agent_sessions(
    user: AuthUserDep,
    query: str = Query(default="", max_length=200, description="按标题/内容模糊筛选"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> SessionListResponse:
    """会话列表（按更新时间倒序）；普通用户只看本人与无主历史会话，admin 看全部。"""
    result = memory.list_sessions(
        owner=owner_scope(user), query=query, limit=limit, offset=offset
    )
    items = [SessionSummary(**x) for x in result["items"]]
    return SessionListResponse(total=int(result["total"]), items=items)


@router.get("/api/agent/sessions/{session_id}", response_model=SessionDetail)
def get_agent_session(session_id: str, user: AuthUserDep) -> SessionDetail:
    """会话详情（完整问答轮次与摘要）；不存在 404，他人会话 403。"""
    record = memory.get_session(session_id)
    if record is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    session_guard(session_id, user)
    return SessionDetail(**record)


@router.patch("/api/agent/sessions/{session_id}", response_model=SessionDetail)
def rename_agent_session(
    session_id: str, req: SessionRenameRequest, user: EditorDep
) -> SessionDetail:
    """修改会话标题（editor/admin）；viewer 只读 403，他人会话 403。"""
    record = memory.get_session(session_id)
    if record is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    session_guard(session_id, user)
    try:
        updated = memory.rename_session(session_id, req.title)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return SessionDetail(**updated)


@router.delete("/api/agent/sessions/{session_id}")
async def delete_agent_session(session_id: str, user: EditorDep) -> dict[str, bool]:
    """删除会话（含跨轮草稿）；不存在 404，他人会话 403，viewer 403。"""
    record = memory.get_session(session_id)
    if record is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    session_guard(session_id, user)
    memory.clear(session_id)
    return {"ok": True}


@router.get("/api/agents", response_model=AgentsResponse)
def list_agents(user: AuthUserDep) -> AgentsResponse:
    """多 Agent 协作注册表：每个 Agent 的职责与能力声明、默认预算与轮次上限。"""
    return AgentsResponse(**multi_agent.registry())


@router.post("/api/agent/multi", response_model=MultiAgentResponse)
async def agent_multi(req: AgentRequest, engine: EngineDep, user: EditorDep) -> MultiAgentResponse:
    """多 Agent 协作（event_driven_multi_agent）：共享任务板 + 能力声明 + 协调器控制。

    与 /api/agent 并存：这里固定走事件驱动多 Agent 运行时，返回任务板、事件流与最终验收。
    未配置密钥 503；上游失败 502；参数校验失败 400。
    """
    enforce_user_quota(user, "agent")
    try:
        history, brief = assistant_service.agent_context(req, user)
        result = await multi_agent.run_multi_agent(
            req.message,
            engine[0],
            history=history,
            session_id=req.sessionId or None,
            brief=brief,
            owner=user.email,
        )
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if req.sessionId:
        assistant_service.save_turn(req.sessionId, req.message, result["answer"], user.email)
    return MultiAgentResponse(**result)


@router.post("/api/agent/multi/stream")
async def agent_multi_stream(
    req: AgentRequest, engine: EngineDep, user: EditorDep
) -> StreamingResponse:
    """多 Agent 协作流式版（SSE）：meta → 任务板事件 → acceptance → done。

    事件类型：run.started / task.published / task.claimed / task.completed /
    task.failed / task.skipped / task.cancelled / budget.exhausted / run.vetoed /
    acceptance / run.finished / done / error。
    """
    enforce_user_quota(user, "agent")
    assistant_service.ensure_model_configured()
    history, brief = assistant_service.agent_context(req, user)
    source = assistant_service.multi_agent_events(req, engine, user, history, brief)
    return sse_response(assistant_service.safe_sse_frames(source))
