"""公众号文章生成：检索知识库 → 模型成稿 → 后端校验出处与规范。

主线功能（项目的 P0）：把 Agent 从「检索问答」升级为「产出成稿」。

流水线三段，职责严格分开：
  1. 检索（确定性）：按选题从档案 / 往期推文检索带文件名+行号的片段，
     再取相关写作规范。给模型的每条素材都编号 A1../R1..，出处随片段走。
  2. 成稿（模型）：DeepSeek 只用编号素材写结构化文章，每个段落必须带 [A#] 引用；
     没有依据的内容不写，查不到就明说。模型不产出校验结论。
  3. 校验（确定性）：后端核对引用编号是否真实存在、段落是否无出处，
     并把成稿正文交给 checker.py 规则引擎跑一遍，命中作为「发前检查」返回。

红线：模型只组织语言，事实与出处来自检索结果；无法溯源的内容会被标记，
不冒充有据。配置与密钥复用 deepseek.Settings。
"""

from __future__ import annotations

import json
import re
from typing import Any, AsyncIterator

import httpx

import checker

from . import deepseek, export_html, figures, style_profile, styles, xhs_account, search as corpus_search

MAX_CONTEXT_BLOCKS = 24   # 交给模型的素材块上限（控制 token）
MAX_PER_QUERY = 6         # 每个检索词取多少行
CITES_LIMIT = 40          # 单段引用文本截断长度

# 成稿模式：素材充足时严格接地；素材不足时用通识兜底，且明确标注为「通识撰写」。
# 两种模式都禁止编造本校具体人名 / 日期 / 数字 / 奖项等硬事实，区别只在
# 「无据段落能不能写成正文」——严格模式留占位待用户补素材，兜底模式写成
# 通用内容并让前端标记「通识」。这样语料没覆盖的选题（如元旦跨年活动）
# 也能出一篇可用稿，同时不冒充有据。
MODE_GROUNDED = "grounded"
MODE_GENERAL = "general"
MIN_GROUNDED_BLOCKS = 2   # 命中少于此数视为素材不足，转通识兜底

COMPOSE_SYSTEM_PROMPT = """你是香港城市大学（东莞）媒体传讯处的编辑。
你的任务：依据下面【素材库】与通用写作知识，写一篇可直接使用的稿件草稿。

【最高优先级：违反即为不合格】
- 校名：全文第一次出现校名必须是全称「香港城市大学（东莞）」，不得首次就写「港城大（东莞）」「港城莞」「港城大」等简称（小红书标题不写校名，正文首段必须写全称）。
- 港澳台：集体提法必须写成「港澳台地区」或「港澳台同胞」，不得光写「港澳台」（「港澳台侨联招」「港澳台办」等专有名词照原样）。
- 校领导姓名旁必须带职务全称（如「执行校长鲁春教授」），不得只写「副校长」。
以上三条优先于一切格式、字数与风格要求。

硬性要求：
1. 【素材库】中的事实优先使用：用到某条素材的段落末尾标它的编号，如 [A1][A3]，并把编号填进该段 cites。
2. 素材未覆盖的部分允许基于通识写成完整正文（cites 留空），但严禁编造本校具体人名、职务、
   精确日期、时刻、地点、主办单位、活动主题名称、参与人数、名次、奖项名称等硬事实；
   这些只能来自素材或【口径约束】。通识段落请用泛化表述（如「岁末时分」「不少同学会」「通常会有」），
   不要写成「某年某月某日某部门主办某活动」这种看似确凿的纪实句。
3. 通识段落要写得像正常正文，不要输出「（素材不足，待补充）」这类占位符，也不要留「待补充」字样。
4. 严禁把截断片段当正文：不要输出「…」「……」或「素材原文截断」等编辑批注。
   某句话在素材里不完整就整句不用，宁可少写一段，也不要照抄半句或补出解释。
5. 遵守给出的【写作规范】与【口径约束】；中文用全角标点。
6. cites 数组里只能填【素材库】中真实存在的编号；通识段落 cites 留空、text 写完整正文，由前端标记「通识」。
7. 不要输出 markdown 代码块，只输出 JSON。
"""

# 平台决定「写成什么形态」：公众号分小节长文，小红书短段笔记 + 话题标签。
# 两段只描述输出格式，不碰素材与出处规则，避免与上面的硬性要求冲突。
_JSON_BLOCK: dict[str, str] = {
    "wechat": """【输出结构】公众号文章
{
  "title": "文章标题",
  "lead": "导语，100 字以内",
  "sections": [
    {"heading": "小标题", "paragraphs": [
      {"text": "段落正文", "cites": ["A1", "A3"]}
    ]}
  ],
  "imageSuggestions": [{"after": "小标题或段落序号", "description": "建议配图内容"}]
}
文风：标题抓人但不夸张，导语短，正文分小标题，段落简洁完整。""",
    "xhs": """【输出结构】小红书笔记
{
  "title": "标题，20 字以内，可用 1 个 emoji",
  "lead": "开头钩子，1–2 句",
  "sections": [
    {"heading": "", "paragraphs": [
      {"text": "一段正文，1–2 句", "cites": ["A1"]}
    ]}
  ],
  "tags": ["#话题标签1", "#话题标签2"],
  "imageSuggestions": [{"after": "第几段", "description": "建议配图内容"}]
}
文风：第一人称「我」带读者逛，直接对「你」说话，标题与正文同一视角；短句（15–25 字），先场景后信息，不复述素材的通稿句式。
sections 的 heading 一律留空，全文不分小标题；需要分隔时在关键段落开头用 emoji（全篇 2–4 处）；tags 给 7–10 个，每个以 # 开头；标题不写校名（含简称），正文首段写全称。""",
}


def compose_system_prompt(platform: str) -> str:
    """通用写作规则 + 该平台的输出结构。"""
    block = _JSON_BLOCK.get(platform, _JSON_BLOCK["wechat"])
    return f"{COMPOSE_SYSTEM_PROMPT}\n{block}\n"


REVISE_SYSTEM_PROMPT = """你是香港城市大学（东莞）媒体传讯处的编辑，正在修改一篇已成型草稿。
任务：只按【修改指令】调整【当前草稿】，其余内容原样保留。

硬性要求：
1. 素材编号 A# 与当前草稿一致，cites 只能引用【素材库】里真实存在的编号，不许编新编号；通识段落 cites 保持留空。
2. 不许引入素材库之外的本校具体人名、职务、精确日期、数字、名次、奖项名称；原稿没有的硬事实依然不许补。
   指令要求补充内容而素材未覆盖时，可写通识性正文（cites 留空），不要因此留空或写「待补充」。
3. 指令没提到的标题、小标题、段落、配图建议逐字保留，不要顺手润色或重排结构。
4. 不许输出「…」「……」或「素材原文截断」「待补充」等编辑批注；不完整的句子直接删掉。
5. 按指令需要拆并段落时，cites 跟随内容迁移，不要丢失出处。
6. 遵守【写作规范】与【口径约束】；标题与正文里校名首次出现写全称「香港城市大学（东莞）」，
   不要为了标题简短改成「港城大」等简称。
7. 改稿时顺手守住两条口径：「港澳台」写全为「港澳台地区」/「港澳台同胞」（「港澳台侨联招」等专名除外）；
   校领导姓名旁带职务全称。
8. 不要输出 markdown 代码块，只输出 JSON。
"""

_REVISE_JSON: dict[str, str] = {
    "wechat": """【输出结构】与当前草稿完全一致：
{"title": "", "lead": "", "sections": [{"heading": "", "paragraphs": [{"text": "", "cites": []}]}], "imageSuggestions": [{"after": "", "description": ""}]}""",
    "xhs": """【输出结构】与当前草稿完全一致，并保留 tags：
{"title": "", "lead": "", "sections": [{"heading": "", "paragraphs": [{"text": "", "cites": []}]}], "tags": [""], "imageSuggestions": [{"after": "", "description": ""}]}
小红书要求：heading 保持为空，正文短段口语，tags 沿用原稿（除非指令要求改标签）。""",
}


def revise_system_prompt(platform: str) -> str:
    block = _REVISE_JSON.get(platform, _REVISE_JSON["wechat"])
    return f"{REVISE_SYSTEM_PROMPT}\n{block}\n"



