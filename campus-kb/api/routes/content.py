"""成稿/流水线/技能/配图/往期文章路由。"""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, StreamingResponse

from .. import (
    archive,
    deepseek,
    figures,
    pipeline,
    skill_registry,
    skills as skill_services,
    trace as trace_store,
)
from ..compose import (
    _prepare as compose_prepare,
    compose_article,
    compose_article_stream,
    normalize_outline,
    plan_outline,
    revise_article,
    revise_section,
    revise_outline,
)
from ..deps import EditorDep, EngineDep, UserDep, enforce_user_quota
from ..schemas import (
    ArchiveArticleResponse,
    ArchiveResponse,
    ComposeRequest,
    ComposeResponse,
    OutlineRequest,
    OutlineReviseRequest,
    PipelineRequest,
    ReviseRequest,
    ReviseResponse,
    SkillNewsRequest,
    SkillPlanRequest,
    SkillRunRequest,
    SkillSpeechRequest,
)
from ..services.streaming import sse_line, sse_response

router = APIRouter()


@router.post("/api/compose")
async def compose(req: ComposeRequest, engine: EngineDep, user: EditorDep) -> ComposeResponse:
    """文章生成：检索知识库 → DeepSeek 成稿 → 后端校验出处与规范。

    模型只用检索到的编号素材写稿；无出处的段落会被标记，不冒充有据。
    成稿另经规则引擎做发前检查（校验是项目的一个功能）。
    未配置密钥 503；上游失败 502。
    """
    enforce_user_quota(user, "compose")
    try:
        result = await compose_article(
            req.topic, engine[0], style=req.style, platform=req.platform, word_limit=req.wordLimit
        )
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ComposeResponse(**result)


@router.post("/api/compose/stream")
async def compose_stream(
    req: ComposeRequest, engine: EngineDep, user: EditorDep
) -> StreamingResponse:
    """流式成稿（SSE），让写文章页能边生成边显示。

    事件序列：`meta`（定下的文体）→ 若干 `delta`（模型原始 JSON 片段）→ `done`（完整结果，
    字段同 `/api/compose`）。检索在首帧前完成，所以开头会静默一两秒。
    出错不换 HTTP 状态（响应已经开始了），而是发一条 `error` 事件。
    """
    enforce_user_quota(user, "compose")
    if not deepseek.get_settings().configured:
        raise HTTPException(
            status_code=503,
            detail="未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥",
        )

    async def frames() -> AsyncIterator[str]:
        try:
            async for event in compose_article_stream(
                req.topic, engine[0], style=req.style, platform=req.platform, word_limit=req.wordLimit
            ):
                yield sse_line(event)
        except deepseek.DeepSeekUnavailable as exc:
            yield sse_line({"type": "error", "message": str(exc)})

    return sse_response(frames())


# ---------- 大纲确认（两段式：先生成大纲 → 用户确认/修改 → 再成稿） ----------


@router.post("/api/pipeline/outline")
async def pipeline_outline(req: OutlineRequest, engine: EngineDep, user: EditorDep) -> dict:
    """只生成大纲（不调成稿模型）：给前端「确认后再输出」用。"""
    enforce_user_quota(user, "compose")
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


@router.post("/api/pipeline/outline/revise")
async def pipeline_outline_revise(
    req: OutlineReviseRequest, engine: EngineDep, user: EditorDep
) -> dict:
    """按用户要求改大纲（不写正文），返回修改后的完整大纲。"""
    enforce_user_quota(user, "compose")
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


