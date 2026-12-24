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
import re
from typing import Any

from mcp.server.mcpserver import MCPServer

import checker

from . import agent, compose, deepseek, figures, skills

mcp = MCPServer(
    name="campus-kb",
    instructions=(
        "香港城市大学（东莞）媒体传讯处内容知识库服务："
        "写作规范与档案检索（search_rules / search_archive / compare_rule_versions / archive_timeline）、"
        "稿件规范校验（review_draft）、公众号/小红书成稿（draft_article / recommend_figures），"
        "以及内容策划 / 新闻稿 / 校长致辞三个 skill（content_plan / news_release / principal_speech）。"
        "校验结论只复述 review_draft 工具返回的命中，不得自行增减严重程度；"
        "成稿正文中的事实以工具返回结果为准。"
    ),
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


@mcp.tool()
async def search_rules(keyword: str) -> str:
    """查询写作规范与规则（标点、校名、序数、标题等）。keyword 为检索关键词或短语。"""
    res = await _run("search_rules", {"keyword": keyword})
    return _result_text(res)


@mcp.tool()
async def search_archive(query: str) -> str:
    """在本校历史档案与往期推文中混合检索（词面 + 语义）。query 可用自然语言，结果带文件名与行号。"""
    res = await _run("search_archive", {"query": query})
    return _result_text(res)


@mcp.tool()
async def compare_rule_versions(topic: str = "") -> str:
    """对比写作规范的现行版本与旧版/已废止口径。topic 可留空表示全部口径。"""
    res = await _run("compare_rule_versions", {"topic": topic})
    return _result_text(res)


@mcp.tool()
async def archive_timeline(topic: str) -> str:
    """按主题检索档案并按文件名日期排成时间线，返回日期、文件名与摘录。"""
    res = await _run("archive_timeline", {"topic": topic})
    return _result_text(res)


@mcp.tool()
async def topic_ideas(month: str = "", topic: str = "") -> str:
    """选题参谋：按月份或主题列出本校往期推文，给出可续写的选题清单（带出处）。month 如「9月」「2026-09」。"""
    res = await _run("topic_ideas", {"month": month, "topic": topic})
    return _result_text(res)


# ---------------------------------------------------------------- 校验


@mcp.tool()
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


@mcp.tool()
async def draft_article(topic: str, platform: str = "wechat", style: str = "auto") -> str:
    """围绕选题生成完整公众号/小红书草稿：检索本校素材 → 成稿 → 引用核对 → 规范检查 → 配图。

    topic：写作要求；platform：wechat（默认）或 xhs；style：auto/news/celebration/speech/note/flash。
    返回标题、模式、发前检查、草稿文件路径与完整 Markdown 正文。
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


@mcp.tool()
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


# ---------------------------------------------------------------- 三个 skill


@mcp.tool()
async def content_plan(
    node: str,
    period: str = "",
    platform: str = "wechat",
    count: int = 5,
    focus: str = "",
) -> str:
    """内容策划：按节点（开学/毕业/招生/科研/活动/节日/校庆等）给出可直接执行的选题清单、发布时机与写法参考。

    node：节点；period：档期如「2027-03」；platform：wechat/xhs；count：1–12；focus：侧重方向。
    """
    try:
        res = await skills.plan_content(
            node, period=period, platform=platform, count=count, focus=focus,
            rules=_rules(), settings=_settings(),
        )
    except (deepseek.DeepSeekNotConfigured, deepseek.DeepSeekUnavailable, ValueError) as exc:
        return _error_text(exc)
    return f"草稿文件：{res['draftPath']}\n\n---\n\n{res['markdown']}"


@mcp.tool()
async def news_release(
    who: str,
    what: str,
    when: str = "",
    where: str = "",
    result: str = "",
    background: str = "",
    requirements: str = "",
) -> str:
    """新闻稿：把「谁、何时、何地、做了什么、成果」等要素写成可发布新闻稿（含引用与发前检查）。

    who：人物/主体；what：做了什么；其余要素、成果、背景、额外要求按需填写。
    """
    try:
        res = await skills.write_news(
            who, what, when=when, where=where, result=result,
            background=background, requirements=requirements,
            rules=_rules(), settings=_settings(),
        )
    except (deepseek.DeepSeekNotConfigured, deepseek.DeepSeekUnavailable, ValueError) as exc:
        return _error_text(exc)
    structured = {
        "title": res.get("title", ""),
        "platform": res.get("platform"),
        "style": res.get("style"),
        "mode": (res.get("citations") or {}).get("mode", ""),
        "review": (res.get("review") or {}).get("counts", {}),
    }
    return _format_draft(structured, str(res.get("markdown") or ""), str(res.get("draftPath") or ""))


@mcp.tool()
async def principal_speech(
    occasion: str,
    event: str = "",
    speaker: str = "校长",
    speaker_name: str = "",
    date: str = "",
    place: str = "",
    audience: str = "",
    highlights: str = "",
    length: str = "",
    requirements: str = "",
) -> str:
    """校长致辞：围绕具体活动（开学典礼/毕业典礼/签约/揭牌/论坛/校庆等）生成致辞稿。

    occasion：场合；event：活动名称；speaker：讲话人职务；speaker_name 留空时不会编造姓名；
    highlights：要提到的活动亮点；length：篇幅要求（默认 1000 字左右）。
    """
    try:
        res = await skills.write_speech(
            occasion, event=event, speaker=speaker, speaker_name=speaker_name,
            date=date, place=place, audience=audience, highlights=highlights,
            length=length, requirements=requirements,
            rules=_rules(), settings=_settings(),
        )
    except (deepseek.DeepSeekNotConfigured, deepseek.DeepSeekUnavailable, ValueError) as exc:
        return _error_text(exc)
    return f"草稿文件：{res['draftPath']}\n\n---\n\n{res['markdown']}"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="campus-kb MCP 工具服务（stdio / streamable-http）")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="streamable-http 监听地址")
    parser.add_argument("--port", type=int, default=8010, help="streamable-http 监听端口")
    args = parser.parse_args(argv)
    if args.transport == "stdio":
        mcp.run()
    else:
        mcp.run(transport="streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