def _title_hints(rules: list[dict]) -> str:
    """从 TITLE-001 规则生成「人物 → 规范职务」对照，附在系统提示里。

    素材原文常只写「副校长李娟教授」，模型照抄就踩 TITLE-001（少限定语）。硬编码
    一份对照表迟早和 rules 脱节，这里直接读规则里的 people/must_near 映射，规则改
    了提示自动跟着改。没有该规则时返回空串，不影响别的场景。
    """
    for rule in rules or []:
        if rule.get("id") != "TITLE-001":
            continue
        people = (rule.get("params") or {}).get("people") or []
        pairs = [
            f"{p['name']}={p['must_near'][0]}"
            for p in people
            if p.get("name") and p.get("must_near")
        ]
        if pairs:
            return (
                "【职务口径】素材里这些人的规范职务为 "
                + "、".join(pairs)
                + "。素材只写「副校长」「协理副校长」这类泛称时，按此补全限定语，属于规范要求，不算编造。\n"
            )
    return ""


def _dedup_search(query: str, limit: int) -> list[dict]:
    """整句混合检索（BM25 + 语义向量），不再拆词逐个 AND。

    旧实现把 query 拆成词逐个查，语义路永远拿不到整句，换一种说法就召回不到
    相关段落。现在整句入检，稀疏与稠密两路各取所需；去重交给 gather_material。
    """
    try:
        return corpus_search.search(query, limit=limit, mode="hybrid").get("results", [])
    except OSError:
        return []


def gather_material(topic: str, rules: list[dict]) -> tuple[list[dict], list[dict], dict]:
    """确定性检索：把选题变成素材编号，供模型引用。

    返回 (blocks, rule_items, meta)。blocks 每项含 ref / kind / text / file / line。
    """
    terms = deepseek._terms(topic, limit=8)
    # 整句混合检索是主力：语义路负责换词召回，BM25 负责词面精确命中。
    # 旧的「逐词 AND」会把「写一」「一篇」这类常见 2-gram 也拿去 BM25 查，
    # 反而召回一堆无关素材；只有整句结果明显不足时才用主题词补。
    raw: list[dict] = []
    seen: set[tuple[str, int]] = set()

    def collect(query: str, limit: int) -> None:
        for r in _dedup_search(query, limit):
            key = (r["file"], r["line"])
            if key in seen:
                continue
            seen.add(key)
            raw.append(r)

    collect(topic, MAX_CONTEXT_BLOCKS)
    if len(raw) < 8:
        for term in terms[:5]:
            if len(raw) >= MAX_CONTEXT_BLOCKS:
                break
            collect(term, MAX_PER_QUERY)
    # score 是 RRF 融合分（跨路可比），hits 只是兼容旧结果的词面命中数
    raw.sort(key=lambda r: -(r.get("score") or r.get("hits", 0)))

    blocks: list[dict] = []
    for r in raw[:MAX_CONTEXT_BLOCKS]:
        ref = f"A{len(blocks) + 1}"
        is_wx = r["file"].endswith("_WX")
        blocks.append({
            "ref": ref,
            "kind": "wechat" if is_wx else "archive",
            # 用完整块而不是 96 字摘要：摘要按首个查询词居中截取，
            # 关键事实常被切在窗口外，模型会误判「素材不足」。
            "text": r.get("text") or r["excerpt"],
            "file": r["file"] + ".txt",
            "line": r["line"],
        })

    # 写作规范：用主题词对规则打分，取最相关的几条作为风格约束
    scored: list[tuple[int, dict]] = []
    for rule in rules:
        hay = " ".join(str(rule.get(k, "")) for k in ("id", "desc", "suggestion", "category"))
        hit = deepseek._score(hay, terms)
        if hit:
            scored.append((hit, rule))
    scored.sort(key=lambda x: -x[0])
    rule_items: list[dict] = []
    for _hit, rule in scored[:6]:
        rid = f"R{len(rule_items) + 1}"
        rule_items.append({
            "ref": rid,
            "id": rule["id"],
            "text": rule["desc"] + (f"；建议：{rule['suggestion']}" if rule.get("suggestion") else ""),
            "source": rule.get("source", ""),
        })

    return blocks, rule_items, {
        "terms": terms,
        "scanned": len(corpus_search.load_corpus(str(corpus_search.corpus_dir()))),
    }


def gather_outline_material(
    outline: dict, rules: list[dict] | None = None
) -> tuple[list[dict], list[dict], dict]:
    """按（确认后的）大纲逐节检索素材：每节用自己的小标题检索，互不覆盖。

    用户可能只把某一节的小标题改成新主题（如第 3 节改成「学生生源」），其余小节保持不变。
    如果按「标题 + 全部小标题」合并检索，改过的那节会被标题和其他节的关键词淹没，拿不到对应素材；
    逐节检索才能让该节拿到匹配素材，同时其他节保留各自素材。
    meta["sectionRefs"] 与 sections 一一对应，供成稿提示词按节指定优先素材。
    """
    rules = rules or []
    per_section = 4
    title_limit = 4
    seen: set[tuple[str, int]] = set()
    key_to_ref: dict[tuple[str, int], str] = {}
    blocks: list[dict] = []

    def take(results: list[dict], limit: int) -> list[str]:
        refs: list[str] = []
        for r in results:
            if len(refs) >= limit:
                break
            key = (r["file"], r["line"])
            existing = key_to_ref.get(key)
            if existing:
                if existing not in refs:
                    refs.append(existing)
                continue
            if key in seen:
                continue
            seen.add(key)
            ref = f"A{len(blocks) + 1}"
            key_to_ref[key] = ref
            is_wx = r["file"].endswith("_WX")
            blocks.append({
                "ref": ref,
                "kind": "wechat" if is_wx else "archive",
                "text": r.get("text") or r["excerpt"],
                "file": r["file"] + ".txt",
                "line": r["line"],
            })
            refs.append(ref)
        return refs

    title = str(outline.get("title") or "").strip()
    if title:
        take(_dedup_search(title, title_limit), title_limit)

    section_refs: list[list[str]] = []
    for i, sec in enumerate(outline.get("sections") or []):
        heading = str((sec or {}).get("heading") or "").strip()
        if not heading and i == 0 and title:
            heading = title
        refs = take(_dedup_search(heading, per_section * 3), per_section) if heading else []
        section_refs.append(refs)

    terms = outline_search_terms(outline)
    scored: list[tuple[int, dict]] = []
    for rule in rules:
        hay = " ".join(str(rule.get(k, "")) for k in ("id", "desc", "suggestion", "category"))
        hit = deepseek._score(hay, terms)
        if hit:
            scored.append((hit, rule))
    scored.sort(key=lambda x: -x[0])
    rule_items: list[dict] = []
    for _hit, rule in scored[:6]:
        rid = f"R{len(rule_items) + 1}"
        rule_items.append({
            "ref": rid,
            "id": rule["id"],
            "text": rule["desc"] + (f"；建议：{rule['suggestion']}" if rule.get("suggestion") else ""),
            "source": rule.get("source", ""),
        })

    return blocks, rule_items, {
        "terms": terms,
        "sectionRefs": section_refs,
        "scanned": len(corpus_search.load_corpus(str(corpus_search.corpus_dir()))),
    }


def build_context(blocks: list[dict], rule_items: list[dict]) -> str:
    lines: list[str] = []
    brief = checker.authority_brief()
    if brief:
        lines.append("【口径约束】（非素材，不可作为 [A#] 引用）")
        lines.append(brief)
        lines.append("涉及上述口径时按权威值写；素材库若出现旧版数值，以此为准。")
        lines.append("")
    lines.append("【素材库】（每条的编号用于正文引用）")
    for b in blocks:
        lines.append(f"- [{b['ref']}] {b['text']}（来源：{b['file']} 第 {b['line']} 行）")
    if not blocks:
        lines.append("- （素材库为空：知识库中未检索到与该选题相关的记录）")
        lines.append("  【通识成稿】本选题语料未覆盖，请基于通识写完整文章（cites 全部留空）；")
        lines.append("  严禁编造本校具体人名、职务、日期、数字、名次、奖项，这些字段无素材时不要出现。")
    lines.append("\n【写作规范】（写稿时遵守）")
    for r in rule_items:
        lines.append(f"- [{r['ref']}] {r['id']}：{r['text']}")
    if not rule_items:
        lines.append("- （未匹配到特定写作规范，仍须遵守校名全称与中文全角标点的通用要求）")
    return "\n".join(lines)