@router.post("/api/pipeline/stream")
async def pipeline_stream(
    req: PipelineRequest, engine: EngineDep, user: EditorDep
) -> StreamingResponse:
    """一键成稿（SSE）：检索 → 成稿 → 发前检查 → 自动修订 → 导出，全程可见。

    事件序列：`meta`（步骤清单 + 文体）→ `step`（每步完成）与 `delta`（成稿增量）
    交错 → `done`（完整结果，字段同 `/api/compose`，另带 pipeline 轨迹）。
    error 级规范命中时自动修订一轮，避免把稿子的问题留给用户兜底。
    出错不换 HTTP 状态（响应已开始），改发 `error` 事件。
    """
    enforce_user_quota(user, "compose")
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

    async def frames() -> AsyncIterator[str]:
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
                yield sse_line(event)
        except pipeline.RiskBlocked as exc:
            recorder.fail("; ".join(h.message for h in exc.result.hits))
            payload = {
                "type": "error",
                "code": "risk_blocked",
                "message": "选题未通过输入风险检查：" + "；".join(h.message for h in exc.result.hits),
                "risk": exc.result.summary(),
                "runId": recorder.run_id,
            }
            yield sse_line(payload)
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
            yield sse_line(payload)

    return sse_response(frames())


@router.post("/api/compose/revise")
async def revise(req: ReviseRequest, engine: EngineDep, user: EditorDep) -> ReviseResponse:
    """改稿：在已有草稿上按指令继续改，沿用原素材编号，只重跑出处与规范检查。

    无状态设计——上一版 article 与 sources 由前端带回，服务端不缓存草稿。
    未配置密钥 503；上游失败 502。
    """
    enforce_user_quota(user, "compose")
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


@router.post("/api/skills/plan")
async def skill_plan(req: SkillPlanRequest, engine: EngineDep, user: EditorDep) -> dict:
    """内容策划：按节点给选题清单，落草稿文件。"""
    enforce_user_quota(user, "compose")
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


@router.post("/api/skills/news")
async def skill_news(req: SkillNewsRequest, engine: EngineDep, user: EditorDep) -> dict:
    """新闻稿：要素卡走现有成稿流水线（news 文体），落草稿文件。"""
    enforce_user_quota(user, "compose")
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


@router.post("/api/skills/speech")
async def skill_speech(req: SkillSpeechRequest, engine: EngineDep, user: EditorDep) -> dict:
    """校长致辞：按活动要素写致辞稿，落草稿文件。"""
    enforce_user_quota(user, "compose")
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


@router.get("/api/skills")
def list_skills(user: UserDep) -> dict:
    """动态 skill 注册表：扫描 SKILL.md 得到的可用 skill 元数据（含版本、来源）。"""
    items = skill_registry.list_skills()
    return {"total": len(items), "items": items}


@router.post("/api/skills/run")
async def run_skill(req: SkillRunRequest, engine: EngineDep, user: EditorDep) -> dict:
    """按注册名执行 skill（动态分发）；停用、未注册或参数缺失返回 422。"""
    enforce_user_quota(user, "compose")
    try:
        return await skill_registry.run_skill(req.skill, req.params, rules=engine[0])
    except deepseek.DeepSeekNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except deepseek.DeepSeekUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/api/figure/{figure_id}")
def get_figure(figure_id: str) -> FileResponse:
    """按 id 下发往期推文里的真实配图。

    语料图片目录不在 git 里（含真实师生影像），只在本机存在；索引缺失或图被删时
    返回 404，前端显示占位，不影响正文阅读。
    """
    path = figures.resolve(figure_id)
    if path is None:
        raise HTTPException(status_code=404, detail=f"配图不存在：{figure_id}")
    return FileResponse(path)


@router.get("/api/figures/stats")
def figure_stats() -> dict:
    """配图库概况：各类图张数，用于确认索引状态。"""
    if not figures.available():
        return {"total": 0, "kinds": {}, "hint": "先执行 uv run python tools/build_figure_index.py"}
    return {"total": figures.available(), "kinds": dict(figures.kind_stats())}


@router.get("/api/archive")
def archive_list(q: str = "", month: str = "") -> ArchiveResponse:
    """往期公众号推文：按发布日期倒序，支持关键词与月份筛选。"""
    return ArchiveResponse(**archive.list_articles(q, month))


@router.get("/api/archive/article")
def archive_article(file: str) -> ArchiveArticleResponse:
    """单篇入库正文预览；文件名走白名单，防止读到语料目录外的文件。"""
    try:
        return ArchiveArticleResponse(**archive.article_detail(file))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
