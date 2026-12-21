"""一键成稿流水线：检索 → Agent 成稿 → 发前检查 → 自动修订 → 排版导出。

这是项目主线（RAG 知识库 + Agent → 可直发公众号文章）的最终形态：用户只给
一句话，后端把中间环节全部串完，最终直接给出可复制的干净稿。

职责边界（与 compose.py 一致，不重复实现）：
- 事实与出处来自确定性检索，校验结论来自 checker.py 规则引擎；
- 模型只做两件事：按编号素材写稿、按明确指令改稿；
- 本模块只负责编排顺序、发 SSE 步骤事件、在 error 级命中时自动修订一轮。

SSE 事件序列：
  meta    planned 步骤清单 + 文体
  step    某一步完成（含 detail）
  delta   成稿模型原文增量（JSON 片段，前端增量解析）
  done    完整结果（结构同 /api/compose，额外带 pipeline 轨迹）

自动修订只在发前检查有 error 时触发一轮，最多一次，避免无限往返烧 token。
"""

from __future__ import annotations

from typing import Any, AsyncIterator

import httpx

from . import blackboard, compose, deepseek, export_html, risk, styles, trace as trace_mod

# 计划步骤：revise 是条件步骤，触发时即时插入，不预先写进 planned
PLANNED_STEPS: list[dict[str, str]] = [
    {"id": "risk", "label": "输入风险检查"},
    {"id": "retrieve", "label": "检索语料"},
    {"id": "plan", "label": "大纲规划"},
    {"id": "compose", "label": "Agent 成稿"},
    {"id": "review", "label": "发前检查"},
    {"id": "export", "label": "排版导出"},
]

MAX_REVISIONS = 1
MAX_ISSUES_IN_INSTRUCTION = 5

# 长文阈值（按平台的字数要求判断）：公众号用户要求 >1000 字时自动启用大纲规划，
# 短稿 / 小红书照旧一次成稿。A/B 实测大纲对中短稿无稳定收益、耗时约 +1 倍，
# 只对长文启用（长文一次成稿最易结构松散）。
OUTLINE_ABOVE_CHARS: dict[str, int] = {"wechat": 1000}


def should_plan(ctx: dict, use_outline: bool = False, outline_above: int | None = None) -> bool:
    """是否为本次成稿启用大纲规划。

    - 显式 use_outline=True：始终启用（手动勾选/调试）；
    - outline_above 为 None：不自动启用；
    - 否则：公众号且用户字数要求 > 阈值时启用，平台阈值（长文默认 1000）优先。
    """
    if use_outline:
        return True
    if outline_above is None:
        return False
    platform_id = (ctx.get("platform") or {}).get("id", "")
    if platform_id != "wechat":
        return False
    threshold = OUTLINE_ABOVE_CHARS.get(platform_id, outline_above)
    word_limit = ctx.get("word_limit")
    return bool(word_limit and word_limit > threshold)


def revise_instruction(review: dict, max_items: int = MAX_ISSUES_IN_INSTRUCTION) -> str:
    """把 error 级命中转成改稿指令；没有 error 时返回空串，不触发修订。"""
    errors = [f for f in review.get("findings", []) if f.get("severity") == "error"]
    if not errors:
        return ""
    lines = ["发前检查发现以下规范问题，请按建议逐条修正，未点名的内容保持原样："]
    for f in errors[:max_items]:
        line = f"第{f.get('line')}行 {f.get('ruleId')}：{f.get('message')}"
        if f.get("suggestion"):
            line += f"；建议：{f['suggestion']}"
        lines.append(line)
    return "\n".join(lines)


def _strip_internal_fields(result: dict) -> dict:
    """done 结果与 /api/compose 对齐；修订接口带的 instruction 不属成稿结构。"""
    out = dict(result)
    out.pop("instruction", None)
    return out


# ---------- 输入侧风险闸门 ----------


async def _stage_risk(board: blackboard.RunBoard, topic: str) -> AsyncIterator[dict]:
    """阶段 0：输入侧风险闸门——选题本身越界则直接拦截，不进入检索与成稿。

    命中即抛 RiskBlocked（由调用方转 422 事件），同时把原因写进黑板与 trace。
    """
    board.claim("risk", actor="gatekeeper")
    result = risk.check_topic(topic)
    board.put("risk", result.summary())
    if result.blocked:
        board.fail("risk", detail="; ".join(h.message for h in result.hits))
        raise RiskBlocked(result)
    board.done("risk", detail="输入选题通过风险校验")
    yield {
        "type": "step",
        "id": "risk",
        "label": "输入风险检查",
        "detail": "通过",
    }