def _strip_code_fence(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1]
        if t.endswith("```"):
            t = t.rsplit("```", 1)[0]
    return t.strip()


# 模型经常把 [A1] 直接写进正文（而不是只放在 cites 里），前端再渲染一次角标
# 就会显示成「[A1] [A1]」。这里把正文里的标记剥出来并回填到 cites：
# 显示只出现一次，引用核对照样能发现无效编号。
INLINE_CITE_RE = re.compile(r"[\[［]\s*([A-Za-z])\s*(\d{1,3})\s*[\]］]")

# 兜底：模型偶尔仍会把被切断的素材句照抄进正文，连省略号和编辑批注一起带出来。
# 这种半成品不能发给编辑，整句丢掉比留半句更安全。
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])")


def _drop_truncated_sentences(text: str) -> str:
    parts = _SENTENCE_SPLIT_RE.split(text)
    kept = [p for p in parts if "…" not in p and "素材原文截断" not in p]
    return "".join(kept).strip()


def _split_inline_cites(text: str) -> tuple[str, list[str]]:
    found = [f"{m.group(1)}{m.group(2)}".upper() for m in INLINE_CITE_RE.finditer(text)]
    cleaned = INLINE_CITE_RE.sub("", text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    # 引用编号常紧贴句号（「参与 。[A3]」），剥掉编号后会留下「参与 。」这种断句，
    # 把中文标点前的空白一并清掉
    cleaned = re.sub(r"[ \t]+([，。！？；：、）】」』”’])", r"\1", cleaned)
    cleaned = re.sub(r"([（【「『“‘])[ \t]+", r"\1", cleaned)
    return cleaned.strip(), found


def parse_article(raw: str) -> dict:
    """把模型输出解析为结构化文章；非法结构降级为空草稿，不抛异常给调用方。"""
    try:
        data = json.loads(_strip_code_fence(raw))
    except (ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}

    def clean_text(value: Any) -> str:
        if not isinstance(value, str):
            return ""
        return _drop_truncated_sentences(value.strip())

    sections: list[dict] = []
    for sec in data.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        paragraphs: list[dict] = []
        for p in sec.get("paragraphs") or []:
            if not isinstance(p, dict):
                continue
            text, inline_cites = _split_inline_cites(clean_text(p.get("text")))
            cites: list[str] = []
            for ref in inline_cites + [
                str(c).strip().upper() for c in (p.get("cites") or []) if str(c).strip()
            ]:
                if ref not in cites:
                    cites.append(ref)
            paragraphs.append({"text": text, "cites": cites[:8]})
        heading, _ = _split_inline_cites(clean_text(sec.get("heading")))
        sections.append({
            "heading": heading,
            "paragraphs": paragraphs,
        })

    images: list[dict] = []
    for im in data.get("imageSuggestions") or []:
        if isinstance(im, dict):
            images.append({
                "after": clean_text(im.get("after")),
                "description": clean_text(im.get("description")),
            })

    # 标题与导语没有引用字段，正文标记直接摘掉，避免露出 [A1] 这种内部编号
    title, _ = _split_inline_cites(clean_text(data.get("title")))
    lead, _ = _split_inline_cites(clean_text(data.get("lead")))

    # 话题标签只在小红书出现；统一补 # 前缀、去重、限 8 个，兼容模型漏写井号或写进正文数组
    tags: list[str] = []
    for raw_tag in data.get("tags") or []:
        if not isinstance(raw_tag, str):
            continue
        tag = re.sub(r"\s+", "", raw_tag.strip())
        if not tag:
            continue
        tag = tag if tag.startswith("#") else f"#{tag}"
        if tag not in tags:
            tags.append(tag)
    return {
        "title": title,
        "lead": lead,
        "sections": sections,
        "imageSuggestions": images,
        "tags": tags[:8],
    }


# 硬事实：数字（含中文数字量词）与规范职务。含这些的段落必须能溯源到素材。
_HARD_FACT_RE = re.compile(
    r"\d|[一二三四五六七八九十百千万亿两]+"
    r"(?:万|千|百|亿|个|位|名|人|年|月|日|次|场|项|所|家|篇|张|门|届|岁)"
    r"|教授|校长|院长|主任|博士|先生|女士|总监|副总裁"
)

# 互动/情绪引导句的特征词。这类句子本来就不承载事实，不该被当成「通识撰写」。
_INTERACTION_RE = re.compile(r"评论区|留言|你会|你最|你呢|一起|告诉|想先|期待|欢迎|不妨")


def is_expressive_paragraph(text: str) -> bool:
    """不含事实的互动/情绪句：评论引导这类句子不需要出处。

    只豁免「短 + 无硬事实 + 有互动特征」三者同时成立的段落。任一不满足就仍按
    无据段落处理——宁可多标一段让编辑核对，也不要把真正的无据叙述放过去。
    """
    stripped = text.strip()
    if not stripped or len(stripped) > 60:
        return False
    if _HARD_FACT_RE.search(stripped):
        return False
    return bool(_INTERACTION_RE.search(stripped))


def check_citations(
    article: dict, blocks: list[dict], mode: str = MODE_GROUNDED
) -> dict:
    """后端核对引用：无效编号 / 无出处段落都要暴露给用户，不冒充有据。

    mode 只是检索阶段的预判；最终以成稿实际引用为准——只要出现无引用段落就判为
    general（通识撰写），哪怕检索命中过素材。这样弱相关素材不会把编造内容洗成「有据」。
    grounded 字段语义不变：仍表示「每段都有据」。
    """
    valid = {b["ref"] for b in blocks}
    cited_counts: dict[str, int] = {}
    uncited = 0
    invalid: list[str] = []
    total = 0
    for sec in article.get("sections", []):
        for p in sec.get("paragraphs", []):
            text = p.get("text", "")
            if not text or text.startswith("（素材不足"):
                continue
            total += 1
            cites = p.get("cites", [])
            if not cites and not is_expressive_paragraph(text):
                # 互动句计入总段数但不计入通识段，否则结尾一句「评论区聊聊」
                # 会把整篇判成通识成稿，「全部段落有据」跟着失真
                uncited += 1
            for c in cites:
                if c in valid:
                    cited_counts[c] = cited_counts.get(c, 0) + 1
                elif c not in invalid:
                    invalid.append(c)
    used = [b for b in blocks if b["ref"] in cited_counts]
    # 通识段落 = 无引用的非占位段落。无论检索预判是什么，只要有就按通识展示。
    general = uncited
    final_mode = MODE_GENERAL if general else MODE_GROUNDED
    return {
        "cited": used,
        "uncitedParagraphs": uncited,
        "invalidCites": invalid,
        "paragraphCount": total,
        "grounded": total > 0 and uncited == 0 and not invalid,
        "mode": final_mode,
        "generalParagraphs": general,
        "retrievalMode": mode,
    }


def review_article(article: dict, rules: list[dict]) -> dict:
    """把成稿正文交给规则引擎做发前检查（校验是项目的一个功能，不是主线）。"""
    parts = [article.get("title", ""), article.get("lead", "")]
    for sec in article.get("sections", []):
        if sec.get("heading"):
            parts.append(sec["heading"])
        for p in sec.get("paragraphs", []):
            if p.get("text"):
                parts.append(p["text"])
    body = "\n".join(x for x in parts if x)
    if not body:
        return {"counts": {"total": 0, "error": 0, "warn": 0, "info": 0}, "findings": []}
    # 用 archive 模式：公众号文章不是投稿件，SUB-* 投稿格式规则（标题格式 /
    # 英文标注 / 内容分类勾选）不适用，跳过；只保留 NAME/PUNCT 等内容规范。
    findings = checker.run(body, rules, mode="archive")
    counts = {"total": len(findings), "error": 0, "warn": 0, "info": 0}
    for f in findings:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1
    out = [{
        "ruleId": f["rule_id"], "line": f["line"], "severity": f["severity"],
        "message": f["message"], "suggestion": f.get("suggestion", ""),
    } for f in findings[:30]]
    return {"counts": counts, "findings": out}


def _lead_is_redundant(lead: str, article: dict) -> bool:
    """导语与正文首段重复时不再单独输出。

    模型常把 lead 写成第一段的翻版：小红书尤其明显（开场钩子既是 lead 也是首段），
    直接拼接会出现同一句话连着出现两遍。
    """
    if not lead.strip():
        return True
    first = ""
    for sec in article.get("sections") or []:
        for para in sec.get("paragraphs") or []:
            text = (para.get("text") or "").strip()
            if text:
                first = text
                break
        if first:
            break
    if not first:
        return False
    a, b = lead.strip(), first
    return a == b or a in b or b in a


def article_to_markdown(article: dict) -> str:
    """结构化草稿 → 可直接复制到公众号后台的 Markdown。"""
    lines: list[str] = []
    if article.get("title"):
        lines.append(f"# {article['title']}\n")
    if not _lead_is_redundant(str(article.get("lead") or ""), article):
        lines.append(f"{article['lead']}\n")
    for sec in article.get("sections", []):
        if sec.get("heading"):
            lines.append(f"## {sec['heading']}\n")
        for p in sec.get("paragraphs", []):
            if p.get("text"):
                cites = " ".join(f"[{c}]" for c in p.get("cites", []))
                lines.append(p["text"] + (f" {cites}" if cites else "") + "\n")
    if article.get("imageSuggestions"):
        lines.append("---\n### 配图建议\n")
        for im in article["imageSuggestions"]:
            lines.append(f"- {im.get('after', '')}：{im.get('description', '')}")
    return "\n".join(lines).strip() + "\n"


def article_to_plain(article: dict) -> str:
    """结构化草稿 → 小红书纯文本：标题 + 短段正文 + 话题标签。

    不带 Markdown 标题符号、不带引用编号，复制过去就是发布态；配图建议不混进正文，
    由前端单独展示（笔记里贴的是图，不是文字说明）。
    """
    blocks: list[str] = []
    if article.get("title"):
        blocks.append(article["title"].strip())
    if not _lead_is_redundant(str(article.get("lead") or ""), article):
        blocks.append(str(article["lead"]).strip())
    for sec in article.get("sections", []):
        # 小红书不断小标题；万一模型写了 heading，也并入正文避免出现「## 」符号
        if sec.get("heading"):
            blocks.append(sec["heading"].strip())
        for p in sec.get("paragraphs", []):
            text = (p.get("text") or "").strip()
            if text:
                blocks.append(text)
    body = "\n\n".join(blocks)
    tags = " ".join(article.get("tags") or [])
    return (body + ("\n\n" + tags if tags else "")).strip() + "\n"


async def _call_model_json(
    cfg: deepseek.Settings,
    system_prompt: str,
    user_prompt: str,
    client: httpx.AsyncClient | None,
) -> dict:
    """一次 JSON 模式成稿调用；失败统一转 DeepSeekUnavailable。"""
    url = f"{cfg.deepseek_base_url.rstrip('/')}/chat/completions"
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=120)
    try:
        response = await http.post(
            url,
            headers={"Authorization": f"Bearer {cfg.deepseek_api_key}", "Content-Type": "application/json"},
            json={
                "model": cfg.deepseek_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.3,
                "stream": False,
                "response_format": {"type": "json_object"},
            },
        )
        response.raise_for_status()
        data = response.json()
        content = data["choices"][0]["message"].get("content") or ""
        return parse_article(content)
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise deepseek.DeepSeekUnavailable(f"文章生成调用失败：{exc}") from exc
    finally:
        if owns_client:
            await http.aclose()


