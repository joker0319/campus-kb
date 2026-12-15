"""Agent 助手：DeepSeek Function Calling + 本地确定性工具。

与 deepseek.py（单轮 RAG 问答）的区别：
  这里模型自己决定调用哪个工具、传什么参数；工具在本机执行（规则/档案/校验），
  结果作为 tool 消息回灌，模型基于真实结果组织回答。模型不产出校验结论。

工具分两类：
  只读查询：
  - search_rules            规则库关键词检索
  - search_archive          档案库全文检索
  - compare_rule_versions   规范版本对比（现行口径 vs 已废止旧版）
  - archive_timeline        跨档案时间线（按文件名日期排序）
  - review_draft            调用 checker.py 规则引擎校验（生成后的质量关卡，结论以此为准）
  成稿动作（复用 compose/figures/export_html，在一个 Agent 会话内共享最新草稿）：
  - draft_article           检索素材 → 生成完整公众号草稿
  - revise_draft            在最新草稿上按指令改稿
  - recommend_figures       为最新草稿匹配往期推文配图占位
  - export_article          导出可复制 Markdown / 公众号 HTML

成稿类工具是异步的，因此工具分发走 async；草稿状态只在本次 executor 生命周期内有效。
循环上限 MAX_STEPS，防止模型反复调用不收敛。
配置与密钥复用 deepseek.Settings（DEEPSEEK_API_KEY）。
"""

from __future__ import annotations

import json
import re
from typing import Any, AsyncIterator, Awaitable, Callable

import httpx

import checker

from . import compose, deepseek, export_html, memory, styles, search as corpus_search

# 成稿链路比纯查询长：写稿 → 改稿 → 配图 → 导出 → 最终回答，留出足够轮数
MAX_STEPS = 6  # 工具调用轮数上限（每轮 = 一次模型请求）

SYSTEM_PROMPT = """你是香港城市大学（东莞）媒体传讯处的内容助手，服务于「RAG 知识库 + Agent → 生成可用微信公众号文章」这一主线。
你的目标是帮用户基于知识库（规范、档案、往期推文）写出能直接使用的公众号文章内容；当前通过调用工具检索有出处的素材与规范来支撑写作与问答。
你可以调用工具查询知识库，再基于工具返回的真实结果回答用户。

铁律：
- 涉及「某条规范/标点/校名/写法是否正确」→ 必须调用 search_rules，不要凭记忆回答。
- 涉及「档案里记载了什么/某活动或人物的历史资料」→ 必须调用 search_archive。
- 涉及「帮我检查这段稿件/这段正文有没有问题」→ 必须调用 review_draft；校验结论只能复述工具返回的命中，不得自行增减或改写严重程度。
- 涉及「规范是哪个版本/旧版和现在有什么区别/某口径是否变了」→ 必须调用 compare_rule_versions，以权威口径文件中的现行版本与废止值为准。
- 涉及「某件事的时间线/历年变化/按时间排列相关档案」→ 必须调用 archive_timeline，用工具给出的文件日期排序，不要自行推测年份。
- 涉及「帮我写一篇/生成公众号文章/起草推文/成稿」→ 必须调用 draft_article。工具会完成检索、成稿、引用核对、规范检查与配图，返回可发布草稿。
- 涉及「改一下/换标题/调整语气/再写一段」（承接草稿，含会话上一轮的草稿）→ 调用 revise_draft；若还没有草稿，先调用 draft_article。
- 涉及「往年这个月发过什么/今年能写什么角度/有什么选题可写」→ 调用 topic_ideas，按它给出的往期推文清单给选题建议，不要凭空编。
- 涉及「配图/插图建议/找张图」→ 调用 recommend_figures；没有草稿时先成稿。
- 涉及「导出/给我可复制的稿子/要 HTML」→ 调用 export_article；没有草稿时先成稿。
- 跨轮续稿：本会话上一轮生成过的草稿会被保留，可以直接对上一轮的草稿改稿/配图/导出，不必重新成稿。
- 成稿类工具的结果里含完整文章，前端会展示成稿卡片。回答时只做简短说明（标题、模式、注意事项），**不要复述全文**，也不要凭记忆改写工具给出的统计数字。
- 只有工具结果里有的事实才能说；工具没查到就明确说知识库中没有依据，不要编造。
- 需要调用工具时，先调用工具，收到结果后再统一用中文回答；决策轮不要先输出正文，避免用户看到两段回答。
- 一次可以调用多个工具；信息足够后直接用中文回答，不要重复调用。
- 回答简洁，引用档案时带上工具结果里的文件名与行号。
"""

# 权威口径取自单一事实源 authority.json，避免在多处硬编码后再次漂移
_AUTHORITY = checker.authority_brief()
if _AUTHORITY:
    SYSTEM_PROMPT += (
        "\n【权威口径】" + _AUTHORITY
        + "\n涉及上述口径时一律按权威值作答，不得引用被忽略的旧版或副本数值。"
    )

