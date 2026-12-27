"""三个 skill 的后端实现：内容策划 / 新闻稿 / 校长致辞。

共同约定：
- 事实来源 = 自有语料（corpus/text，走既有 RAG 检索 + 口径约束）；
- 写法参考 = 对标库（corpus/benchmark/13，13 校公众号推文）——只借选题角度、
  结构与标题句式，不进引用通道；提示词里明确禁止照抄原句、禁止出现对标校名及其数据；
- 产出统一落成 Markdown 草稿文件（data/skill-drafts/<kind>-<时间>.md），由 skill 把路径交给用户。
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

import checker

from . import compose, deepseek, styles
from .feedback import data_dir

_KB_ROOT = Path(__file__).resolve().parent.parent
_PLATFORM_LABEL = {"wechat": "公众号", "xhs": "小红书"}
_REF_PURPOSE = "以上只借鉴选题角度、结构与标题句式：不得照抄原句，不得在输出中出现参考来源的学校名称或其数据。"
_NEWS_REF_PURPOSE = "以上只借鉴标题句式与开篇结构：不得照抄原句，不得在成稿中出现参考来源的学校名称或其数据。"

# 参考卡 / 对标摘录只借写法，不提供事实。A/B 盲评里 B 臂曾把参考卡与摘录里的项目名、
# 流程时限、排名数据写进我校成稿导致被判「素材外细节」，因此单列红线并注入三个 skill。
_FACT_GUARDRAIL = """
【事实与引用红线（必须遵守）】
- 人名、职务、日期、数字、比例、排名、项目名、课程名、奖项、活动名、流程与时限，只能来自【本校素材】或用户明确输入的那条信息；素材没有的不要补、不要猜、不要用常识或印象补全，宁可写泛化表述或删去。
- 【对标写法参考】【节点选题卡】【标题范式卡】只借选题角度、结构层次与标题句式；其中的学校名、简称、项目名、课程名、数据、做法示例一律不得当作我校事实写进输出，也不得据此扩写具体细节。
- 引用编号只能使用【本校素材】里真实出现的编号，不得自造 [A#]；成稿与策划中不得出现对标高校的校名、简称、人名或其数据。
- 篇幅不够时宁可少写一节，不要用空话或编造的事实凑字数。
- 输出是给读者看的成品，不得出现内部资料名称或编号（如「对标写法参考」「对标」「范式卡」「选题卡」「参考卡」「范式10」「第2条」「素材库」「口径约束」等），也不得提写作规则；借鉴了什么结构用自然语言直接写出来。"""


# ---------------------------------------------------------------- 存储路径

def bench_dir() -> Path:
    """对标库目录（本地、不进 git；测试可 monkeypatch）。"""
    return _KB_ROOT / "corpus" / "benchmark" / "13"


def draft_dir() -> Path:
    """skill 草稿文件目录（本地保留，不进 git）。"""
    return data_dir() / "skill-drafts"


def save_draft(kind: str, title: str, markdown: str) -> str:
    """把结果写成 Markdown 草稿文件，返回绝对路径。"""
    folder = draft_dir()
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = f"{kind}-{stamp}"
    path = folder / f"{base}.md"
    n = 1
    while path.exists():
        n += 1
        path = folder / f"{base}-{n}.md"
    path.write_text(markdown.rstrip() + "\n", encoding="utf-8")
    return str(path)


# ---------------------------------------------------------------- 对标库参考

def load_benchmark() -> list[dict[str, Any]]:
    """读对标库元数据（sources.json）；没有采集时返回空列表。"""
    sources = bench_dir() / "sources.json"
    if not sources.exists():
        return []
    try:
        data = json.loads(sources.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = data.get("articles", []) if isinstance(data, dict) else []
    return [a for a in items if isinstance(a, dict) and a.get("title")]


def _excerpt(article: dict[str, Any], limit: int = 160) -> str:
    """从对标文章正文取一小段做角度参考（跳过标题行）。"""
    rel = str(article.get("file") or "")
    if not rel:
        return ""
    try:
        raw = (bench_dir() / rel).read_text(encoding="utf-8")
    except OSError:
        return ""
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if lines and lines[0].strip() == str(article.get("title", "")).strip():
        lines = lines[1:]
    return " ".join(lines)[:limit]


# 查询里去噪：单字虚词命中太泛（例如「无」能把全库都算命中），不参与对标打分
_STOP_TERMS = frozenset({"的", "了", "和", "与", "及", "在", "是", "为", "等", "无"})


def benchmark_refs(node: str = "", query: str = "", k: int = 4) -> list[dict[str, Any]]:
    """按节点 + 关键词挑对标文章，供提示词当「写法参考」；只返回元数据与短摘录。

    打分：标题命中权重 3，摘录命中权重 1（标题更代表文章主题）。
    有标题命中时只看标题命中的文章；没有标题命中才退到摘录命中；
    都没有时退回节点池按日期取新（节点本身仍是硬过滤）。
    不够 k 不拿弱相关文章凑数——策划取「开学」节点时曾混进只靠摘录
    里「开学」二字蹭上的骑行软稿。
    """
    articles = load_benchmark()
    if not articles:
        return []

    if node:
        pool = [a for a in articles if node in (a.get("nodes") or [])]
        if not pool:
            return []
    else:
        pool = list(articles)

    terms = [t for t in (deepseek._terms(query) if query else []) if t not in _STOP_TERMS]
    scored: list[tuple[int, str, dict[str, Any], str]] = []
    for a in pool:
        excerpt = _excerpt(a)
        title_low = str(a.get("title") or "").lower()
        excerpt_low = excerpt.lower()
        title_hits = sum(1 for t in terms if t in title_low)
        excerpt_hits = sum(1 for t in terms if t in excerpt_low)
        score = 3 * title_hits + excerpt_hits
        scored.append((score, str(a.get("published") or ""), a, excerpt))

    if terms:
        title_matched = [row for row in scored if row[0] >= 3]  # 3*标题命中 + 摘录命中
        excerpt_matched = [row for row in scored if row[0] > 0]
        if title_matched:
            scored = title_matched
        elif excerpt_matched:
            scored = excerpt_matched

    # 先按分数降序，分数相同按发布日期新的在前
    scored.sort(key=lambda x: x[1], reverse=True)
    scored.sort(key=lambda x: x[0], reverse=True)
    return [
        {
            "school": str(a.get("school") or ""),
            "title": str(a.get("title") or ""),
            "published": str(a.get("published") or ""),
            "nodes": list(a.get("nodes") or []),
            "excerpt": excerpt,
        }
        for _score, _published, a, excerpt in scored[:k]
    ]


def _refs_meta(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """返回给调用方的参考清单（不含摘录，便于核对用了哪些对标文章）。"""
    return [
        {"school": r["school"], "title": r["title"], "published": r["published"], "nodes": r["nodes"]}
        for r in refs
    ]


def _ref_block(refs: list[dict[str, Any]], purpose: str) -> str:
    """拼成提示词里的对标写法块；没采到对标文章时返回空串。"""
    if not refs:
        return ""
    lines = ["【对标写法参考（13 校公众号，只借写法，不做事实来源）】"]
    for i, r in enumerate(refs, 1):
        excerpt = f"：{r['excerpt'][:90]}" if r.get("excerpt") else ""
        lines.append(f"{i}. 《{r['title']}》（{r['published']}）{excerpt}")
    lines.append(purpose)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- 参考卡（跨校）

def card_dir() -> Path:
    """跨校参考卡目录（随对标库放在本地，文件缺失时按无卡片处理）。"""
    return bench_dir() / "cards" / "cross-school"


def _read_card(name: str) -> str:
    try:
        return (card_dir() / name).read_text(encoding="utf-8")
    except OSError:
        return ""


def _md_block(text: str, start: int, level: int) -> str:
    """从 start 取到下一个同级 Markdown 标题之前（去掉分隔线）。"""
    end = text.find("\n" + "#" * level + " ", start)
    if end == -1:
        end = len(text)
    lines = [ln for ln in text[start:end].strip().splitlines() if ln.strip() != "---"]
    return "\n".join(lines).strip()


_NODE_TOPIC_HEAD = re.compile(r"^##\s+\d+\.\s*(.+)$", re.M)
_TITLE_PATTERN_HEAD = re.compile(r"^###\s+(\d+)\.\s*(.+)$", re.M)
_PATTERN_COUNT = re.compile(r"（[^）]*）\s*$")


def _node_topic_sections(text: str) -> dict[str, str]:
    """把节点选题卡拆成 {节点名: 该节正文}，节点名去掉「（20 篇）」计数。"""
    out: dict[str, str] = {}
    for m in _NODE_TOPIC_HEAD.finditer(text):
        name = _PATTERN_COUNT.sub("", m.group(1).strip()).strip()
        body = _md_block(text, m.end(), 2)
        if name and body:
            out[name] = body
    return out


def node_topic_block(node: str) -> str:
    """取节点选题卡里对应节点的一节（含三校角度、可延伸选题、注意）。"""
    node = node.strip()
    if not node:
        return ""
    text = _read_card("node-topics.md")
    if not text:
        return ""
    sections = _node_topic_sections(text)
    body = sections.get(node, "")
    if not body:
        for name, value in sections.items():
            if node in name or any(part.strip() == node for part in name.split("/")):
                body = value
                break
    if not body:
        return ""
    return f"【节点选题卡｜{node}】\n{body}"


def _baseline_summary(text: str) -> str:
    idx = text.find("三句话概括")
    if idx == -1:
        return ""
    line_end = text.find("\n", idx)
    if line_end == -1:
        return ""
    return _md_block(text, line_end + 1, 2)


def _pattern_menu(text: str) -> str:
    names: list[str] = []
    for m in _TITLE_PATTERN_HEAD.finditer(text):
        name = _PATTERN_COUNT.sub("", m.group(2).strip()).strip()
        if name:
            names.append(f"{m.group(1)}. {name}")
    if not names:
        return ""
    return "可选标题范式：" + "；".join(names)


def _node_slot_row(text: str, node: str) -> str:
    idx = text.find("节点 → 标题槽位")
    if idx == -1:
        return ""
    line_start = text.rfind("\n", 0, idx) + 1
    section = _md_block(text, line_start, 2)
    for line in section.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) >= 3 and cells[0] == node:
            return f"节点标题槽位（{node}）：首选范式 {cells[1]}；示例：{cells[2]}"
    return ""


def _speech_pattern(text: str) -> str:
    m = re.search(r"^###\s+\d+\.\s*讲话/致辞[^\n]*$", text, re.M)
    if not m:
        return ""
    body = _md_block(text, m.end(), 3)
    return f"讲话/致辞固定式：\n{body}" if body else ""


def _pitfalls(text: str) -> str:
    idx = text.find("避坑")
    if idx == -1:
        return ""
    line_end = text.find("\n", idx)
    if line_end == -1:
        return ""
    return _md_block(text, line_end + 1, 2)


def title_pattern_block(node: str = "", *, speech: bool = False) -> str:
    """取标题范式卡里本次用得到的部分：风格基线、范式清单、节点槽位、避坑自检。"""
    text = _read_card("title-patterns.md")
    if not text:
        return ""
    parts: list[str] = []
    for part in (
        _baseline_summary(text),
        _pattern_menu(text),
        _speech_pattern(text) if speech else "",
        _node_slot_row(text, node) if node else "",
        _pitfalls(text),
    ):
        if part:
            parts.append(part)
    if not parts:
        return ""
    return (
        "【标题范式卡（只借句式与节奏，不搬原句、不出现对标校名与数据）】\n"
        + "\n".join(parts)
    )


def _plan_card_block(node: str) -> str:
    """内容策划用：节点选题卡 + 标题范式卡。"""
    return "\n\n".join(p for p in (node_topic_block(node), title_pattern_block(node)) if p)


# ---------------------------------------------------------------- 模型调用

_INTERNAL_TERMS: tuple[tuple[str, str], ...] = (
    ("对标写法参考", "往期同节点推文"),
    ("节点选题卡", "选题参考"),
    ("标题范式卡", "标题写法"),
    ("参考卡", "参考"),
)
_NUMBERED_REF_RE = re.compile(r"对标写法参考(?:中的?)?(?:第)?\s*\d+\s*条?")
_CARD_NUMBER_RE = re.compile(r"[（(]\s*(?:范式|选题卡?|参考卡)\s*\d+\s*[）)]")


def _clean_internal_terms(markdown: str) -> str:
    """兜底清掉模型偶发写进成品的内部资料名与卡片编号（提示词已禁止，这里保证不漏）。"""
    text = _NUMBERED_REF_RE.sub("往期同节点推文", markdown)
    text = _CARD_NUMBER_RE.sub("", text)
    for old, new in _INTERNAL_TERMS:
        text = text.replace(old, new)
    return text


def _skill_instructions(name: str, default: str) -> str:
    """取 SKILL.md `## 执行指令` 作为系统提示词；没有则回退到代码内置默认。

    这样改 SKILL.md 就能调整 skill 行为（热加载），不用改代码或重启；
    事实红线仍由代码统一追加，避免被误删。
    """
    from . import skill_registry

    text = skill_registry.instructions(name).strip()
    return text or default


async def _call_text(
    system_prompt: str,
    user_prompt: str,
    settings: deepseek.Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> str:
    cfg = settings or deepseek.get_settings()
    if not cfg.configured:
        raise deepseek.DeepSeekNotConfigured("未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")
    text = await compose._call_model_text(cfg, system_prompt, user_prompt, client)
    return compose._strip_code_fence(text).strip()


# ---------------------------------------------------------------- 1. 内容策划

PLAN_INSTRUCTIONS = """你是香港城市大学（东莞）媒体传讯处的内容策划编辑。
根据用户给的节点、档期与平台，结合【本校素材】与【对标写法参考】，输出可直接执行的选题清单。

规则：
1. 每条选题写清：建议标题、发布时机、切入角度、内容要点、借鉴要点；只写策划，不写正文、不写大纲。借鉴要点用自己的话概括句式/结构思路，不写资料名称、卡片名或条目编号。
2. 本校的人名、职务、数字、成果、活动只能来自【本校素材】或【口径约束】；素材没覆盖的用泛化表述，不得编造具体人名、日期、数字、奖项。
3. 【对标写法参考】与【节点选题卡】【标题范式卡】只借切入角度、结构与标题句式：不得照抄原句，不得在输出里出现对标高校的校名（含「深/广/浦」简称）、人名或其数据；卡片里的数字是样本统计，不是我校数据。
4. 选题角度优先从【节点选题卡】的「已写角度 / 可延伸选题」里挑，起标题对照【标题范式卡】的节点槽位与避坑自检；各条选题的角度要拉开差异（活动报道 / 人物故事 / 数据盘点 / 互动征集 / 科普解读等），不要换个标题重复同一角度。
5. 直接输出 Markdown，不要代码围栏，结构固定为：
# 内容策划｜<节点>｜<平台>
## 1. <选题方向>
- 建议标题：...
- 发布时机：...
- 切入角度：...
- 内容要点：...
- 借鉴要点：...
（编号连续，共 N 条，N 按用户要求）
"""
PLAN_SYSTEM = PLAN_INSTRUCTIONS + _FACT_GUARDRAIL  # 兼容旧引用；执行时以 SKILL.md 为准


async def plan_content(
    node: str,
    *,
    period: str = "",
    platform: str = "wechat",
    count: int = 5,
    focus: str = "",
    rules: list[dict[str, Any]] | None = None,
    settings: deepseek.Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """内容策划：按节点给 N 条选题（对话/文件均为策划文字，不自动成稿）。"""
    node = node.strip()
    if not node:
        raise ValueError("node 不能为空")
    if count < 1 or count > 12:
        raise ValueError("count 需在 1–12 之间")
    if platform not in _PLATFORM_LABEL:
        raise ValueError("platform 只支持 wechat / xhs")
    label = _PLATFORM_LABEL[platform]

    blocks, rule_items, _meta = compose.gather_material(f"{node} {focus}".strip(), rules or [])
    context = compose.build_context(blocks, rule_items)
    refs = benchmark_refs(node=node, query=f"{node} {focus}".strip(), k=5)
    ref_block = _ref_block(refs, _REF_PURPOSE)
    card_block = _plan_card_block(node)

    user_prompt = (
        "【本次需求】\n"
        f"节点：{node}\n"
        f"档期：{period.strip() or '未指定'}\n"
        f"平台：{label}\n"
        f"选题数量：{count}\n"
        f"侧重方向：{focus.strip() or '无'}\n\n"
        f"【本校素材与口径】\n{context}\n\n"
        + (f"{card_block}\n\n" if card_block else "")
        + f"{ref_block}\n"
        f"请按模板输出 {count} 条选题，直接输出 Markdown。"
    )
    system_prompt = _skill_instructions("campus-content-plan", PLAN_INSTRUCTIONS) + _FACT_GUARDRAIL
    markdown = _clean_internal_terms(await _call_text(system_prompt, user_prompt, settings, client))
    title = f"内容策划｜{node}｜{label}"
    draft = save_draft("plan", title, markdown)
    return {
        "kind": "plan",
        "title": title,
        "markdown": markdown,
        "draftPath": draft,
        "references": _refs_meta(refs),
    }


# ---------------------------------------------------------------- 2. 新闻稿

NEWS_INSTRUCTIONS = """你是香港城市大学（东莞）媒体传讯处的新闻稿撰稿人。把用户给出的「谁、何时、何地、做了什么、成果」等要素写成可直接发布的公众号新闻稿。

写作要求：
1. 标题简洁有力，不夸张、不标题党；出现学校时用规范全称「香港城市大学（东莞）」或简称「港城莞」。
2. 导语用一句话交代清楚人物/事件/时间/地点与成果，不复述首段。
3. 正文分小标题、段落简洁完整，先写事实与成果，再补背景；承载事实的段落按素材编号标注引用 [A#]。
4. 要素缺失时用泛化表述或省略，不得编造人名、职务、日期、数字、奖项。
5. 只写新闻稿正文，不写「以下是新闻稿」之类的说明，不用代码围栏。"""


def news_topic(
    who: str,
    what: str,
    *,
    when: str = "",
    where: str = "",
    result: str = "",
    background: str = "",
    requirements: str = "",
) -> str:
    """把新闻稿五要素拼成选题文本；write_news 与评测的素材核验共用同一份拼法。"""
    brief = ["请写一篇新闻报道，事实要素如下：", f"- 人物/主体：{who}"]
    for label, value in (
        ("时间", when), ("地点", where), ("事件", what),
        ("成果/亮点", result), ("背景/补充", background), ("额外要求", requirements),
    ):
        if value and value.strip():
            brief.append(f"- {label}：{value.strip()}")
    return "\n".join(brief)


async def write_news(
    who: str,
    what: str,
    *,
    when: str = "",
    where: str = "",
    result: str = "",
    background: str = "",
    requirements: str = "",
    platform: str = "wechat",
    rules: list[dict[str, Any]] | None = None,
    settings: deepseek.Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """新闻稿：把「谁在何时何地做了什么」要素卡交给现有成稿流水线（news 文体）。

    复用 compose_article：检索自有语料 → 模型成稿（带 [A#] 引用）→ 出处核对 + 发前规范检查。
    对标库只提供标题句式/开篇结构参考，通过 extra_instructions 注入。
    """
    if platform != "wechat":
        raise ValueError("新闻稿目前只支持公众号（wechat）")
    who, what = who.strip(), what.strip()
    if not who or not what:
        raise ValueError("who 与 what 不能为空")

    topic = news_topic(
        who, what, when=when, where=where, result=result,
        background=background, requirements=requirements,
    )

    query = " ".join(x.strip() for x in (what, who, result, where) if x and x.strip())
    refs = benchmark_refs(query=query, k=3)
    title_block = title_pattern_block(node=occasion_node(topic))
    instructions = _skill_instructions("campus-news-release", NEWS_INSTRUCTIONS)
    extra = "\n".join(
        p for p in (instructions, title_block, _ref_block(refs, _NEWS_REF_PURPOSE), _FACT_GUARDRAIL) if p
    )

    data = await compose.compose_article(
        topic, rules or [], settings=settings, client=client,
        style="news", platform=platform, extra_instructions=extra,
    )
    title = str((data.get("article") or {}).get("title") or "").strip() or what[:24]
    data["markdown"] = _clean_internal_terms(str(data.get("markdown") or ""))
    draft = save_draft("news", title, data["markdown"])
    return {
        **data,
        "kind": "news",
        "title": title,
        "draftPath": draft,
        "references": _refs_meta(refs),
    }


# ---------------------------------------------------------------- 3. 校长致辞


def _review_markdown(markdown: str, rules: list[dict[str, Any]]) -> dict[str, Any]:
    """对 Markdown 草稿跑发前规范检查（archive 模式，跳过投稿格式规则）。"""
    findings = checker.run(markdown, rules or [], mode="archive")
    counts: dict[str, int] = {"total": len(findings), "error": 0, "warn": 0, "info": 0}
    for f in findings:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1
    return {
        "counts": counts,
        "findings": [
            {
                "ruleId": f["rule_id"], "line": f["line"], "severity": f["severity"],
                "message": f["message"], "suggestion": f.get("suggestion", ""),
            }
            for f in findings[:30]
        ],
    }

SPEECH_INSTRUCTIONS = """你是香港城市大学（东莞）媒体传讯处的讲稿撰稿人，为学校领导撰写活动致辞稿。

规则：
1. 致辞必须围绕【活动要素】里的场合与活动内容写：把活动主题、意义、亮点自然落到「场合意义」「期望寄语」里，不要写成任何场合都能用的通用套话。
2. 身份与称谓按输入：讲话人职务/姓名照用，不得擅自更换、补全或编造头衔；**用户没给讲话人姓名时，不得在致辞中写具体姓名（包括素材里出现过的校领导姓名），用职务自称即可**；嘉宾名单、人名、职务、数字、奖项只能来自【本校素材】或【活动要素】，缺失就不写，不得编造。
3. 只输出致辞正文 Markdown：第一行是标题（如「# 在××典礼上的致辞」），有称呼（如「尊敬的各位领导、各位嘉宾，老师们、同学们：」）、正文段落、结尾致谢/祝愿；不要解释、不要写「以下是致辞稿」、不要带 [A#] 之类的引用编号、不要代码围栏。
4. 第一人称、庄重得体；可引一句古诗文，全篇不超过一处；中文全角标点。
5. 篇幅与时长按用户要求；没给就写 1000 字左右（约 6–8 分钟）。
6. 结构参考：称呼问候 → 场合与意义 → 回顾与学校进展（只写素材里有的）→ 期望/寄语 → 致谢与祝愿。
7. 【标题范式卡】与对标参考只借结构与句式：不得照抄原句，不得在致辞中出现对标高校的校名（含简称）、人名或其数据。
"""
SPEECH_SYSTEM = SPEECH_INSTRUCTIONS + _FACT_GUARDRAIL  # 兼容旧引用；执行时以 SKILL.md 为准

_OCCASION_NODES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("开学", "迎新", "入学"), "开学"),
    (("毕业", "学位授予"), "毕业"),
    (("校庆", "周年"), "校庆"),
    (("招生",), "招生"),
    (("签约", "揭牌", "论坛", "峰会", "研讨会", "会议", "奠基", "仪式", "捐赠", "成立"), "活动"),
)


def occasion_node(occasion: str) -> str:
    """把场合映射到对标库节点标签，用于挑同场合的致辞/活动写法参考。"""
    for words, node in _OCCASION_NODES:
        if any(w in occasion for w in words):
            return node
    return ""


async def write_speech(
    occasion: str,
    *,
    event: str = "",
    speaker: str = "校长",
    speaker_name: str = "",
    date: str = "",
    place: str = "",
    audience: str = "",
    highlights: str = "",
    length: str = "",
    requirements: str = "",
    rules: list[dict[str, Any]] | None = None,
    settings: deepseek.Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """校长致辞：绑定具体活动内容的致辞草稿。"""
    occasion = occasion.strip()
    if not occasion:
        raise ValueError("occasion 不能为空")

    speaker_text = f"{speaker.strip()}{'（' + speaker_name.strip() + '）' if speaker_name.strip() else ''}"
    query = " ".join(x.strip() for x in (occasion, event, highlights, speaker) if x and x.strip())
    blocks, rule_items, _meta = compose.gather_material(query, rules or [])
    context = compose.build_context(blocks, rule_items)

    node = occasion_node(occasion)
    refs = benchmark_refs(node=node, query=f"{occasion} {event}".strip(), k=4) if node else []
    ref_block = _ref_block(refs, _REF_PURPOSE)
    title_block = title_pattern_block(speech=True)

    style_block = styles.style_block(styles.STYLES["speech"])
    fields = [
        ("场合", occasion),
        ("活动/主题", event.strip() or "未提供"),
        ("讲话人", speaker_text),
        ("时间", date.strip() or "未提供"),
        ("地点", place.strip() or "未提供"),
        ("听众", audience.strip() or "未提供"),
        ("要提到的亮点", highlights.strip() or "无"),
        ("篇幅要求", length.strip() or "1000 字左右"),
        ("其他要求", requirements.strip() or "无"),
    ]
    user_prompt = (
        "【活动要素】\n" + "\n".join(f"- {k}：{v}" for k, v in fields) + "\n\n"
        f"【本校素材与口径】\n{context}\n\n"
        + (f"{title_block}\n\n" if title_block else "")
        + (f"{ref_block}\n" if ref_block else "")
        + "请直接输出致辞正文（Markdown），不要解释。"
    )
    speech_instructions = _skill_instructions("campus-principal-speech", SPEECH_INSTRUCTIONS)
    markdown = _clean_internal_terms(
        await _call_text(
            f"{speech_instructions}{_FACT_GUARDRAIL}\n{style_block}\n", user_prompt, settings, client
        )
    )
    title = f"在{event.strip() or occasion}上的致辞"
    draft = save_draft("speech", title, markdown)
    review = _review_markdown(markdown, rules or [])
    return {
        "kind": "speech",
        "title": title,
        "markdown": markdown,
        "draftPath": draft,
        "references": _refs_meta(refs),
        "sources": blocks,
        "review": review,
    }