def attach_figures(article: dict) -> list[dict]:
    """从往期推文的真实照片里给每节配图；索引没建就当没有，不影响出稿。"""
    try:
        return figures.recommend(article.get("sections") or [])
    except figures.FigureIndexMissing:
        return []


def figures_to_markdown(figs: list[dict]) -> str:
    """导出 Markdown 只给配图位置与图注，不嵌真实图片链接。

    编辑拿这份稿子去公众号后台排版时，本来就该换成现场图/官方图；
    嵌本地 /api/figure 链接反而会贴出一个别人打不开的地址。
    """
    if not figs:
        return ""
    lines = ["---\n### 配图占位（图注来自往期推文配图，请按此替换成实拍图）\n"]
    for f in figs:
        warn = "（关联度一般，需人工确认）" if f.get("weak") else ""
        lines.append(
            f"- 第{f['sectionIndex'] + 1}节「{f['sectionHeading']}」："
            f"〔配图占位：{f['caption']}〕{warn}"
            f"　参考来源：《{f['sourceTitle']}》{f['sourcePublished']}"
        )
    return "\n".join(lines) + "\n"


async def _stream_model_raw(
    cfg: deepseek.Settings,
    system_prompt: str,
    user_prompt: str,
    client: httpx.AsyncClient | None,
) -> AsyncIterator[str]:
    """流式调用，按 DeepSeek 的 SSE 逐段吐原始文本（JSON 片段）。

    保留 JSON 模式：结构化输出的可靠性比"好看的流"重要，前端另做增量解析。
    """
    url = f"{cfg.deepseek_base_url.rstrip('/')}/chat/completions"
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=180)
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
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.3,
                "stream": True,
                "response_format": {"type": "json_object"},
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
                    # 心跳/注释行，跳过即可，不中断整篇
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                text = (choices[0].get("delta") or {}).get("content")
                if text:
                    yield text
    except httpx.HTTPError as exc:
        raise deepseek.DeepSeekUnavailable(f"文章生成调用失败：{exc}") from exc
    finally:
        if owns_client:
            await http.aclose()


# 纯数字 + 「字」：最容易漏的写法是「…推文52字」「52字」这种直接缀在句尾的形式。
# 但仍要排除「52 字数」「2025 年」「第三个字」这类非字数语境。
_WORD_NUM_RE = re.compile(r"(?<![\dA-Za-z])(\d{1,4})\s*(?:个)?字(?![数体样])")
# 显式请求词 + 数字：如「用 100 个字写」「控制在 300 字以内」「压缩到 80 字」
_WORD_VERB_RE = re.compile(
    r"(?:用|按|控制在|限制在|限定在|限制|限定|精简到|精简|压缩到|压缩|缩到|缩成|写到|写成|写)\s*(?:在|到|成)?\s*(\d{1,4})\s*(?:个)?字"
)
# 「100 字左右 / 以内」这类量词
_WORD_RANGE_RE = re.compile(r"(\d{1,4})\s*(?:个)?字\s*(?:以内|内|左右|上下)")
# 合理篇幅区间：少于 20 字不像是成稿要求，多于 2000 字不截断（视为普通文本）
_MIN_WORDS = 20
_MAX_WORDS = 2000


def requested_word_limit(text: str) -> int | None:
    """从选题/改稿指令里识别用户明确的字数要求，如「用 100 个字写」「推文52字」「300字以内」。"""
    if not text:
        return None
    for pattern in (_WORD_VERB_RE, _WORD_RANGE_RE, _WORD_NUM_RE):
        for m in pattern.finditer(text):
            raw = next((g for g in m.groups() if g), None)
            if not raw:
                continue
            n = int(raw)
            if _MIN_WORDS <= n <= _MAX_WORDS:
                return n
    return None


def _word_count(article: dict) -> int:
    """正文字数（不含标题/导语/小标题/配图建议）。"""
    total = 0
    for sec in article.get("sections") or []:
        for para in sec.get("paragraphs") or []:
            total += len((para.get("text") or "").strip())
    return total


def _truncate_at_boundary(text: str, budget: int) -> str:
    """按句子边界截断到 budget 字以内：优先句末标点，其次逗号，实在没有才硬切。"""
    if len(text) <= budget:
        return text
    head = text[:budget]
    for marks in ("。！？；!?;", "，、,", " "):
        cut = max(head.rfind(m) for m in marks)
        if cut >= budget * 0.5:
            return head[: cut + 1].rstrip()
    return head.rstrip()


