"""MCP 工具服务：把 Agent 工具与三个 skill 暴露为标准 MCP Server。

用途：外部支持 MCP 的客户端（Claude Desktop / Claude Code / Cursor / WorkBuddy 等）
无需本机 CLI 包装，直接调用「查规范、搜档案、校验稿件、成稿、内容策划、新闻稿、校长致辞」。

工具清单（与 api/agent.py 的 TOOLS 对齐，另加三个 skill）：
  只读查询：search_rules / search_archive / compare_rule_versions / archive_timeline
  校验：    review_draft
  成稿：    draft_article / recommend_figures
  三个 skill：content_plan / news_release / principal_speech

传输方式：
  - stdio（默认，本地客户端推荐）：`python -m api.mcp_server`
  - streamable-http（远程/常驻）：`python -m api.mcp_server --transport streamable-http --port 8010`
    默认只绑 127.0.0.1；该模式没有额外鉴权，不要把端口直接暴露到公网。

配置复用 deepseek.Settings（campus-kb/.env）：CAMPUS_AI_PROVIDER 支持 deepseek/openai/ollama/mock；
成稿类工具需要可用模型，查询/校验类工具无需密钥。
生成结果除正文外会写到 data/skill-drafts/ 草稿文件（本地、不入库），返回值里带路径。
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import re
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

import checker

from . import (
    agent,
    compose,
    deepseek,
    figures,
    jobs as jobs_store,
    kb as kb_store,
    mcp_guard,
    skill_registry,
    skills,
    tool_risk,
)

logger = logging.getLogger(__name__)


def _risk_annotations(risk: str) -> ToolAnnotations:
    if risk == tool_risk.READ:
        return ToolAnnotations(read_only_hint=True)
    if risk == tool_risk.DESTRUCTIVE:
        return ToolAnnotations(read_only_hint=False, destructive_hint=True)
    return ToolAnnotations(read_only_hint=False, destructive_hint=False)


def _risk_tool(risk: str):
    """@mcp.tool 的包装：工具清单带 `_meta.risk` 与标准 ToolAnnotations 提示。

    destructive 级基础工具须在函数签名里自行加 `confirm: bool = False` 与
    `approval_id: str = ""`（前者供 T1.1 确认，后者供 T1.3 审批消费）；
    skill 工具由 _wrap_skill 自动补这两个参数。
    """
    return mcp.tool(meta={"risk": risk}, annotations=_risk_annotations(risk))

mcp = MCPServer(
    name="campus-kb",
    instructions=(
        "香港城市大学（东莞）媒体传讯处内容知识库服务："
        "写作规范与档案检索（search_rules / search_archive / compare_rule_versions / archive_timeline）、"
        "稿件规范校验（review_draft）、公众号/小红书成稿（draft_article / recommend_figures），"
        "以及由 SKILL.md 注册表动态提供的 skill 工具（内容策划 / 新闻稿 / 校长致辞等，见 list_skills）。"
        "长任务可用 submit_article_job / submit_skill_job 提交为异步任务，再用 get_job 轮询；"
        "HTTP 传输需在请求头带 API Key，工具调用按主体限流。"
        "校验结论只复述 review_draft 工具返回的命中，不得自行增减严重程度；"
        "成稿正文中的事实以工具返回结果为准。"
    ),
    middleware=[mcp_guard.guard_middleware],
)


def _settings() -> deepseek.Settings:
    return deepseek.get_settings()


def _rules() -> list[dict[str, Any]]:
    loaded, _skipped = checker.load_rules()
    return loaded


async def _run(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """复用 Agent 的工具分发器跑一次工具（每次独立，不跨调用保留草稿）。"""
    execute = agent.make_executor(_rules(), settings=_settings())
    return await execute(name, args)


def _error_text(exc: Exception) -> str:
    return f"错误：{exc}"


def _result_text(res: dict[str, Any]) -> str:
    return str(res.get("text") or res.get("structured") or "")


# ---------------------------------------------------------------- 只读查询


@_risk_tool(tool_risk.READ)
async def search_rules(keyword: str) -> str:
    """查询写作规范与规则（标点、校名、序数、标题等）。keyword 为检索关键词或短语。"""
    res = await _run("search_rules", {"keyword": keyword})
    return _result_text(res)


@_risk_tool(tool_risk.READ)
async def search_archive(query: str) -> str:
    """在本校历史档案与往期推文中混合检索（词面 + 语义）。query 可用自然语言，结果带文件名与行号。"""
    res = await _run("search_archive", {"query": query})
    return _result_text(res)


@_risk_tool(tool_risk.READ)
async def compare_rule_versions(topic: str = "") -> str:
    """对比写作规范的现行版本与旧版/已废止口径。topic 可留空表示全部口径。"""
    res = await _run("compare_rule_versions", {"topic": topic})
    return _result_text(res)


@_risk_tool(tool_risk.READ)
async def archive_timeline(topic: str) -> str:
    """按主题检索档案并按文件名日期排成时间线，返回日期、文件名与摘录。"""
    res = await _run("archive_timeline", {"topic": topic})
    return _result_text(res)


@_risk_tool(tool_risk.READ)
async def topic_ideas(month: str = "", topic: str = "") -> str:
    """选题参谋：按月份或主题列出本校往期推文，给出可续写的选题清单（带出处）。month 如「9月」「2026-09」。"""
    res = await _run("topic_ideas", {"month": month, "topic": topic})
    return _result_text(res)


# ---------------------------------------------------------------- 校验


@_risk_tool(tool_risk.READ)
async def review_draft(content: str) -> str:
    """用确定性规则引擎校验一段稿件正文是否符合校内写作规范，返回命中的问题与改法。"""
    res = await _run("review_draft", {"content": content})
    return _result_text(res)


# ---------------------------------------------------------------- 成稿


def _format_draft(structured: dict[str, Any], markdown: str, draft_path: str) -> str:
    title = structured.get("title", "")
    platform = (structured.get("platform") or {}).get("name") or "微信公众号"
    style = structured.get("style") or {}
    style_label = style.get("label") or style.get("id") or "auto"
    mode = structured.get("mode", "")
    mode_note = "逐段有据" if mode == "grounded" else "含通识段落（发布前请核实）"
    review = structured.get("review") or {}
    header = (
        f"《{title}》｜{platform} · {style_label}｜{mode_note}\n"
        f"发前规范检查：error {review.get('error', 0)} / warn {review.get('warn', 0)} / "
        f"info {review.get('info', 0)}（总 {review.get('total', 0)} 项）\n"
        f"草稿文件：{draft_path}\n\n---\n\n"
    )
    return header + markdown


@_risk_tool(tool_risk.WRITE)
async def draft_article(
    topic: str, platform: str = "wechat", style: str = "auto", confirm: bool = False
) -> str:
    """围绕选题生成完整公众号/小红书草稿：检索本校素材 → 成稿 → 引用核对 → 规范检查 → 配图。

    topic：写作要求；platform：wechat（默认）或 xhs；style：auto/news/celebration/speech/note/flash。
    返回标题、模式、发前检查、草稿文件路径与完整 Markdown 正文。
    写操作：调用时需显式传 confirm=true。
    """
    try:
        res = await _run("draft_article", {"topic": topic, "platform": platform, "style": style})
    except (deepseek.DeepSeekNotConfigured, deepseek.DeepSeekUnavailable, ValueError) as exc:
        return _error_text(exc)
    structured = res.get("structured") or {}
    if structured.get("error"):
        return _result_text(res)
    markdown = str(structured.get("markdown") or structured.get("plain") or "")
    draft_path = skills.save_draft("draft", str(structured.get("title") or ""), markdown)
    return _format_draft(structured, markdown, draft_path)


_HEADING_RE = re.compile(r"^#{1,3}\s+(.+?)\s*$")


def _sections_from_markdown(markdown: str) -> list[dict[str, Any]]:
    """把 Markdown 草稿拆成 {heading, paragraphs:[{text}]}，供配图模块按节匹配。"""
    sections: list[dict[str, Any]] = []
    heading = ""
    buf: list[str] = []

    def flush() -> None:
        nonlocal buf
        if heading or buf:
            sections.append({
                "heading": heading,
                "paragraphs": [{"text": line} for line in buf if line.strip()],
            })
        buf = []

    for raw in markdown.splitlines():
        line = raw.strip()
        m = _HEADING_RE.match(line)
        if m:
            flush()
            heading = m.group(1).strip()
            continue
        if not line or line == "---" or line.startswith("〔配图占位"):
            continue
        buf.append(line)
    flush()
    return sections


@_risk_tool(tool_risk.READ)
async def recommend_figures(markdown: str) -> str:
    """为草稿各节匹配本校往期推文配图占位与图注（只给图注与来源，不嵌图片链接）。markdown 为稿件正文。"""
    sections = _sections_from_markdown(markdown)
    if not sections:
        return "正文为空，无法配图。"
    try:
        figs = figures.recommend(sections)
    except figures.FigureIndexMissing as exc:
        return _error_text(exc)
    if not figs:
        return "未找到关联度足够的往期配图，建议自行配图。"
    return compose.figures_to_markdown(figs)


# ---------------------------------------------------------------- 异步任务（复用 jobs.py 幂等/重试/死信）

_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()
_RUNNING_JOBS: set[str] = set()


def _model_ready() -> str | None:
    if not _settings().configured:
        return "未配置模型密钥：请设置 DEEPSEEK_API_KEY 或 CAMPUS_AI_PROVIDER"
    return None


async def _run_job_bg(job_id: str) -> None:
    try:
        await jobs_store.claim_and_run(job_id, _rules(), settings=_settings())
    except Exception:  # noqa: BLE001 - 后台任务异常只记日志，状态已落盘
        logger.exception("MCP 后台任务执行失败：%s", job_id)


def _start_job(job_id: str) -> bool:
    """在当前事件循环拉起任务；同一任务已在运行时跳过（防重复执行）。

    `CAMPUS_INPROCESS_JOBS=0` 时不在本进程执行，只入队等独立 worker 认领。
    """
    if not jobs_store.inprocess_jobs_enabled():
        return False
    if job_id in _RUNNING_JOBS:
        return False
    _RUNNING_JOBS.add(job_id)
    task = asyncio.get_running_loop().create_task(_run_job_bg(job_id))
    _BACKGROUND_TASKS.add(task)

    def _done(t: asyncio.Task[Any]) -> None:
        _BACKGROUND_TASKS.discard(t)
        _RUNNING_JOBS.discard(job_id)

    task.add_done_callback(_done)
    return True


def _job_submit_payload(job: dict[str, Any], *, replayed: bool) -> str:
    data = jobs_store.summarize(job)
    data.update({
        "replayed": replayed,
        "items": [
            {"topic": it.get("topic"), "status": it.get("status"), "attempts": it.get("attempts", 0)}
            for it in job.get("items") or []
        ],
    })
    return json.dumps(data, ensure_ascii=False, indent=2)


@_risk_tool(tool_risk.WRITE)
async def submit_article_job(
    topics: list[str],
    platform: str = "wechat",
    style: str = "auto",
    auto_revise: bool = True,
    word_limit: int | None = None,
    idempotency_key: str = "",
    confirm: bool = False,
) -> str:
    """提交异步批量成稿任务（1–10 条选题），立即返回 jobId；用 get_job 轮询结果。

    复用任务队列的幂等键、指数退避重试（最多 3 次）、死信与恢复机制。
    idempotency_key 相同的重复提交返回原任务（replayed=true），不会重复建单。
    写操作：调用时需显式传 confirm=true。
    """
    missing = _model_ready()
    if missing:
        return _error_text(ValueError(missing))
    try:
        job = jobs_store.create_job(
            topics,
            platform=platform,
            style=style,
            auto_revise=auto_revise,
            word_limit=word_limit,
            idempotency_key=idempotency_key or None,
        )
    except ValueError as exc:
        return _error_text(exc)
    replayed = bool(job.get("replayed"))
    if not replayed:
        _start_job(job["id"])
    return _job_submit_payload(job, replayed=replayed)


@_risk_tool(tool_risk.WRITE)
async def submit_skill_job(
    skill: str,
    params: dict[str, Any] | None = None,
    idempotency_key: str = "",
    confirm: bool = False,
) -> str:
    """提交异步 skill 任务（内容策划 / 新闻稿 / 校长致辞），立即返回 jobId；用 get_job 轮询。

    skill 填 list_skills 返回的 name（或 mcpTool 对应的 skill 名，如 campus-content-plan）；
    params 为对应 skill 的参数对象（如 {"node": "开学", "count": 3}）。
    提交前即校验 skill 是否存在/启用/必填参数齐全；后台执行复用同一套幂等、重试与死信机制。
    写操作：调用时需显式传 confirm=true。
    """
    missing = _model_ready()
    if missing:
        return _error_text(ValueError(missing))
    name = str(skill or "").strip()
    # 允许传 mcpTool 名（content_plan）或 skill name（campus-content-plan）
    if name and skill_registry.get_skill(name) is None:
        for meta in skill_registry.list_skills(include_disabled=True):
            if meta.get("mcpTool") == name:
                name = meta["name"]
                break
    try:
        job = jobs_store.create_skill_job(
            name, params or {}, idempotency_key=idempotency_key or None
        )
    except ValueError as exc:
        return _error_text(exc)
    replayed = bool(job.get("replayed"))
    if not replayed:
        _start_job(job["id"])
    return _job_submit_payload(job, replayed=replayed)


@_risk_tool(tool_risk.READ)
def get_job(job_id: str) -> str:
    """查询异步任务进度与结果（JSON）：status、各条状态/重试次数，完成后含结果摘要或 skill 产出。"""
    try:
        job = jobs_store.load_job(job_id)
    except ValueError as exc:
        return _error_text(exc)
    if job is None:
        return _error_text(ValueError("任务不存在"))
    return json.dumps(job, ensure_ascii=False, indent=2)


@_risk_tool(tool_risk.WRITE)
async def retry_job(job_id: str, confirm: bool = False) -> str:
    """重试/恢复异步任务：失败或死信条目重新入队；中断（停在 running）的任务从非终态条目续跑。写操作：需显式传 confirm=true。"""
    try:
        job = jobs_store.load_job(job_id)
    except ValueError as exc:
        return _error_text(exc)
    if job is None:
        return _error_text(ValueError("任务不存在"))
    if job_id in _RUNNING_JOBS:
        return _error_text(ValueError("任务正在运行中，无需重试"))
    try:
        out = jobs_store.requeue_failed(job_id)
    except ValueError:
        try:
            out = jobs_store.resume_job(job_id)
        except ValueError as exc:
            return _error_text(exc)
    started = _start_job(job_id)
    data = jobs_store.summarize(jobs_store.load_job(job_id) or job)
    data.update({"restarted": started, **{k: v for k, v in out.items() if k in ("requeued", "resumed")}})
    return json.dumps(data, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------- 知识库在线运维（T1.4）


@_risk_tool(tool_risk.READ)
def list_kb_docs(scope: str = "public") -> str:
    """列出知识库文档（文档名、归属档、字数、更新时间）；scope: public（默认）/ internal / all。"""
    try:
        rows = kb_store.list_docs(scope)
    except kb_store.KbError as exc:
        return _error_text(exc)
    return json.dumps({"total": len(rows), "items": rows}, ensure_ascii=False, indent=2)


@_risk_tool(tool_risk.READ)
def read_kb_doc(name: str) -> str:
    """读取知识库文档全文与元信息（name 为文档名，可带或不带 .txt）。"""
    try:
        row = kb_store.read_doc(name)
    except kb_store.KbError as exc:
        return _error_text(exc)
    return json.dumps(row, ensure_ascii=False, indent=2)


@_risk_tool(tool_risk.WRITE)
def save_kb_doc(name: str, content: str, confirm: bool = False) -> str:
    """新建或更新知识库文档（name 为文档名，content 为 UTF-8 正文）；改动立即可被检索。
    写操作：调用时需显式传 confirm=true。
    """
    try:
        row = kb_store.save_doc(name, content, actor="mcp")
    except kb_store.KbError as exc:
        return _error_text(exc)
    return json.dumps(row, ensure_ascii=False, indent=2)


@_risk_tool(tool_risk.DESTRUCTIVE)
def delete_kb_doc(name: str, confirm: bool = False, approval_id: str = "") -> str:
    """删除知识库文档（不可逆）。destructive 级：需 confirm=true 并经管理员人工审批。
    """
    try:
        row = kb_store.delete_doc(name, actor="mcp")
    except kb_store.KbError as exc:
        return _error_text(exc)
    return json.dumps(row, ensure_ascii=False, indent=2)


@_risk_tool(tool_risk.WRITE)
def rebuild_kb_index(warm_vectors: bool = True, confirm: bool = False) -> str:
    """清空并全量重建知识库检索索引（分块 / BM25 / 可选向量）。写操作：需 confirm=true。"""
    try:
        row = kb_store.rebuild_index(actor="mcp", warm_vectors=warm_vectors)
    except kb_store.KbError as exc:
        return _error_text(exc)
    return json.dumps(row, ensure_ascii=False, indent=2)


@_risk_tool(tool_risk.READ)
def list_kb_snapshots() -> str:
    """列出知识库快照（id、时间、备注、文件数、字节数）。"""
    rows = kb_store.list_snapshots()
    return json.dumps({"total": len(rows), "items": rows}, ensure_ascii=False, indent=2)


@_risk_tool(tool_risk.WRITE)
def create_kb_snapshot(label: str = "", confirm: bool = False) -> str:
    """创建知识库快照（语料正文打包 zip，带 sha256 清单）。写操作：需 confirm=true。"""
    try:
        row = kb_store.create_snapshot(label, actor="mcp")
    except kb_store.KbError as exc:
        return _error_text(exc)
    return json.dumps(row, ensure_ascii=False, indent=2)


@_risk_tool(tool_risk.DESTRUCTIVE)
def rollback_kb_snapshot(
    snapshot_id: str, confirm: bool = False, approval_id: str = ""
) -> str:
    """回滚知识库到指定快照（会覆盖当前语料并删除快照外的新文档）。destructive 级：
    需 confirm=true 并经管理员人工审批。
    """
    try:
        row = kb_store.rollback_snapshot(snapshot_id, actor="mcp")
    except kb_store.KbError as exc:
        return _error_text(exc)
    return json.dumps(row, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------- skill（由 SKILL.md 注册表动态注册）

_BASE_TOOLS = frozenset({
    "search_rules",
    "search_archive",
    "compare_rule_versions",
    "archive_timeline",
    "topic_ideas",
    "review_draft",
    "draft_article",
    "recommend_figures",
    "list_skills",
    "submit_article_job",
    "submit_skill_job",
    "get_job",
    "retry_job",
    "list_kb_docs",
    "read_kb_doc",
    "save_kb_doc",
    "delete_kb_doc",
    "rebuild_kb_index",
    "list_kb_snapshots",
    "create_kb_snapshot",
    "rollback_kb_snapshot",
})
_skill_tool_names: set[str] = set()


def _tool_name(meta: dict[str, Any]) -> str:
    """MCP 工具名：优先 SKILL.md 的 mcp_tool，其次内置映射，最后由 skill 名派生。"""
    return tool_risk.skill_tool_name(meta)


def _format_skill_result(res: dict[str, Any]) -> str:
    markdown = str(res.get("markdown") or "")
    draft = str(res.get("draftPath") or "")
    if res.get("kind") == "news":
        structured = {
            "title": res.get("title", ""),
            "platform": res.get("platform"),
            "style": res.get("style"),
            "mode": (res.get("citations") or {}).get("mode", ""),
            "review": (res.get("review") or {}).get("counts", {}),
        }
        return _format_draft(structured, markdown, draft)
    return f"草稿文件：{draft}\n\n---\n\n{markdown}"


def _wrap_skill(meta: dict[str, Any]):
    """把注册表里的一个 skill 包成 MCP 工具；参数签名取自 handler，分发走 run_skill。

    非 read 风险的 skill 额外暴露 `confirm: bool = False` 参数（由授权中间件校验，
    handler 不接收该参数，进入分发前弹出）；destructive 级还会暴露
    `approval_id: str = ""` 供审批单消费（同样在分发前弹出）。
    """
    skill_name = str(meta["name"])
    tool_name = _tool_name(meta)
    risk = tool_risk.skill_meta_risk(meta)

    async def _tool(**kwargs: Any) -> str:
        kwargs.pop("confirm", None)
        kwargs.pop("approval_id", None)
        try:
            res = await skill_registry.run_skill(
                skill_name, kwargs, rules=_rules(), settings=_settings()
            )
        except (deepseek.DeepSeekNotConfigured, deepseek.DeepSeekUnavailable, ValueError) as exc:
            return _error_text(exc)
        return _format_skill_result(res)

    handler = getattr(skills, str(meta.get("handler") or ""), None)
    if callable(handler):
        params = [
            param
            for key, param in inspect.signature(handler).parameters.items()
            if key not in ("rules", "settings", "client", "instructions")
            and param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        ]
        if risk != tool_risk.READ:
            params.append(
                inspect.Parameter(
                    "confirm",
                    inspect.Parameter.KEYWORD_ONLY,
                    default=False,
                    annotation=bool,
                )
            )
        if risk == tool_risk.DESTRUCTIVE:
            params.append(
                inspect.Parameter(
                    "approval_id",
                    inspect.Parameter.KEYWORD_ONLY,
                    default="",
                    annotation=str,
                )
            )
        _tool.__signature__ = inspect.Signature(params, return_annotation=str)  # type: ignore[attr-defined]
    _tool.__name__ = tool_name
    _tool.__doc__ = str(meta.get("description") or f"{skill_name} skill")
    return tool_name, _tool


def sync_skill_tools() -> list[str]:
    """按注册表同步 MCP skill 工具：新增/启用的加上，停用/移除的摘掉。

    工具名与参数都来自 SKILL.md（mcp_tool + handler 签名），所以新增一个
    SKILL.md 并重启服务即可多一个 MCP 工具，不用在 MCP 服务里写死。
    """
    desired: dict[str, Any] = {}
    risks: dict[str, str] = {}
    for meta in skill_registry.list_skills():
        if not meta.get("handler"):
            continue
        name, tool = _wrap_skill(meta)
        if name in _BASE_TOOLS:
            continue
        desired[name] = tool
        risks[name] = tool_risk.skill_meta_risk(meta)
    for name in sorted(_skill_tool_names - set(desired)):
        try:
            mcp.remove_tool(name)
        except Exception:  # noqa: BLE001 - 移除失败不阻塞其它工具注册
            pass
        _skill_tool_names.discard(name)
    for name, tool in desired.items():
        if name in _skill_tool_names:
            continue
        risk = risks[name]
        mcp.add_tool(
            tool,
            name=name,
            description=str(tool.__doc__ or name),
            meta={"risk": risk},
            annotations=_risk_annotations(risk),
        )
        _skill_tool_names.add(name)
    return sorted(_skill_tool_names)


@_risk_tool(tool_risk.READ)
def list_skills() -> str:
    """列出当前可用的 skill 及其元数据（名称、说明、版本、风险级别、是否启用、对应 MCP 工具名）。"""
    items = skill_registry.list_skills()
    return json.dumps({"total": len(items), "items": items}, ensure_ascii=False, indent=2)


sync_skill_tools()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="campus-kb MCP 工具服务（stdio / streamable-http）")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="streamable-http 监听地址")
    parser.add_argument("--port", type=int, default=8010, help="streamable-http 监听端口")
    args = parser.parse_args(argv)
    sync_skill_tools()
    if args.transport == "stdio":
        mcp.run()
    else:
        mcp.run(transport="streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