class RiskBlocked(Exception):
    """选题被风险闸门拦截；携带命中项供接口层转成 422。"""

    def __init__(self, result: "risk.RiskResult") -> None:
        self.result = result
        super().__init__("; ".join(h.message for h in result.hits))


# ---------- 黑板驱动：五个阶段各自只依赖黑板与参数 ----------


async def _stage_retrieve(
    board: blackboard.RunBoard,
    topic: str,
    rules: list[dict],
    settings: deepseek.Settings | None,
    style: str,
    platform: str,
    word_limit: int | None = None,
    search_query: str | None = None,
    outline: dict | None = None,
) -> AsyncIterator[dict]:
    """阶段 1：检索（确定性）——定平台与文体 + 混合检索素材 + 拼提示。

    search_query：按指定关键词重检索（首次检索不传，用选题全句）。
    outline：确认过的大纲——按每节小标题逐节检索素材，只改过的那节也能拿到对应素材。
    """
    board.claim("retrieve", actor="retriever")
    ctx = compose._prepare(
        topic, rules, style, settings, platform, word_limit, search_query=search_query, outline=outline
    )
    mode = ctx.get("mode", compose.MODE_GROUNDED)
    board.put("ctx", ctx)
    board.put("mode", mode)
    meta_event: dict[str, Any] = {
        "type": "meta",
        "style": styles.style_meta(ctx["spec"], style),
        "platform": ctx["platform"],
        "steps": PLANNED_STEPS,
        "sourceCount": len(ctx["blocks"]),
        "mode": mode,
    }
    yield meta_event
    terms = "、".join(ctx["meta"].get("terms") or [])[:60]
    prefix = "按大纲逐节检索：" if outline else ("按大纲关键词重新检索：" if search_query else "")
    detail = (
        f"{prefix}语料未覆盖该选题 · 通识兜底（检索词 {terms}）"
        if mode == compose.MODE_GENERAL
        else f"{prefix}命中 {len(ctx['blocks'])} 条候选素材，成稿后将逐段核对出处（检索词 {terms}）"
    )
    board.done("retrieve", detail=detail)
    yield {"type": "step", "id": "retrieve", "label": "检索语料", "detail": detail}


async def _stage_plan(
    board: blackboard.RunBoard,
    client: httpx.AsyncClient | None,
    enabled: bool,
    confirmed: dict | None = None,
) -> AsyncIterator[dict]:
    """阶段 1.5：规划——先用大纲定结构（标题/导语/小节要点），成稿按大纲写。

    两种来源：
    - confirmed：用户在「大纲确认」环节改好/确认过的大纲，直接用，不再调模型；
    - 否则 enabled=True 时现调生成大纲。
    enabled=False 时直接跳过，流水线与之前完全一致。
    大纲失败不阻断成稿：标记 skipped，由 compose 按原策略一次成稿。
    """
    if confirmed:
        board.claim("plan", actor="planner")
        board.put("outline", confirmed)
        board.put("outlineConfirmed", True)
        n = len(confirmed.get("sections") or [])
        detail = f"已确认大纲 {n} 节：{confirmed.get('title') or '（未命名）'}"
        board.done("plan", detail=detail)
        yield {"type": "step", "id": "plan", "label": "大纲规划", "detail": detail, "outline": confirmed}
        return
    if not enabled:
        board.skip("plan", reason="未开启大纲规划")
        return
    board.claim("plan", actor="planner")
    try:
        outline = await compose.plan_outline(board.get("ctx"), client, topic=board.topic)
    except Exception as exc:  # 规划失败降级为一次成稿
        board.skip("plan", reason=f"大纲生成失败：{exc}")
        yield {"type": "step", "id": "plan", "label": "大纲规划", "detail": f"跳过（{exc}）"}
        return
    board.put("outline", outline)
    n = len(outline.get("sections") or [])
    detail = f"已规划 {n} 节：{outline.get('title') or '（未命名）'}"
    board.done("plan", detail=detail)
    # 把大纲结构随步骤事件下发：前端据此渲染「大纲」卡片，让用户看到「先规划、再成稿」不是空话
    yield {"type": "step", "id": "plan", "label": "大纲规划", "detail": detail, "outline": outline}