def _fit_word_limit(article: dict, limit: int) -> dict:
    """成稿超字数时确定性收口：先掐整段，仍超再按句边界截断最后一段。

    模型对「用 100 字写」这类要求只是软遵从，实测经常写成几百字；
    像 _cap_paragraphs 一样在成稿后做一次确定性兜底，保证不超太多。
    允许留 20% 余量（100 字 → 最多 120 字）。
    cites 跟着段落走，截断只动尾句，不新增引用。
    """
    budget = int(limit * 1.2)
    if _word_count(article) <= budget:
        return article

    # 把段落摊平按顺序保留，超出预算的整段先丢掉（从后往前丢最长的尾巴）
    paras: list[dict] = [
        {"text": (p.get("text") or "").strip(), "cites": list(p.get("cites") or [])}
        for sec in article.get("sections") or []
        for p in sec.get("paragraphs") or []
        if (p.get("text") or "").strip()
    ]
    if not paras:
        return article
    kept: list[dict] = []
    used = 0
    for para in paras:
        if kept and used + len(para["text"]) > budget:
            break
        kept.append(para)
        used += len(para["text"])
    # 第一段就超预算：按句边界截断它
    if len(kept) == 1 and used > budget:
        kept[0]["text"] = _truncate_at_boundary(kept[0]["text"], budget)
    # 保留原有小节标题：只有第一个有标题的节收所有保留段，结构保持连续
    heading = next(
        (sec.get("heading", "") for sec in article.get("sections") or [] if sec.get("heading")),
        "",
    )
    article["sections"] = [{"heading": heading, "paragraphs": kept}]
    return article


def _prepare(
    topic: str,
    rules: list[dict],
    style: str,
    settings: deepseek.Settings | None = None,
    platform: str = styles.DEFAULT_PLATFORM,
    word_limit: int | None = None,
    search_query: str | None = None,
    outline: dict | None = None,
    extra_instructions: str = "",
) -> dict:
    """两条路径（一次性 / 流式）共用的准备：定平台与文体、检索素材、拼两份提示。

    search_query：按指定关键词重检索（默认用选题全句）。
    outline：确认过的大纲——按每节小标题分别检索素材，改过的那节才能拿到对应素材。
    extra_instructions：调用方追加的写作参考（如 skill 的对标写法块），附在系统提示末尾。
    """
    cfg = settings or deepseek.get_settings()
    if not cfg.configured:
        raise deepseek.DeepSeekNotConfigured("未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")

    plat = styles.resolve_platform(platform)
    spec = styles.resolve_style(style, topic, plat["id"])
    if outline:
        blocks, rule_items, meta = gather_outline_material(outline, rules)
    else:
        blocks, rule_items, meta = gather_material(search_query or topic, rules)
    # 素材命中太少时走「通识兜底」：仍能出完整文章，但无据段落要被前端标出来。
    # 只用命中数量判模式不可靠：噪音词也能召回一堆弱相关块（如「元旦」命中有「活动」的旧文）。
    # 真正决定是否冒充有据的是成稿后「每段有无引用」，故模式在 _assemble 里按引用结果最终判定；
    # 这里只先记命中数，供 SSE meta 事件展示检索规模。
    mode = MODE_GROUNDED if len(blocks) >= MIN_GROUNDED_BLOCKS else MODE_GENERAL
    meta["style"] = spec["id"]
    meta["platform"] = plat["id"]
    meta["mode"] = mode
    meta["sourceCount"] = len(blocks)
    context = build_context(blocks, rule_items)
    subject = "小红书笔记" if plat["id"] == "xhs" else "公众号文章"
    # 字数要求：请求里显式给的优先（对话页字数输入框），否则从选题文案里解析（「用 100 字写」）
    word_limit = word_limit or requested_word_limit(topic)
    word_note = (
        f"\n【用户字数要求】用户明确要求控制字数：全文正文控制在 {word_limit} 字左右（不得超过 {int(word_limit * 1.2)} 字），此要求优先于上面的篇幅说明。\n"
        if word_limit
        else ""
    )
    return {
        "cfg": cfg,
        "spec": spec,
        "platform": {"id": plat["id"], "name": plat["name"]},
        "blocks": blocks,
        "rule_items": rule_items,
        "meta": meta,
        "mode": mode,
        "user_prompt": f"请围绕选题写{subject}草稿。\n选题：{topic}\n\n{context}",
        "system_prompt": (
            f"{compose_system_prompt(plat['id'])}\n\n"
            f"{_title_hints(rules)}{styles.style_block(spec)}"
            + (f"\n{style_profile.prompt_block(plat['id'])}\n" if style_profile.prompt_block(plat["id"]) else "")
            + word_note
            + (f"\n{extra_instructions}\n" if extra_instructions else "")
        ),
        "word_limit": word_limit,
    }


def _cap_paragraphs(article: dict, limit: int) -> dict:
    """小红书段落超限时，反复把最短的段并入相邻较短的一段，直到达标。

    段数是模型最不敏感的约束：提示词里写了「4–8 段」，实测仍会写 11–15 段。
    与其在提示词上加码（边际递减），不如在成稿后确定性收口——合并只做拼接，
    不改措辞，cites 取并集，出处仍然对得上。
    """
    paras: list[dict] = []
    for sec in article.get("sections") or []:
        for para in sec.get("paragraphs") or []:
            text = (para.get("text") or "").strip()
            if text:
                paras.append({"text": text, "cites": list(para.get("cites") or [])})
    if len(paras) <= limit:
        return article

    while len(paras) > limit:
        # 最短的段最可能只是半句话，优先并掉它
        idx = min(range(len(paras)), key=lambda i: len(paras[i]["text"]))
        if idx == 0:
            target = 1
        elif idx == len(paras) - 1:
            target = idx - 1
        else:
            left = len(paras[idx - 1]["text"])
            right = len(paras[idx + 1]["text"])
            target = idx - 1 if left <= right else idx + 1
        a, b = (idx, target) if idx < target else (target, idx)
        paras[a] = {
            "text": paras[a]["text"] + paras[b]["text"],
            "cites": list(dict.fromkeys(paras[a]["cites"] + paras[b]["cites"]))[:8],
        }
        del paras[b]

    heading = next(
        (sec.get("heading", "") for sec in article.get("sections") or [] if sec.get("heading")),
        "",
    )
    article["sections"] = [{"heading": heading, "paragraphs": paras}]
    return article


def _assemble(
    topic: str,
    article: dict,
    ctx: dict,
    rules: list[dict],
    style: str,
) -> dict:
    """模型写完之后的所有确定性收尾：引用核对、发前检查、配图、导出格式。"""
    is_xhs = ctx["platform"]["id"] == "xhs"
    word_limit = ctx.get("word_limit")
    if word_limit:
        article = _fit_word_limit(article, word_limit)
    if is_xhs:
        # 先收口段落与标签，再统计引用、分配配图：否则下发的 paragraphCount
        # 还是合并前的段数，和正文对不上。
        article = _cap_paragraphs(article, xhs_account.max_paragraphs())
        # 模型漏带固定标签是常见情况，成稿后统一补齐，保证每篇都带账号识别标签
        article["tags"] = xhs_account.ensure_tags(list(article.get("tags") or []))
    cites = check_citations(article, ctx["blocks"], ctx.get("mode", MODE_GROUNDED))
    review = review_article(article, rules)
    figs = attach_figures(article)
    # meta.mode 反映的是检索预判；citations.mode 才是最终口径，二者可能不同
    # （命中弱相关素材时预判 grounded、成稿后出现通识段 → 最终 general）。
    final_meta = dict(ctx["meta"])
    final_meta["mode"] = cites["mode"]
    final_meta["retrievalMode"] = ctx.get("mode", MODE_GROUNDED)
    return {
        "topic": topic,
        "article": article,
        "markdown": article_to_markdown(article) + figures_to_markdown(figs),
        # 小红书不排公众号版式，html 留空；正文用 plain 直接粘贴
        "html": "" if is_xhs else export_html.article_to_html(article, figs),
        "plain": article_to_plain(article) if is_xhs else "",
        "platform": ctx["platform"],
        "sources": ctx["blocks"],
        "rules": ctx["rule_items"],
        "meta": final_meta,
        "citations": cites,
        "review": review,
        "style": styles.style_meta(ctx["spec"], style),
        "figures": figs,
        "model": ctx["cfg"].deepseek_model,
    }


async def _call_model_text(
    cfg: deepseek.Settings,
    system_prompt: str,
    user_prompt: str,
    client: httpx.AsyncClient | None = None,
) -> str:
    """一次纯文本调用（非 JSON），用于账号文风画像这类短总结；失败统一转 DeepSeekUnavailable。"""
    url = f"{cfg.deepseek_base_url.rstrip('/')}/chat/completions"
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=120)
    try:
        response = await http.post(
            url,
            headers={"Authorization": f"Bearer {cfg.deepseek_api_key}", "Content-Type": "application/json"},
            json={
                "model": cfg.deepseek_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.3,
                "stream": False,
            },
        )
        response.raise_for_status()
        data = response.json()
        return (data["choices"][0]["message"].get("content") or "").strip()
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise deepseek.DeepSeekUnavailable(f"文风总结调用失败：{exc}") from exc
    finally:
        if owns_client:
            await http.aclose()