# 工具定义（OpenAI / DeepSeek function calling 格式）
TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_rules",
            "description": "查询写作规范与规则。当用户问某条规范怎么写、标点/校名/序数/标题是否正确、有哪些规则时调用。参数 keyword 为检索关键词或短语。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "检索关键词，如「标点」「校名」「序数」"},
                },
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_archive",
            "description": (
                "在入库的历史档案与往期推文中混合检索（词面 BM25 + 本地语义向量）。"
                "支持直接用自然语言提问，换一种说法也能找到语义相关的段落；"
                "不必刻意拆解或堆砌关键词。结果带文件名、行号与摘录，引用时请带上出处。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索词或自然语言提问，如「奠基」「学生心理咨询在哪里预约」"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compare_rule_versions",
            "description": (
                "对比写作规范的现行版本与旧版/废止口径。当用户问「规范哪个版本有效」"
                "「旧版和现在有什么区别」「某排名/数值/写法以前是不是不一样」时调用。"
                "topic 可留空表示全部口径；结论以权威口径文件为准，不要用记忆里的旧值。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "对比主题，如「排名」「QS」「标点」；留空返回全部"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "archive_timeline",
            "description": (
                "按主题检索档案，把命中的记录按文件名日期排成时间线。"
                "当用户问「这件事的发展过程」「某活动历年的记录」「按时间列出相关档案」时调用。"
                "结果带日期、文件名与摘录，引用时请带上出处。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "检索主题，如「开学典礼」「科研合作」"},
                },
                "required": ["topic"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "topic_ideas",
            "description": (
                "选题参谋：按月份或主题列出往期推文，给出可续写的选题清单（每条带出处）。"
                "当用户问「往年这个月发了什么」「今年还能写什么角度」「有什么选题可写」时调用。"
                "month 支持「9月」「2026-09」；topic 为主题关键词。两者至少给一个。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "month": {"type": "string", "description": "月份，如「9月」「2026-09」；可留空"},
                    "topic": {"type": "string", "description": "主题关键词，如「招生」「科研」；可留空"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "review_draft",
            "description": "校验一段稿件正文是否符合写作规范。当用户粘贴文本要求检查、校对、指出问题时调用。返回确定性规则引擎的命中结果与改法。",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "待校验的稿件正文"},
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "draft_article",
            "description": (
                "围绕选题生成一篇完整草稿：自动检索公开语料、按文体成稿、核对引用出处、"
                "跑规范检查并匹配配图。当用户要求写文章、起草推文、出稿或生成文章时调用。"
                "「写」类请求不要只检索后自己写，必须调用本工具。"
                "用户提到小红书、笔记、发小红书时把 platform 设为 xhs；没说就默认公众号。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "文章选题或写作要求，如「写一篇介绍最新科研进展的推文」"},
                    "platform": {
                        "type": "string", "enum": ["wechat", "xhs"],
                        "description": (
                            "发布平台，默认 wechat。wechat=微信公众号（长文分节）；"
                            "xhs=小红书（短段笔记、emoji、话题标签）"
                        ),
                    },
                    "style": {
                        "type": "string", "enum": ["auto", "news", "celebration", "speech", "note", "flash"],
                        "description": (
                            "文体，默认 auto 自动判定。公众号：news 新闻动态、celebration 喜讯捷报、speech 致辞讲稿；"
                            "小红书：note 校园笔记、flash 成果速报。与 platform 不匹配的文体按 auto 重判"
                        ),
                    },
                },
                "required": ["topic"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "revise_draft",
            "description": (
                "在当前草稿上按指令改稿，沿用原有素材编号与出处。"
                "用户说「改一下第二段」「换个标题」「语气正式一点」时调用；"
                "草稿可以是本会话上一轮生成的（跨轮续稿），也可以是同一次任务里刚 draft_article 出来的。"
                "若会话里还没有草稿，先调用 draft_article。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "instruction": {"type": "string", "description": "具体修改要求，如「把第二段改得更正式，标题突出合作成果」"},
                },
                "required": ["instruction"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recommend_figures",
            "description": (
                "为当前草稿的各节匹配往期推文里的配图占位与图注（只给占位与来源，不嵌图片链接）。"
                "当用户要求配图、插图建议、找张合适的图时调用。"
            ),
            "parameters": {"type": "object", "properties": {}},
            "required": [],
        },
    },
    {
        "type": "function",
        "function": {
            "name": "export_article",
            "description": (
                "把当前草稿导出为可直接复制的格式。公众号：format=markdown（后台用）或 html（内联样式片段）；"
                "小红书：format=plain（标题 + 正文 + 话题标签，可直接粘贴发布）。"
                "不传 format 时按草稿平台自动选默认格式。当用户要求导出、给全文、复制版本时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "format": {
                        "type": "string", "enum": ["markdown", "html", "plain"],
                        "description": "导出格式，默认按平台（公众号 markdown / 小红书 plain）",
                    },
                },
                "required": [],
            },
        },
    },
]

# 工具执行结果的结构：给模型看的是 text，给前端看的是 structured
ToolResult = dict[str, Any]


def _exec_search_rules(args: dict[str, Any], rules: list[dict]) -> ToolResult:
    keyword = str(args.get("keyword", "")).strip()
    if not keyword:
        return {"text": "关键词为空，未查询到规则。", "structured": {"kind": "rules", "items": [], "keyword": keyword}}

    terms = deepseek._terms(keyword)
    scored = []
    for rule in rules:
        hay = " ".join(str(rule.get(k, "")) for k in ("id", "category", "desc", "suggestion", "type"))
        hit = deepseek._score(hay, terms)
        if hit:
            scored.append((hit, rule))
    scored.sort(key=lambda x: -x[0])

    items = []
    lines = []
    for hit, rule in scored[:8]:
        detail = f"[{rule['id']}] {rule['desc']}"
        if rule.get("suggestion"):
            detail += f"；建议：{rule['suggestion']}"
        source = rule.get("source", "")
        items.append({
            "id": rule["id"], "title": rule["id"],
            "desc": rule["desc"], "suggestion": rule.get("suggestion", ""),
            "source": source, "category": rule.get("category", ""),
        })
        lines.append(f"- {detail}" + (f"（出处：{source}）" if source else ""))

    if not lines:
        return {
            "text": f"规则库中未找到与「{keyword}」相关的规则。",
            "structured": {"kind": "rules", "items": [], "keyword": keyword},
        }
    return {
        "text": f"规则库命中 {len(scored)} 条，列出前 {len(lines)} 条：\n" + "\n".join(lines),
        "structured": {"kind": "rules", "items": items, "keyword": keyword, "total": len(scored)},
    }


CONTEXT_SPAN = 2      # 命中行前后各带几行原文
CONTEXT_MAX_ROWS = 5  # 只给前几条加上下文，控制 token


def _context_for(name: str, line_no: int) -> str:
    """取命中行附近的原始段落。

    关键词检索只命中含检索词的行，但关键信息往往分散在相邻行：问「在哪预约」，
    命中「预约方式」那行，地点和时间却写在隔壁。只把单行交给模型，它会回答
    「档案中没有记载」——不是没记载，是没给它看。
    """
    try:
        docs = corpus_search.load_corpus(str(corpus_search.corpus_dir()))
    except OSError:
        return ""
    doc = next((d for d in docs if d.name == name), None)
    if doc is None:
        return ""
    lines = doc.text.split("\n")
    lo = max(0, line_no - 1 - CONTEXT_SPAN)
    hi = min(len(lines), line_no + CONTEXT_SPAN)
    parts = [line.strip() for line in lines[lo:hi] if line.strip()]
    return " / ".join(parts)


def _exec_search_archive(args: dict[str, Any]) -> ToolResult:
    query = str(args.get("query", "")).strip()
    if not query:
        return {"text": "检索词为空，未查询到档案。", "structured": {"kind": "archive", "items": [], "query": query}}

    try:
        result = corpus_search.search(query, limit=8)
    except OSError:
        result = {"total": 0, "scanned": 0, "results": []}

    # 多词 AND 极容易空手而归：模型习惯把「情绪 求助 心理」一起塞进来，
    # 而三个词几乎不会同时出现在同一行。空结果时退化成单关键词重试，
    # 否则模型会误判「档案里没记载」——其实只是查法太严。
    retried_with = ""
    if not result.get("results"):
        terms = sorted({t for t in query.split() if len(t) >= 2}, key=len, reverse=True)
        for term in terms[:3]:
            alt = corpus_search.search(term, limit=8)
            if alt.get("results"):
                result = alt
                retried_with = term
                break

    rows = result.get("results", [])
    items = [
        {"file": r["file"], "line": r["line"], "excerpt": r["excerpt"], "hits": r["hits"]}
        for r in rows
    ]
    if not rows:
        return {
            "text": f"档案库中未检索到与「{query}」相关的记录（扫描 {result.get('scanned', 0)} 份档案）。",
            "structured": {"kind": "archive", "items": [], "query": query, "scanned": result.get("scanned", 0)},
        }

    lines: list[str] = []
    for idx, r in enumerate(rows):
        entry = f"- {r['file']} 第 {r['line']} 行：{r['excerpt']}"
        if idx < CONTEXT_MAX_ROWS:
            context = _context_for(r["file"], r["line"])
            if context:
                entry += f"\n  该处上下文：{context}"
        lines.append(entry)

    header = f"档案命中 {result.get('total', 0)} 处（扫描 {result.get('scanned', 0)} 份）"
    if retried_with:
        header = (
            f"「{query}」要求多个词同行，命中太少，已改用「{retried_with}」检索。{header}"
        )

    return {
        "text": header + "：\n" + "\n".join(lines),
        "structured": {
            "kind": "archive", "items": items, "query": query,
            "total": result.get("total", 0), "scanned": result.get("scanned", 0),
            "retriedWith": retried_with,
        },
    }


_VERSION_IN_SOURCE = re.compile(r"(?<!\d)(20\d{6}|\d{6})(?!\d)")
# 语料文件名里的两种日期：_20261104_WX / _130421_DOCUMENT（后一种按 DDMMYY）
_DATE8 = re.compile(r"_(\d{4})(\d{2})(\d{2})_[A-Z]+(?:\.txt)?$")
_DATE6 = re.compile(r"_(\d{2})(\d{2})(\d{2})_[A-Z]+(?:\.txt)?$")


def _file_date(name: str) -> str:
    """从语料文件名解析 ISO 日期；识别不了返回空串，交给调用方单列。"""
    m = _DATE8.search(name)
    if m:
        year, month, day = m.groups()
        return f"{year}-{month}-{day}" if 1 <= int(month) <= 12 and 1 <= int(day) <= 31 else ""
    m = _DATE6.search(name)
    if m:
        day, month, year = m.groups()
        return f"20{year}-{month}-{day}" if 1 <= int(month) <= 12 and 1 <= int(day) <= 31 else ""
    return ""


def _exec_compare_rule_versions(args: dict[str, Any], rules: list[dict]) -> ToolResult:
    """现行规范版本 + 权威口径 vs 已废止旧版；只读，结论来自 authority.json。"""
    topic = str(args.get("topic", "")).strip()
    authority = checker.load_authority() or {}
    manual = authority.get("manual", {})
    canonical = str(manual.get("canonical_version", ""))
    superseded = [str(x) for x in manual.get("superseded", [])]
    ignored = [str(x) for x in manual.get("ignored_copies", [])]
    version_rule = str(manual.get("rule", ""))

    # 规则文件来源版本分布：让模型能回答「现行规则来自哪一版手册」
    by_version: dict[str, list[str]] = {}
    for rule in rules:
        match = _VERSION_IN_SOURCE.search(str(rule.get("source", "")))
        if match:
            by_version.setdefault(match.group(1), []).append(str(rule.get("id", "")))

    changes: list[dict[str, Any]] = []
    for key, fact in (authority.get("facts") or {}).items():
        hay = " ".join(
            str(x) for x in (
                key, fact.get("label", ""), fact.get("note", ""),
                fact.get("canonical_text", ""), fact.get("value", ""),
                " ".join(str(v) for v in fact.get("rejected_values", [])),
            )
        )
        if topic:
            terms = deepseek._terms(topic)
            if topic not in hay and not (terms and deepseek._score(hay, terms) > 0):
                continue
        changes.append({
            "topic": fact.get("label", key),
            "current": fact.get("canonical_text", fact.get("value", "")),
            "old": list(fact.get("rejected_values", [])),
            "note": str(fact.get("note", "")),
            "evidence": [str(x) for x in fact.get("evidence", [])],
        })

    lines: list[str] = []
    if canonical:
        lines.append(f"现行规范版本：{canonical}")
    if superseded:
        lines.append(f"已废止版本：{'、'.join(superseded)}")
    if ignored:
        lines.append(f"不作为依据的副本：{'、'.join(ignored)}")
    if version_rule:
        lines.append(f"裁决规则：{version_rule}")
    if by_version:
        dist = "；".join(
            f"{v}（{len(ids)} 条规则）"
            for v, ids in sorted(by_version.items(), key=lambda kv: kv[0], reverse=True)
        )
        lines.append(f"规则文件来源版本：{dist}")
    if changes:
        lines.append("口径对比：")
        for change in changes:
            old = "、".join(str(v) for v in change["old"]) if change["old"] else "无记录"
            row = f"- {change['topic']}：现行「{change['current']}」，旧版「{old}」已废止。"
            if change["note"]:
                row += f" 说明：{change['note']}"
            lines.append(row)
    elif topic:
        lines.append(f"权威口径文件中未记录与「{topic}」相关的版本变更。")

    header = f"规范版本对比（主题：{topic}）" if topic else "规范版本对比（全部）"
    return {
        "text": header + "：\n" + "\n".join(lines),
        "structured": {
            "kind": "versionDiff", "topic": topic, "canonical": canonical,
            "superseded": superseded, "ignoredCopies": ignored, "rule": version_rule,
            "ruleVersions": by_version, "changes": changes,
        },
    }


def _month_from_text(text: str) -> str:
    """从「9月」「2026-09」「2026年9月」里解析出 YYYY-MM；解析不出返回空串。"""
    s = (text or "").strip()
    m = re.search(r"(20\d{2})[-/年](\d{1,2})", s)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            return f"{year}-{month:02d}"
    m = re.search(r"(\d{1,2})\s*月", s)
    if m:
        month = int(m.group(1))
        if 1 <= month <= 12:
            return f"*-{month:02d}"
    return ""


def _exec_topic_ideas(args: dict[str, Any]) -> ToolResult:
    """选题参谋：按月份/主题列出往期推文，给出可续写的选题方向。

    数据全部来自语料元数据（corpus/wechat-sources.json）+ 档案检索，
    每个选题都带出处文件，不凭空编「往年写过什么」。
    """
    from . import archive as archive_mod

    month_raw = str(args.get("month", "")).strip()
    topic = str(args.get("topic", "")).strip()
    month = _month_from_text(month_raw) if month_raw else ""

    if not month_raw and not topic:
        return {
            "text": "请提供月份（如「9月」或「2026-09」）或主题关键词，才能给出选题建议。",
            "structured": {"kind": "ideas", "items": [], "error": "empty_query"},
        }

    # 按月筛选：month 形如 2026-09（精确）或 *-09（任意年份的 9 月）
    rows: list[dict[str, Any]] = []
    try:
        listed = archive_mod.list_articles()
    except OSError:
        listed = {"articles": []}
    for row in listed.get("articles", []):
        published = str(row.get("published", ""))
        if month:
            if month.startswith("*"):
                if published[5:7] != month[-2:]:
                    continue
            elif not published.startswith(month):
                continue
        if topic and topic.lower() not in (str(row.get("title", "")) + str(row.get("excerpt", ""))).lower():
            continue
        rows.append(row)

    # 没按 month 筛到时，用主题检索兜底（避免用户只给主题时一片空白）
    retried_with = ""
    if not rows and topic:
        try:
            res = corpus_search.search(topic, limit=12)
        except OSError:
            res = {"results": []}
        rows = [
            {
                "title": str(r["file"]),
                "published": "",
                "file": r["file"] + ".txt",
                "excerpt": r["excerpt"],
            }
            for r in res.get("results", [])
        ]
        retried_with = "检索"

    if not rows:
        scope = month or topic
        return {
            "text": f"没有找到与「{scope}」相关的往期推文，暂时给不出选题建议。",
            "structured": {"kind": "ideas", "items": [], "scope": scope},
        }

    rows.sort(key=lambda r: str(r.get("published", "")), reverse=True)
    # 每篇取一个角度提示：从标题/摘要里提炼不出就留空，不硬编
    items: list[dict[str, Any]] = []
    for row in rows[:10]:
        title = str(row.get("title", ""))
        items.append({
            "title": title,
            "published": str(row.get("published", "")),
            "file": str(row.get("file", "")),
            "url": str(row.get("url", "")),
            "excerpt": str(row.get("excerpt", ""))[:100],
            "angle": f"沿用「{title}」的选题角度，结合今年新进展更新数据后重写",
        })

    lines = [f"「{month or topic}」相关往期推文 {len(rows)} 篇，可作为续写选题参考："]
    for i, item in enumerate(items, 1):
        date = item["published"] or "无日期"
        lines.append(f"- {i}. {item['title']}（{date} · {item['file'] or '未入库'}）")
        if item["excerpt"]:
            lines.append(f"   摘要：{item['excerpt']}")
    if retried_with:
        lines.append("（按月份未命中，已改用主题检索。）")
    lines.append("以上为往期选题，可直接基于它们写今年的新稿；引用时带上文件名。")

    return {
        "text": "\n".join(lines),
        "structured": {
            "kind": "ideas",
            "scope": month or topic,
            "items": items,
            "total": len(rows),
        },
    }


def _exec_archive_timeline(args: dict[str, Any]) -> ToolResult:
    """跨档案时间线：命中记录按文件名日期升序，无日期单列，不编造年份。"""
    topic = str(args.get("topic", "")).strip()
    if not topic:
        return {
            "text": "主题为空，无法生成时间线。",
            "structured": {"kind": "timeline", "items": [], "undated": [], "topic": topic},
        }

    try:
        result = corpus_search.search(topic, limit=24)
    except OSError:
        result = {"total": 0, "scanned": 0, "results": []}
    rows = result.get("results", [])
    # 与 search_archive 一致：多词 AND 空手时退化成单关键词，避免误判「没有记载」
    retried_with = ""
    if not rows:
        for term in sorted({t for t in topic.split() if len(t) >= 2}, key=len, reverse=True)[:3]:
            alt = corpus_search.search(term, limit=24)
            if alt.get("results"):
                result, rows, retried_with = alt, alt.get("results", []), term
                break

    if not rows:
        return {
            "text": f"档案库中未检索到与「{topic}」相关的记录（扫描 {result.get('scanned', 0)} 份）。",
            "structured": {
                "kind": "timeline", "items": [], "undated": [], "topic": topic,
                "scanned": result.get("scanned", 0),
            },
        }

    # 每份档案只取最早命中的一行：同一篇推文占满时间线会掩盖跨档案的演变
    dated: list[dict[str, Any]] = []
    undated: list[dict[str, Any]] = []
    seen_files: set[str] = set()
    for row in sorted(rows, key=lambda r: (str(r["file"]), int(r["line"]))):
        if row["file"] in seen_files:
            continue
        seen_files.add(row["file"])
        item = {
            "date": _file_date(str(row["file"])),
            "file": row["file"], "line": row["line"], "excerpt": row["excerpt"],
        }
        (dated if item["date"] else undated).append(item)
    dated.sort(key=lambda item: item["date"])

    lines = [f"「{topic}」相关档案时间线（命中 {len(rows)} 处，扫描 {result.get('scanned', 0)} 份）："]
    for item in dated:
        lines.append(f"- {item['date']} · {item['file']} 第 {item['line']} 行：{item['excerpt']}")
    if undated:
        lines.append("- 以下档案文件名无日期，无法排序：")
        for item in undated[:6]:
            lines.append(f"  · {item['file']} 第 {item['line']} 行：{item['excerpt']}")
    header = ""
    if retried_with:
        header = f"「{topic}」要求多个词同行，命中太少，已改用「{retried_with}」检索。"

    return {
        "text": header + "\n".join(lines),
        "structured": {
            "kind": "timeline", "topic": topic, "items": dated,
            "undated": undated, "total": len(rows),
            "scanned": result.get("scanned", 0), "retriedWith": retried_with,
        },
    }


def _exec_review_draft(args: dict[str, Any], rules: list[dict]) -> ToolResult:
    content = str(args.get("content", "")).strip()
    if not content:
        return {
            "text": "正文为空，无法校验。",
            "structured": {"kind": "review", "items": [], "counts": {"total": 0, "error": 0, "warn": 0, "info": 0}},
        }

    findings = checker.run(content, rules, mode="submission")
    sev = {"error": 0, "warn": 0, "info": 0}
    for f in findings:
        sev[f["severity"]] = sev.get(f["severity"], 0) + 1

    items = [
        {
            "ruleId": f["rule_id"], "line": f["line"], "severity": f["severity"],
            "message": f["message"], "suggestion": f.get("suggestion", ""),
            "hit": f.get("hit", ""), "excerpt": f.get("excerpt", ""),
        }
        for f in findings
    ]
    if not findings:
        return {
            "text": f"规则引擎校验完成：全文 {len(content)} 字，19 条规则全部通过，未发现问题。",
            "structured": {"kind": "review", "items": [], "counts": {"total": 0, **sev}},
        }

    lines = []
    for f in findings[:20]:
        lines.append(
            f"- [{f['rule_id']}] 第 {f['line']} 行 · {f['severity']}：{f['message']}"
            + (f" → 建议：{f['suggestion']}" if f.get("suggestion") else "")
        )
    more = f"\n（另有 {len(findings) - 20} 条未列出）" if len(findings) > 20 else ""
    return {
        "text": (
            f"规则引擎校验完成：发现 {len(findings)} 个问题"
            f"（错误 {sev['error']} / 警告 {sev['warn']} / 提示 {sev['info']}）。\n"
            + "\n".join(lines) + more
        ),
        "structured": {"kind": "review", "items": items, "counts": {"total": len(findings), **sev}},
    }


_AUTHORING_DEFAULT_PLATFORM = "wechat"


def _normalize_platform(value: Any) -> str:
    """未知平台落公众号；模型偶尔会自作主张填别的值，不因此拒绝成稿。"""
    return styles.resolve_platform(str(value or _AUTHORING_DEFAULT_PLATFORM))["id"]


def _normalize_style(platform: str, value: Any) -> str:
    """只接受该平台支持的文体；跨平台文体（如小红书给 speech）按 auto 重判。"""
    style = str(value or "auto").strip().lower()
    allowed = set(styles.style_ids(platform)) | {"auto"}
    return style if style in allowed else "auto"


def _article_outline(article: dict) -> str:
    """给模型看的正文纲要：知道写了什么即可，完整文章走 structured 给前端。"""
    lines: list[str] = []
    for section in (article.get("sections") or [])[:6]:
        heading = str(section.get("heading") or "").strip()
        first = ""
        for para in section.get("paragraphs") or []:
            text = str(para.get("text") or "").strip()
            if text:
                first = text[:60]
                break
        lines.append(f"- {heading}：{first}")
    return "\n".join(lines)


def _authoring_result(
    result: dict, *, kind: str, instruction: str = ""
) -> ToolResult:
    """成稿工具统一回传：text 是给模型的短摘要，structured 是给前端的完整草稿。"""
    article = result.get("article") or {}
    cites = result.get("citations") or {}
    review = result.get("review") or {}
    style_meta = result.get("style") or {}
    if not isinstance(style_meta, dict):
        style_meta = {"id": str(style_meta)}
    platform = result.get("platform") or {"id": style_meta.get("platform", "wechat")}
    tags = article.get("tags") or []
    # 小红书给可直接发布的纯文本；公众号给带引用编号的 Markdown
    plain = result.get("plain") or (compose.article_to_plain(article) if platform.get("id") == "xhs" else "")
    structured = {
        "kind": kind,
        "title": article.get("title", ""),
        "lead": article.get("lead", ""),
        "platform": platform,
        "style": style_meta,
        "tags": tags,
        "mode": cites.get("mode", ""),
        "paragraphCount": cites.get("paragraphCount", 0),
        "generalParagraphs": cites.get("generalParagraphs", 0),
        "sourceCount": len(result.get("sources") or []),
        "review": review.get("counts", {}),
        "article": article,
        "markdown": result.get("markdown", ""),
        "plain": plain,
        "instruction": instruction,
    }
    mode = cites.get("mode", "")
    mode_note = "逐段有据" if mode == "grounded" else "含通识段落（前端会标出待核实处）"
    platform_name = platform.get("name") or "微信公众号"
    text = (
        f"草稿已生成：《{article.get('title', '')}》"
        f"（{platform_name} · 文体 {style_meta.get('label') or style_meta.get('id') or 'auto'} / {mode_note}）。"
        f"共 {cites.get('paragraphCount', 0)} 段，引用 {structured['sourceCount']} 条素材，"
        f"发前规范命中 {review.get('counts', {}).get('total', 0)} 项。\n"
        f"正文纲要：\n{_article_outline(article)}\n"
        "完整文章已附在工具结果里，前端会展示成稿卡片；回答时只做简短说明，不要复述全文。"
    )
    if instruction:
        text = f"已按指令「{instruction}」修订。\n" + text
    return {"text": text, "structured": structured}


def _no_draft(kind: str) -> ToolResult:
    return {
        "text": "当前会话还没有草稿，请先调用 draft_article 生成文章，再执行本操作。",
        "structured": {"kind": kind, "items": [], "error": "no_draft"},
    }


async def _exec_draft_article(
    args: dict[str, Any], rules: list[dict], state: dict[str, Any],
    settings: deepseek.Settings | None,
) -> ToolResult:
    topic = str(args.get("topic", "")).strip()
    if not topic:
        return {
            "text": "选题为空，无法成稿。请说明要写什么。",
            "structured": {"kind": "draft", "items": [], "error": "empty_topic"},
        }
    platform = _normalize_platform(args.get("platform"))
    style = _normalize_style(platform, args.get("style"))
    result = await compose.compose_article(
        topic, rules, settings=settings, style=style, platform=platform
    )
    state["topic"] = topic
    state["style"] = style
    state["platform"] = platform
    state["result"] = result
    return _authoring_result(result, kind="draft")


async def _exec_revise_draft(
    args: dict[str, Any], rules: list[dict], state: dict[str, Any],
    settings: deepseek.Settings | None,
) -> ToolResult:
    instruction = str(args.get("instruction", "")).strip()
    if not instruction:
        return {
            "text": "修改指令为空，请说明要改什么。",
            "structured": {"kind": "revised", "items": [], "error": "empty_instruction"},
        }
    previous = state.get("result")
    if not previous:
        return _no_draft("revised")
    result = await compose.revise_article(
        str(state.get("topic") or previous.get("topic") or ""),
        previous["article"],
        instruction,
        previous["sources"],
        previous["rules"],
        rules,
        settings=settings,
        style=str(state.get("style") or "auto"),
        platform=str(state.get("platform") or _AUTHORING_DEFAULT_PLATFORM),
    )
    state["result"] = result
    return _authoring_result(result, kind="revised", instruction=instruction)


async def _exec_recommend_figures(
    state: dict[str, Any],
) -> ToolResult:
    previous = state.get("result")
    if not previous:
        return _no_draft("figures")
    figs = compose.attach_figures(previous["article"])
    lines = [
        f"- 第{f['sectionIndex'] + 1}节「{f['sectionHeading']}」：{f['caption']}"
        + ("（关联度一般，需人工确认）" if f.get("weak") else "")
        for f in figs
    ]
    structured = {"kind": "figures", "items": figs, "total": len(figs)}
    return {
        "text": (
            f"已为草稿匹配 {len(figs)} 处配图占位（仅图注与来源，发布前请换成实拍图）。\n"
            + ("\n".join(lines) if lines else "未找到关联度足够的往期配图，建议自行配图。")
        ),
        "structured": structured,
    }


async def _exec_export_article(
    args: dict[str, Any], state: dict[str, Any],
) -> ToolResult:
    previous = state.get("result")
    if not previous:
        return _no_draft("export")
    is_xhs = (previous.get("platform") or {}).get("id") == "xhs"
    default_fmt = "plain" if is_xhs else "markdown"
    fmt = str(args.get("format") or default_fmt).strip().lower()
    if fmt not in {"markdown", "html", "plain"}:
        fmt = default_fmt
    article = previous["article"]
    if fmt == "plain":
        content = previous.get("plain") or compose.article_to_plain(article)
    elif fmt == "html":
        # 小红书没有公众号版式，退回纯文本而不是给一段空 HTML
        content = (
            previous.get("plain")
            or compose.article_to_plain(article)
            if is_xhs
            else export_html.article_to_html(article, previous.get("figures") or [])
        )
        if is_xhs:
            fmt = "plain"
    else:
        content = previous.get("markdown") or compose.article_to_markdown(article)
    return {
        "text": (
            f"已导出 {fmt} 版本（{len(content)} 字符）。全文已附在工具结果里，"
            "前端提供复制按钮；回答时不要复述全文。"
        ),
        "structured": {
            "kind": "export", "format": fmt, "content": content,
            "title": article.get("title", ""), "length": len(content),
            "platform": previous.get("platform") or {"id": "wechat", "name": "微信公众号"},
        },
    }


def make_executor(
    rules: list[dict],
    settings: deepseek.Settings | None = None,
    session_id: str | None = None,
) -> Callable[[str, dict[str, Any]], Awaitable[ToolResult]]:
    """返回一个 async 工具分发器；成稿类工具共享同一份会话内草稿状态。

    跨轮续稿：带 session_id 时，本轮草稿状态从磁盘上上一轮的草稿恢复；
    每次成稿/改稿后写回磁盘。没有 session_id（或无草稿）时保持原行为——
    只在本次执行内共享。
    """

    state: dict[str, Any] = {}

    def _restore() -> None:
        """本轮第一次需要草稿时，从会话磁盘草稿恢复。"""
        if state.get("result") or not session_id:
            return
        saved = memory.load_draft(session_id)
        if saved:
            state.update({
                "topic": saved["topic"], "style": saved["style"],
                "platform": saved["platform"], "result": saved["result"],
            })

    def _persist() -> None:
        if session_id and state.get("result"):
            memory.save_draft(
                session_id,
                str(state.get("topic") or ""),
                str(state.get("style") or "auto"),
                str(state.get("platform") or _AUTHORING_DEFAULT_PLATFORM),
                state["result"],
            )

    async def execute(name: str, args: dict[str, Any]) -> ToolResult:
        if name == "search_rules":
            return _exec_search_rules(args, rules)
        if name == "search_archive":
            return _exec_search_archive(args)
        if name == "compare_rule_versions":
            return _exec_compare_rule_versions(args, rules)
        if name == "archive_timeline":
            return _exec_archive_timeline(args)
        if name == "topic_ideas":
            return _exec_topic_ideas(args)
        if name == "review_draft":
            return _exec_review_draft(args, rules)
        if name == "draft_article":
            result = await _exec_draft_article(args, rules, state, settings)
            if state.get("result"):
                _persist()
            return result
        if name == "revise_draft":
            _restore()
            result = await _exec_revise_draft(args, rules, state, settings)
            if state.get("result"):
                _persist()
            return result
        if name == "recommend_figures":
            _restore()
            return await _exec_recommend_figures(state)
        if name == "export_article":
            _restore()
            return await _exec_export_article(args, state)
        return {"text": f"未知工具：{name}", "structured": {"kind": "error", "name": name}}

    return execute


def _parse_args(raw: Any) -> dict[str, Any]:
    """模型可能返回非法 JSON，解析失败时降级为空参数，由工具给出空值提示。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
            return value if isinstance(value, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


def _build_messages(question: str, history: list[dict] | None) -> list[dict[str, Any]]:
    """流式与非流式共用同一段上下文拼装，避免两条路径的对话历史漂移。"""
    messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    for turn in (history or [])[-6:]:
        role = turn.get("role")
        if role in ("user", "assistant") and isinstance(turn.get("content"), str):
            messages.append({"role": role, "content": turn["content"]})
    messages.append({"role": "user", "content": question})
    return messages


async def run_agent(
    question: str,
    rules: list[dict],
    history: list[dict] | None = None,
    settings: deepseek.Settings | None = None,
    client: httpx.AsyncClient | None = None,
    session_id: str | None = None,
) -> dict:
    """执行 Agent 循环：模型选工具 → 本地执行 → 回灌 → 最终回答。

    返回 { answer, steps, model, usedTools }；steps 为工具调用轨迹，供前端展示。
    """
    cfg = settings or deepseek.get_settings()
    if not cfg.configured:
        raise deepseek.DeepSeekNotConfigured("未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")

    execute = make_executor(rules, settings=cfg, session_id=session_id)
    messages = _build_messages(question, history)

    url = f"{cfg.deepseek_base_url.rstrip('/')}/chat/completions"
    steps: list[dict[str, Any]] = []
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=90)

    try:
        for _step in range(MAX_STEPS):
            response = await http.post(
                url,
                headers={
                    "Authorization": f"Bearer {cfg.deepseek_api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": cfg.deepseek_model,
                    "messages": messages,
                    "tools": TOOLS,
                    "tool_choice": "auto",
                    "temperature": 0.1,
                    "stream": False,
                },
            )
            response.raise_for_status()
            data = response.json()
            message = data["choices"][0]["message"]
            tool_calls = message.get("tool_calls") or []

            if not tool_calls:
                answer = (message.get("content") or "").strip()
                return {
                    "answer": answer,
                    "steps": steps,
                    "model": cfg.deepseek_model,
                    "usedTools": [s["tool"] for s in steps],
                }

            # 把 assistant 的 tool_calls 原样加入历史，再逐条回灌 tool 结果
            messages.append({
                "role": "assistant",
                "content": message.get("content") or "",
                "tool_calls": tool_calls,
            })
            for call in tool_calls:
                fn = call.get("function") or {}
                name = fn.get("name", "")
                args = _parse_args(fn.get("arguments"))
                result = await execute(name, args)
                steps.append({
                    "tool": name, "args": args,
                    "result": result["structured"],
                    "callId": call.get("id", ""),
                })
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.get("id", ""),
                    "content": result["text"],
                })

        # 达到步数上限仍未收敛：用最后一次工具结果明确收尾，不假装正常回答
        return {
            "answer": "已查询知识库，但问题较复杂，工具调用达到上限。请缩小问题范围后重试，或直接查看下方工具返回的结果。",
            "steps": steps,
            "model": cfg.deepseek_model,
            "usedTools": [s["tool"] for s in steps],
            "truncated": True,
        }
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise deepseek.DeepSeekUnavailable(f"DeepSeek Agent 调用失败：{exc}") from exc
    finally:
        if owns_client:
            await http.aclose()


def _accumulate_tool_calls(buf: dict[int, dict[str, Any]], parts: list[dict]) -> None:
    """把流式分片合并成完整的 tool_calls。

    OpenAI/DeepSeek 的流式 function calling 里 name 与 arguments 会跨多帧到达，
    用 index 归组后逐段拼接；直接取最后一帧只会拿到残缺的 JSON 参数。
    """
    for part in parts:
        idx = int(part.get("index") or 0)
        cur = buf.setdefault(
            idx,
            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
        )
        if part.get("id"):
            cur["id"] = str(part["id"])
        if part.get("type"):
            cur["type"] = str(part["type"])
        fn = part.get("function") or {}
        if fn.get("name"):
            cur["function"]["name"] += str(fn["name"])
        if fn.get("arguments"):
            cur["function"]["arguments"] += str(fn["arguments"])


async def run_agent_stream(
    question: str,
    rules: list[dict],
    history: list[dict] | None = None,
    settings: deepseek.Settings | None = None,
    client: httpx.AsyncClient | None = None,
    session_id: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Agent 循环的流式版本，产出 SSE 事件字典。

    事件序列：`meta`（模型名）→ 每次工具调用先一条 `toolstart`、完成后一条 `step`
    → 最终回答的若干 `delta` → `done`（完整结果，字段同 AgentResponse）。工具决策轮仍走流式请求，
    但没有 tool_calls 时才会有 content，因此逐段推给前端不会与工具轨迹串台。

    与 run_agent 并存：非流式端点保持原行为，避免改动既有调用方与测试。
    """
    cfg = settings or deepseek.get_settings()
    if not cfg.configured:
        raise deepseek.DeepSeekNotConfigured("未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")

    execute = make_executor(rules, settings=cfg, session_id=session_id)
    messages = _build_messages(question, history)
    url = f"{cfg.deepseek_base_url.rstrip('/')}/chat/completions"
    steps: list[dict[str, Any]] = []
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=90)

    try:
        yield {"type": "meta", "model": cfg.deepseek_model}
        for _step in range(MAX_STEPS):
            answer_parts: list[str] = []
            calls: dict[int, dict[str, Any]] = {}
            try:
                async with http.stream(
                    "POST",
                    url,
                    headers={
                        "Authorization": f"Bearer {cfg.deepseek_api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": cfg.deepseek_model,
                        "messages": messages,
                        "tools": TOOLS,
                        "tool_choice": "auto",
                        "temperature": 0.1,
                        "stream": True,
                    },
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if not payload or payload == "[DONE]":
                            continue
                        try:
                            chunk = json.loads(payload)
                        except ValueError:
                            continue  # 心跳/注释行
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        text = delta.get("content")
                        if text:
                            answer_parts.append(text)
                            yield {"type": "delta", "text": text}
                        _accumulate_tool_calls(calls, delta.get("tool_calls") or [])
            except httpx.HTTPError as exc:
                raise deepseek.DeepSeekUnavailable(f"DeepSeek Agent 调用失败：{exc}") from exc

            tool_calls = [calls[k] for k in sorted(calls)]
            if not tool_calls:
                yield {
                    "type": "done",
                    "result": {
                        "answer": "".join(answer_parts).strip(),
                        "steps": steps,
                        "model": cfg.deepseek_model,
                        "usedTools": [s["tool"] for s in steps],
                    },
                }
                return

            messages.append({
                "role": "assistant",
                "content": "".join(answer_parts),
                "tool_calls": tool_calls,
            })
            for call in tool_calls:
                fn = call.get("function") or {}
                name = str(fn.get("name", ""))
                args = _parse_args(fn.get("arguments"))
                # 成稿类工具要跑几十秒，先告诉前端「正在执行什么」，避免空转假死
                yield {"type": "toolstart", "tool": name, "args": args}
                result = await execute(name, args)
                step = {
                    "tool": name, "args": args,
                    "result": result["structured"],
                    "callId": call.get("id", ""),
                }
                steps.append(step)
                yield {"type": "step", "step": step}
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.get("id", ""),
                    "content": result["text"],
                })

        # 步数用尽仍未收敛：明确告知，不把截断冒充正常回答
        yield {
            "type": "done",
            "result": {
                "answer": "已查询知识库，但问题较复杂，工具调用达到上限。请缩小问题范围后重试，或直接查看下方工具返回的结果。",
                "steps": steps,
                "model": cfg.deepseek_model,
                "usedTools": [s["tool"] for s in steps],
                "truncated": True,
            },
        }
    finally:
        if owns_client:
            await http.aclose()