async def _stage_compose(
    board: blackboard.RunBoard,
    client: httpx.AsyncClient | None,
) -> AsyncIterator[dict]:
    """阶段 2：成稿（模型）——逐字吐原始 JSON 片段，解析后写回黑板。"""
    ctx = board.get("ctx")
    mode = board.get("mode")
    outline = board.get("outline")
    user_prompt = ctx["user_prompt"]
    if outline:
        # 大纲存在：追加到用户提示末尾。确认过的大纲只用骨架（标题 + 各节小标题），
        # 不拼旧的 lead/points——用户可能改过标题，旧要点会自相矛盾。
        confirmed = bool(board.get("outlineConfirmed"))
        section_refs = ((ctx.get("meta") or {}).get("sectionRefs") or []) if confirmed else []
        user_prompt = (
            f"{user_prompt}\n\n"
            f"{compose.outline_prompt_block(outline, include_points=not confirmed, section_refs=section_refs)}"
        )
    board.claim("compose", actor="writer")
    buf: list[str] = []
    async for delta in compose._stream_model_raw(
        ctx["cfg"], ctx["system_prompt"], user_prompt, client
    ):
        buf.append(delta)
        yield {"type": "delta", "text": delta}

    article = compose.parse_article("".join(buf))
    if not article.get("sections"):
        raise deepseek.DeepSeekUnavailable("模型返回内容不完整，请重试")
    prepared = compose.check_citations(article, ctx["blocks"], mode)
    board.put("article", article)
    board.put("prepared", prepared)
    paragraph_count = prepared.get("paragraphCount", 0)
    general_count = prepared.get("generalParagraphs", 0)
    compose_detail = (
        f"完成 {paragraph_count} 段（{general_count} 段通识撰写，需核对）"
        if general_count
        else f"完成 {paragraph_count} 个有据段落"
    )
    board.done("compose", detail=compose_detail)
    yield {"type": "step", "id": "compose", "label": "Agent 成稿", "detail": compose_detail}


async def _stage_review(
    board: blackboard.RunBoard,
    topic: str,
    rules: list[dict],
    style: str,
) -> AsyncIterator[dict]:
    """阶段 3：发前检查（确定性规则引擎）——先组装一次，拿到 review 再决定是否修订。"""
    board.claim("review", actor="checker")
    result = compose._assemble(topic, board.get("article"), board.get("ctx"), rules, style)
    board.put("result", result)
    initial_counts = dict(result["review"]["counts"])
    board.put("initialCounts", initial_counts)
    review_detail = f"{initial_counts.get('error', 0)} 错 / {initial_counts.get('warn', 0)} 警"
    board.done("review", detail=review_detail)
    yield {
        "type": "step",
        "id": "review",
        "label": "发前检查",
        "detail": review_detail,
        "review": result["review"],
    }


async def _stage_revise(
    board: blackboard.RunBoard,
    topic: str,
    rules: list[dict],
    client: httpx.AsyncClient | None,
    style: str,
    auto_revise: bool,
) -> AsyncIterator[dict]:
    """阶段 4：自动修订（条件）——只在 error 级命中时转一轮，避免把 warn 也当错误改。"""
    initial_counts = board.get("initialCounts")
    result = board.get("result")
    if not (auto_revise and initial_counts.get("error", 0) > 0):
        board.skip("revise", reason="没有需要修订的 error")
        return
    instruction = revise_instruction(result["review"])
    if not instruction:
        board.skip("revise", reason="没有可执行的改稿指令")
        return
    board.claim("revise", actor="reviser")
    detail = f"修正 {initial_counts['error']} 项规范问题"
    yield {"type": "step", "id": "revise", "label": "自动修订", "detail": detail}
    trace: list[dict[str, Any]] = []
    for _ in range(MAX_REVISIONS):
        revised = await compose.revise_article(
            topic,
            result["article"],
            instruction,
            board.get("ctx")["blocks"],
            board.get("ctx")["rule_items"],
            rules,
            settings=board.get("ctx")["cfg"],
            client=client,
            style=style,
            platform=board.get("ctx")["platform"]["id"],
        )
        result = revised
        trace.append(
            {
                "instruction": instruction,
                "before": initial_counts,
                "after": dict(revised["review"]["counts"]),
            }
        )
    board.put("result", result)
    board.put("revisions", trace)
    board.done("revise", detail=detail)


def _stage_export(board: blackboard.RunBoard) -> dict[str, Any]:
    """阶段 5：导出——公众号出内联样式 HTML，小红书出可直接粘贴的纯文本。"""
    board.claim("export", actor="exporter")
    result = board.get("result")
    if result.get("plain"):
        detail = f"小红书纯文本已就绪 · {len(result['plain'])} 字符"
    else:
        detail = f"内联样式 HTML 已就绪 · {len(result.get('html', ''))} 字符"
    board.done("export", detail=detail)
    return {"type": "step", "id": "export", "label": "排版导出", "detail": detail}