async def compose_article(
    topic: str,
    rules: list[dict],
    settings: deepseek.Settings | None = None,
    client: httpx.AsyncClient | None = None,
    style: str = "auto",
    platform: str = styles.DEFAULT_PLATFORM,
    word_limit: int | None = None,
    extra_instructions: str = "",
) -> dict:
    """主流程：定平台与文体 → 检索 → 成稿 → 校验出处与规范。返回可直接下发前端的结构。"""
    ctx = _prepare(
        topic, rules, style, settings, platform, word_limit,
        extra_instructions=extra_instructions,
    )
    article = await _call_model_json(ctx["cfg"], ctx["system_prompt"], ctx["user_prompt"], client)
    return _assemble(topic, article, ctx, rules, style)


async def compose_article_stream(
    topic: str,
    rules: list[dict],
    settings: deepseek.Settings | None = None,
    client: httpx.AsyncClient | None = None,
    style: str = "auto",
    platform: str = styles.DEFAULT_PLATFORM,
    word_limit: int | None = None,
) -> AsyncIterator[dict]:
    """流式成稿：先吐模型原始增量，收尾时再给完整结果。

    事件：`meta`（平台 + 文体）→ 若干 `delta`（JSON 片段）→ `done`（完整结果，同 /api/compose）。
    检索与提示准备发生在第一个事件之前，所以首帧前会有一两秒静默。
    """
    ctx = _prepare(topic, rules, style, settings, platform, word_limit)
    yield {
        "type": "meta",
        "style": styles.style_meta(ctx["spec"], style),
        "platform": ctx["platform"],
        "mode": ctx.get("mode", MODE_GROUNDED),
    }

    buf: list[str] = []
    async for delta in _stream_model_raw(ctx["cfg"], ctx["system_prompt"], ctx["user_prompt"], client):
        buf.append(delta)
        yield {"type": "delta", "text": delta}

    raw = "".join(buf)
    article = parse_article(raw)
    if not article.get("sections"):
        # 流被截断或模型跑飞：宁可报错让用户重试，也不要下发一篇空稿
        raise deepseek.DeepSeekUnavailable("模型返回内容不完整，请重试")
    yield {"type": "done", "result": _assemble(topic, article, ctx, rules, style)}


async def revise_article(
    topic: str,
    article: dict,
    instruction: str,
    blocks: list[dict],
    rule_items: list[dict],
    rules: list[dict],
    settings: deepseek.Settings | None = None,
    client: httpx.AsyncClient | None = None,
    style: str = "auto",
    platform: str = styles.DEFAULT_PLATFORM,
) -> dict:
    """在已有草稿上按指令改稿：素材编号与出处不变，只重跑引用与规范校验。

    不复用 gather_material：改稿要沿用同一批编号素材，重新检索会让正文里的
    [A3] 指到别的内容，引用核对随即失真。文体与平台也要带上——只给指令不给文体，
    模型容易把致辞改成新闻腔，或把小红书笔记改成公众号长文。
    """
    cfg = settings or deepseek.get_settings()
    if not cfg.configured:
        raise deepseek.DeepSeekNotConfigured("未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")

    plat = styles.resolve_platform(platform)
    spec = styles.resolve_style(style, topic or str(article.get("title", "")), plat["id"])
    context = build_context(blocks, rule_items)
    user_prompt = (
        f"【修改指令】{instruction}\n\n"
        f"【当前草稿】\n{json.dumps(article, ensure_ascii=False, indent=2)}\n\n"
        f"{context}"
    )
    revise_limit = requested_word_limit(instruction)
    system_prompt = (
        f"{revise_system_prompt(plat['id'])}\n\n"
        f"{_title_hints(rules)}{styles.style_block(spec)}"
        + (f"\n{style_profile.prompt_block(plat['id'])}\n" if style_profile.prompt_block(plat["id"]) else "")
        + (
            f"\n【用户字数要求】用户明确要求把正文压缩到 {revise_limit} 字左右（不得超过 {int(revise_limit * 1.2)} 字），优先于原稿篇幅。\n"
            if revise_limit
            else ""
        )
    )

    revised = await _call_model_json(cfg, system_prompt, user_prompt, client)
    # 模型偶发返回空结构：保留原稿，不要拿空白覆盖用户已认可的版本
    if not revised.get("sections"):
        revised = {**article, "sections": article.get("sections", [])}
    # 小红书改稿容易漏 tags：模型没给就沿用原稿，别把标签改没了
    if plat["id"] == "xhs":
        revised["tags"] = xhs_account.ensure_tags(
            list(revised.get("tags") or article.get("tags") or [])
        )
        revised = _cap_paragraphs(revised, xhs_account.max_paragraphs())
        revised = _cap_paragraphs(revised, xhs_account.max_paragraphs())

    if revise_limit:
        revised = _fit_word_limit(revised, revise_limit)
    retrieval_mode = MODE_GROUNDED if len(blocks) >= MIN_GROUNDED_BLOCKS else MODE_GENERAL
    cites = check_citations(revised, blocks, retrieval_mode)
    review = review_article(revised, rules)
    figs = attach_figures(revised)
    is_xhs = plat["id"] == "xhs"
    return {
        "topic": topic,
        "instruction": instruction,
        "article": revised,
        "markdown": article_to_markdown(revised) + figures_to_markdown(figs),
        "html": "" if is_xhs else export_html.article_to_html(revised, figs),
        "plain": article_to_plain(revised) if is_xhs else "",
        "platform": {"id": plat["id"], "name": plat["name"]},
        "sources": blocks,
        "rules": rule_items,
        "meta": {
            "terms": [], "scanned": 0, "revised": True,
            "mode": cites["mode"], "retrievalMode": retrieval_mode,
            "platform": plat["id"],
        },
        "citations": cites,
        "review": review,
        "style": styles.style_meta(spec, style),
        "figures": figs,
        "model": cfg.deepseek_model,
    }


# ---------- 成稿后只重写某一节（其余小节原样保留） ----------

_SECTION_SYSTEM = """【本次任务：只重写文章中的一节】
用户只要求重写其中一节，其余小节保持原样。
只输出被重写的那一节，不要输出其他小节，不要输出文章标题与导语。
输出 JSON（只含 1 个小节，heading 必须与给定小标题逐字一致）：
{
  "sections": [
    {"heading": "原小标题", "paragraphs": [{"text": "正文段落", "cites": ["A1"]}]}
  ]
}
要求：
- 正文只围绕这一节的小标题与修改要求展开，不要串到其他小节的主题，也不要重复其他小节的内容；
- 优先引用【本节相关素材】里给出的编号，不要编造素材外的数字与人名；
- 每个承载事实的段落都要标注素材编号，互动/情绪句除外。"""


def _merge_search_blocks(blocks: list[dict], query: str, limit: int = 10) -> list[dict]:
    """按新查询补检索素材并并入已有编号素材：已存在的不重复编号，新条目接在末尾继续编号。

    只重写某一节时（例如把第 3 节小标题从科研改成「学生生源」后再重写），
    原素材里没有该主题的内容，需要按这一节的标题/要求补检索；新素材用新编号，
    原有编号保持不变，以免正文里的旧引用指错。
    """
    merged = [*blocks]
    existing = {(b.get("file"), b.get("line")) for b in merged}
    nums: list[int] = []
    for b in merged:
        m = re.match(r"A(\d+)$", str(b.get("ref") or ""))
        if m:
            nums.append(int(m.group(1)))
    next_num = max(nums, default=0) + 1
    added = 0
    for r in _dedup_search(query, limit):
        if added >= limit:
            break
        file_txt = r["file"] + ".txt"
        key = (file_txt, r["line"])
        if key in existing:
            continue
        existing.add(key)
        is_wx = r["file"].endswith("_WX")
        merged.append({
            "ref": f"A{next_num}",
            "kind": "wechat" if is_wx else "archive",
            "text": r.get("text") or r.get("excerpt") or "",
            "file": file_txt,
            "line": r["line"],
        })
        next_num += 1
        added += 1
    return merged


async def revise_section(
    topic: str,
    article: dict,
    section_index: int,
    instruction: str,
    blocks: list[dict],
    rule_items: list[dict],
    rules: list[dict],
    settings: deepseek.Settings | None = None,
    client: httpx.AsyncClient | None = None,
    style: str = "auto",
    platform: str = styles.DEFAULT_PLATFORM,
) -> dict:
    """成稿后只重写某一节：其余小节、标题、导语原样保留，只替换目标小节。

    与 revise_article 的区别：
    - 只让模型输出这一节，替换后其他小节逐字不变（避免整篇改稿时模型顺带改别处）；
    - 按这一节的小标题 + 修改要求补检一次素材（新节换了主题也能拿到对应素材），
      新素材继续用 A# 编号接在已有编号后，旧引用不失效；
    - 目标小节小标题保持不变（改小标题由用户在大纲阶段做；这里只重写正文）。
    """
    cfg = settings or deepseek.get_settings()
    if not cfg.configured:
        raise deepseek.DeepSeekNotConfigured("未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")

    sections = list(article.get("sections") or [])
    if not (0 <= section_index < len(sections)):
        raise ValueError(f"小节序号超出范围：{section_index}")
    target = sections[section_index]
    heading = str(target.get("heading") or "").strip()

    plat = styles.resolve_platform(platform)
    spec = styles.resolve_style(style, topic or str(article.get("title", "")), plat["id"])
    query = " ".join(x for x in (heading, instruction) if x).strip() or topic
    merged_blocks = _merge_search_blocks(blocks, query, limit=10)
    context = build_context(merged_blocks, rule_items)

    system_prompt = (
        f"{revise_system_prompt(plat['id'])}\n\n"
        f"{_SECTION_SYSTEM}\n\n"
        f"{_title_hints(rules)}{styles.style_block(spec)}"
        + (f"\n{style_profile.prompt_block(plat['id'])}\n" if style_profile.prompt_block(plat["id"]) else "")
    )
    others = "\n".join(
        f"- 第 {i + 1} 节：{s.get('heading') or '（无小标题）'}"
        for i, s in enumerate(sections)
        if i != section_index
    )
    user_prompt = (
        f"【修改指令】{instruction}\n\n"
        f"【要重写的小节】第 {section_index + 1} 节：{heading or '（无小标题）'}\n"
        f"【这一节的当前内容】\n{json.dumps(target, ensure_ascii=False)}\n\n"
        f"【其他小节（不要重写、不要重复其内容）】\n{others or '无'}\n\n"
        f"{context}"
    )

    parsed = await _call_model_json(cfg, system_prompt, user_prompt, client)
    candidates = [sec for sec in (parsed.get("sections") or []) if sec.get("paragraphs")]
    if candidates:
        new_section = {"heading": heading, "paragraphs": list(candidates[0]["paragraphs"])}
    else:
        # 模型没给出有效内容：保留原小节，不要拿空白覆盖
        new_section = target
    revised = {
        **article,
        "sections": [*sections[:section_index], new_section, *sections[section_index + 1:]],
    }

    is_xhs = plat["id"] == "xhs"
    if is_xhs:
        revised["tags"] = xhs_account.ensure_tags(
            list(revised.get("tags") or article.get("tags") or [])
        )
        revised = _cap_paragraphs(revised, xhs_account.max_paragraphs())

    retrieval_mode = MODE_GROUNDED if len(merged_blocks) >= MIN_GROUNDED_BLOCKS else MODE_GENERAL
    cites = check_citations(revised, merged_blocks, retrieval_mode)
    review = review_article(revised, rules)
    figs = attach_figures(revised)
    return {
        "topic": topic,
        "instruction": instruction,
        "article": revised,
        "markdown": article_to_markdown(revised) + figures_to_markdown(figs),
        "html": "" if is_xhs else export_html.article_to_html(revised, figs),
        "plain": article_to_plain(revised) if is_xhs else "",
        "platform": {"id": plat["id"], "name": plat["name"]},
        "sources": merged_blocks,
        "rules": rule_items,
        "meta": {
            "terms": [], "scanned": 0, "revised": True, "revisedSection": section_index,
            "mode": cites["mode"], "retrievalMode": retrieval_mode,
            "platform": plat["id"],
        },
        "citations": cites,
        "review": review,
        "style": styles.style_meta(spec, style),
        "figures": figs,
        "model": cfg.deepseek_model,
    }


# ---------- 规划 + 按大纲成稿（预览版，开关开启时才走） ----------

_PLAN_SYSTEM = """你是公众号/小红书内容策划。根据选题与检索到的素材，先给出一份文章大纲，
只输出 JSON，不要 markdown 代码块，不要写正文。

{
  "title": "文章标题",
  "lead": "导语要点，一两句",
  "sections": [
    {"heading": "小标题（小红书留空）", "points": ["这一节要讲清的事实/要点，2-4 条"], "src": ["A1"]}
  ]
}

要求：
- 小节 3–5 个（小红书可不分节，给 1 节即可），每节要点必须能落到素材编号上；
- 标题、要点不要杜撰素材里没有的数字与人名；
- 用户给的字数要求优先，大纲的详略按字数来定。"""

_PLAN_JSON = """【输出结构】大纲 JSON（只给框架，不写正文）
{
  "title": "文章标题",
  "lead": "导语要点，一两句",
  "sections": [
    {"heading": "小标题", "points": ["事实或要点 1", "要点 2"], "src": ["A1"]}
  ]
}"""


def outline_search_terms(outline: dict, limit: int = 8) -> list[str]:
    """从（确认后的）大纲提取重新检索用的关键词：标题 + 各节小标题拼接后分词。

    用户改了大纲标题/小标题后，素材库也要按新主题重检索——否则成稿素材还是旧选题的。
    只取标题与小标题，不取旧 points（改了标题之后 points 已经对不上）。
    """
    parts = [str(outline.get("title") or "")]
    for sec in outline.get("sections") or []:
        parts.append(str(sec.get("heading") or ""))
    text = " ".join(p for p in parts if p.strip())
    if not text.strip():
        return []
    return deepseek._terms(text, limit=limit)


def outline_prompt_block(
    outline: dict,
    include_points: bool = False,
    section_refs: list[list[str]] | None = None,
) -> str:
    """把大纲写成附加到成稿 user_prompt 的「按此大纲写」段落。

    确认环节里大纲卡片只保留骨架（标题 + 各节小标题），默认 include_points=False：
    - 标题、各节小标题、顺序是硬约束（用户确认过的就是最终结构）；
    - 不把旧的 lead/points 拼进来——用户可能改过标题却没改要点，拼进来会自相矛盾，
      而且小节正文本来就该由模型按新素材展开。
    """
    lines = ["【已定大纲】严格按下面的标题与小节写正文，保持小节标题与顺序（不要改名、不要增删节），每节展开成段落并标注引用来源："]
    if outline.get("title"):
        lines.append(f"标题：{outline['title']}")
    if include_points and outline.get("lead"):
        lines.append(f"导语要点：{outline['lead']}")
    for i, sec in enumerate(outline.get("sections") or [], 1):
        heading = sec.get("heading") or f"第 {i} 节"
        if include_points:
            points = "；".join(str(p) for p in (sec.get("points") or []))
            src = "、".join(str(s) for s in (sec.get("src") or []))
            tail = f"（素材：{src}）" if src else ""
            lines.append(f"{i}. {heading}：{points}{tail}")
        else:
            refs = section_refs[i - 1] if section_refs and i - 1 < len(section_refs) else []
            tail = f"（本节优先用素材：{'、'.join(refs)}）" if refs else ""
            lines.append(f"{i}. {heading}{tail}")
    if include_points:
        lines.append("标题与各节小标题必须与上面逐字一致；正文内容以【素材库】为准，不要编造素材外的数字与人名。")
    else:
        lines.append(
            "标题与各节小标题必须与上面逐字一致。每节正文只写该节小标题的主题，不要串到其他小节；"
            "某节小标题被单独改成新主题时（例如第 3 节改成「学生生源」），这一节就围绕该主题、用该主题素材写，"
            "其余小节保持各自原主题，不要因此改动其他小节或整份大纲。"
        )
        lines.append(
            "每节标注的「本节优先用素材」是该节最相关的素材，请优先引用；正文内容以【素材库】为准，不要编造素材外的数字与人名。"
        )
    return "\n".join(lines)