async def run_pipeline_stream(
    topic: str,
    rules: list[dict],
    settings: deepseek.Settings | None = None,
    client: httpx.AsyncClient | None = None,
    style: str = "auto",
    auto_revise: bool = True,
    platform: str = styles.DEFAULT_PLATFORM,
    recorder: "trace_mod.RunRecorder | None" = None,
    use_outline: bool = False,
    outline_above: int | None = None,
    word_limit: int | None = None,
    confirmed_outline: dict | None = None,
) -> AsyncIterator[dict]:
    """端到端成稿，逐步发步骤事件；最终 done 的 result 可直接下发前端。

    内部由黑板（RunBoard）驱动：五个阶段各自「认领任务 → 读产物 → 写产物」，
    阶段之间不互相调用；以后换编排（多 Agent 并发/条件跳转）只换调度，不动阶段实现。
    """
    board = blackboard.RunBoard(
        run_id=recorder.run_id if recorder is not None else blackboard.new_board_id(),
        topic=topic,
        platform=platform,
        style=style,
    )
    board.plan(PLANNED_STEPS)

    def _record(step_event: dict[str, Any]) -> None:
        if recorder is not None:
            recorder.step(
                {"id": step_event.get("id"), "label": step_event.get("label"), "detail": step_event.get("detail")}
            )

    # 0. 输入侧风险闸门：命中则抛 RiskBlocked，由调用方转 422 / error 事件
    async for event in _stage_risk(board, topic):
        if event["type"] == "step":
            _record(event)
        yield event

    # 1. 检索
    async for event in _stage_retrieve(board, topic, rules, settings, style, platform, word_limit):
        if event["type"] == "meta" and recorder is not None:
            event["runId"] = recorder.run_id
        if event["type"] == "step":
            _record(event)
        yield event

    # 1.5 规划（已确认大纲 / 预览开关 / 长文阈值）：定大纲，成稿按大纲写；失败自动降级
    # 需要在 retrieve 之后判断：字数要求是从选题里解析出来的（ctx["word_limit"]）。
    plan = bool(confirmed_outline) or should_plan(board.get("ctx") or {}, use_outline, outline_above)
    if not plan:
        # 两种未启用：显式关闭、或阈值自动模式但字数没到/不是公众号。
        # 都记一条跳过原因，轨迹里能看出「为什么没规划」。
        ctx = board.get("ctx") or {}
        limit = ctx.get("word_limit")
        platform_id = (ctx.get("platform") or {}).get("id", "")
        if outline_above is None:
            reason = "未开启大纲规划"
        elif platform_id != "wechat":
            reason = "小红书不启用大纲规划"
        else:
            threshold = OUTLINE_ABOVE_CHARS.get(platform_id, outline_above)
            reason = f"字数要求 {limit or '未指定'} ≤ {threshold} 字，未启用大纲规划"
        board.skip("plan", reason=reason)
    else:
        async for event in _stage_plan(board, client, True, confirmed_outline):
            if event["type"] == "step":
                _record(event)
            yield event

    # 1.6 确认大纲后按每节小标题逐节重新检索：只改某一节（如第 3 节改成「学生生源」）时，
    # 该节能拿到对应素材，其他节仍用自己的素材，大纲结构与标题不被改动
    if confirmed_outline:
        async for event in _stage_retrieve(
            board, topic, rules, settings, style, platform, word_limit, outline=confirmed_outline
        ):
            if event["type"] == "step":
                _record(event)
            yield event

    # 2. 成稿（若有大纲，拼进 user_prompt；确认过的大纲只按骨架约束，不拼旧要点）
    async for event in _stage_compose(board, client):
        if event["type"] == "step":
            _record(event)
        yield event

    # 3. 发前检查
    async for event in _stage_review(board, topic, rules, style):
        if event["type"] == "step":
            _record(event)
        yield event

    # 4. 自动修订（条件）
    async for event in _stage_revise(board, topic, rules, client, style, auto_revise):
        if event["type"] == "step":
            _record(event)
        yield event

    # 5. 导出
    export_event = _stage_export(board)
    _record(export_event)
    yield export_event

    result = board.get("result")
    final = _strip_internal_fields(result)
    final["pipeline"] = {
        "autoRevise": auto_revise,
        "revisions": board.get("revisions") or [],
        "finalCounts": result["review"]["counts"],
        "board": board.summary(),
    }
    if recorder is not None:
        recorder.finish(final)
    yield {"type": "done", "result": final}