def plan_prompts(ctx: dict, topic: str = "") -> tuple[str, str]:
    """规划阶段的两份提示：系统提示（大纲结构）+ 用户提示（选题 + 素材 + 风格/字数）。"""
    topic = topic or str(ctx.get("topic") or "")
    system_prompt = _PLAN_SYSTEM
    if ctx.get("platform", {}).get("id") == "xhs":
        system_prompt = system_prompt.replace(
            '{"heading": "小标题（小红书留空）", "points": ["这一节要讲清的事实/要点，2-4 条"], "src": ["A1"]}',
            '{"heading": "", "points": ["这一段要讲清的事实/要点，2-4 条"], "src": ["A1"]}',
        ).replace("小节 3–5 个（小红书可不分节，给 1 节即可）", "小红书不分节：给 1 节，points 列 4–6 条")
    spec = ctx.get("spec") or {}
    style_name = spec.get("name") or "auto"
    word_limit = ctx.get("word_limit")
    word_note = f"\n用户要求字数：{word_limit} 字左右（大纲按此控制详略）。" if word_limit else ""
    subject = "小红书笔记" if ctx.get("platform", {}).get("id") == "xhs" else "公众号文章"
    context = build_context(ctx.get("blocks") or [], ctx.get("rule_items") or [])
    user_prompt = (
        f"请为下面的选题写{subject}大纲（文体：{style_name}）。{word_note}\n"
        f"选题：{topic}\n\n{context}"
    )
    return system_prompt, user_prompt


async def plan_outline(
    ctx: dict,
    client: httpx.AsyncClient | None = None,
    topic: str = "",
) -> dict:
    """调模型生成大纲（一次 JSON 调用）；返回 {title, lead, sections:[{heading,points,src}]}。"""
    system_prompt, user_prompt = plan_prompts(ctx, topic)
    url = f"{ctx['cfg'].deepseek_base_url.rstrip('/')}/chat/completions"
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=120)
    try:
        response = await http.post(
            url,
            headers={"Authorization": f"Bearer {ctx['cfg'].deepseek_api_key}", "Content-Type": "application/json"},
            json={
                "model": ctx["cfg"].deepseek_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.3,
                "stream": False,
                "response_format": {"type": "json_object"},
            },
        )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"].get("content") or ""
        data = json.loads(_strip_code_fence(content))
        if not isinstance(data, dict):
            raise ValueError("大纲不是 JSON 对象")
        sections = data.get("sections") or []
        if not sections:
            raise ValueError("大纲缺少小节")
        return {
            "title": str(data.get("title") or ""),
            "lead": str(data.get("lead") or ""),
            "sections": [
                {
                    "heading": str(s.get("heading") or ""),
                    "points": [str(p) for p in (s.get("points") or []) if str(p).strip()],
                    "src": [str(s2) for s2 in (s.get("src") or [])],
                }
                for s in sections
                if isinstance(s, dict)
            ],
        }
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise deepseek.DeepSeekUnavailable(f"大纲生成失败：{exc}") from exc
    finally:
        if owns_client:
            await http.aclose()


def normalize_outline(data: Any) -> dict:
    """把前端/模型给的大纲归一成标准结构；结构不对就抛 ValueError。

    确认后再成稿时，大纲来自前端（用户可能手动改了标题/小标题），
    这里做一次白名单式归并：只保留 title/lead/sections[{heading,points,src}]，
    多余字段丢掉，空小节剔除。
    """
    if not isinstance(data, dict):
        raise ValueError("大纲不是对象")
    sections: list[dict] = []
    for s in data.get("sections") or []:
        if not isinstance(s, dict):
            continue
        points = [str(p).strip() for p in (s.get("points") or []) if str(p).strip()]
        heading = str(s.get("heading") or "").strip()
        if not heading and not points:
            continue
        sections.append(
            {
                "heading": heading,
                "points": points,
                "src": [str(x) for x in (s.get("src") or []) if str(x).strip()],
            }
        )
    if not sections:
        raise ValueError("大纲缺少小节")
    return {
        "title": str(data.get("title") or "").strip(),
        "lead": str(data.get("lead") or "").strip(),
        "sections": sections,
    }


# 带这些词说明用户在说「改哪儿/怎么改」，属于局部修改；否则短句按「换方向」处理
_EDIT_HINTS = (
    "第", "节", "标题", "小标题", "导语", "开头", "结尾", "段落", "要点",
    "加", "删", "去掉", "保留", "换", "改", "缩短", "长一点", "短一点", "展开",
    "精简", "合并", "顺序", "字数", "语气", "称呼", "例子",
)


def is_direction_instruction(instruction: str) -> bool:
    """判断用户输入是不是「给一个新方向/主题词」（如「学生生源」）。"""
    text = (instruction or "").strip()
    if not text:
        return False
    if any(k in text for k in _EDIT_HINTS):
        return False
    return len(text) <= 20


async def revise_outline(
    ctx: dict,
    outline: dict,
    instruction: str,
    client: httpx.AsyncClient | None = None,
    topic: str = "",
) -> dict:
    """按用户要求改大纲：只输出新大纲 JSON，不写正文。

    用在「看到大纲想改」：底部输入框说「把第二节换成讲招生政策」，
    返回的新大纲会替换卡片内容，用户可继续改、直到确认成稿。
    """
    instruction = (instruction or "").strip()
    if not instruction:
        raise ValueError("修改要求为空")
    direction = is_direction_instruction(instruction)
    if direction:
        # 用户只甩了一个方向词（如「学生生源」）：先按这个方向重检索素材，
        # 否则模型只能拿旧选题的素材硬改标题，各节内容自然对不上。
        blocks, rule_items, _meta = gather_material(instruction, [])
        if blocks:
            ctx = {
                **ctx,
                "blocks": blocks,
                "rule_items": rule_items or ctx.get("rule_items") or [],
            }
    system = (
        "你是公众号/小红书内容策划。下面有一份现有大纲和用户的修改要求，"
        "只输出重写后的完整大纲 JSON，不要 markdown 代码块，不要写正文。\n"
        "【如何理解修改要求】（关键）\n"
        "- 用户可能只甩给你一个主题词（如「学生生源」）：这是要求把整份大纲**按这个方向重写**，"
        "不是只改某一句几个字。你要先领会这个词的意思，再重新拟一版围绕它的完整大纲："
        "标题、每节小标题都要与新主题一致，旧大纲里与新主题无关的小节不要照搬，按新主题重新安排小节"
        "（数量 3–5 个，按选题与字数要求定）。\n"
        "- 用户明确指出只改某处（如「第二节换成讲招生政策」「标题再短一点」）时，才只改那一处、其余保留。\n"
        "- 拿不准是「整体换方向」还是「局部小改」时：如果修改要求和现有标题/小节大多对不上，就按整体重写理解；"
        "如果只是措辞调整，就局部改。\n"
        "- 不要编造素材里没有的数字与人名；小节要点要能落到素材编号上。\n"
        + _PLAN_JSON
    )
    focus = (
        f"【新方向】用户给的是一个主题方向，请领会「{instruction}」的意思，"
        "把整份大纲按这个方向重新写一版（标题与每一节都要围绕它，旧大纲里无关的小节不要照搬）；"
        "下面的素材已经按这个新方向重新检索。\n\n"
        if direction
        else ""
    )
    user = (
        f"选题：{topic}\n\n{focus}【现有大纲】\n{json.dumps(outline, ensure_ascii=False, indent=2)}\n\n"
        f"【修改要求】{instruction}\n\n"
        f"{build_context(ctx.get('blocks') or [], ctx.get('rule_items') or [])}"
    )
    url = f"{ctx['cfg'].deepseek_base_url.rstrip('/')}/chat/completions"
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=120)
    try:
        response = await http.post(
            url,
            headers={"Authorization": f"Bearer {ctx['cfg'].deepseek_api_key}", "Content-Type": "application/json"},
            json={
                "model": ctx["cfg"].deepseek_model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "temperature": 0.3,
                "stream": False,
                "response_format": {"type": "json_object"},
            },
        )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"].get("content") or ""
        data = json.loads(_strip_code_fence(content))
        return normalize_outline(data)
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise deepseek.DeepSeekUnavailable(f"大纲修改失败：{exc}") from exc
    finally:
        if owns_client:
            await http.aclose()
