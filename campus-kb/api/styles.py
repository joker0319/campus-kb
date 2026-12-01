"""成稿模板：平台（公众号 / 小红书）× 文体（新闻、喜讯、致辞、笔记、速报）。

模板只约束「结构骨架 + 语气要点 + 输出格式」，不碰素材与出处规则——事实仍然只能
来自检索到的 A# 素材块，引用核对照旧。这里不放任何具体事实，避免与语料冲突。

为什么分两层而不分两个知识库：
  检索库存的是事实（规范、档案、往期推文），事实与发布平台无关；同一篇素材既能写
  公众号也能写小红书。平台差异只在输出格式、篇幅、语气和配图规格，属于提示词层，
  不该复制索引（否则构建时间与内存翻倍，还要双写保证一致）。

公众号结构取自本项目语料里的真实成稿：
  - 新闻：《全国合作大学齐聚…》导语五要素 → 分环节小节 → 意义收束
  - 喜讯：《喜讯丨港城莞41位学者入选…》来源背景 → 数字成果 → 名单 → 表态 → 榜单说明
  - 致辞：《于吉红院士…奠基仪式致辞》称呼问候 → 里程碑意义 → 回顾与优势 → 规划与致谢 → 祝愿

小红书按官方号调性设计：生活化但不「种草」，短段口语，emoji 作分隔，不喊口号。
"""

from __future__ import annotations

# ---------------------------------------------------------------- 公众号文体

WECHAT_STYLES: dict[str, dict] = {
    "news": {
        "id": "news",
        "platform": "wechat",
        "name": "新闻动态",
        "summary": "会议、活动、来访、签约、合作等事件报道",
        "titleRule": "事件主体 + 动作或成果，不加感叹号堆砌，一般不超过 22 字",
        "leadHint": "导语 100 字以内，一段说清时间、地点、主体、事件、主题或规模",
        "structure": [
            "现场与主题：主办方、出席层级、会议或活动的主题与规模",
            "关键发言：每位发言者单独一段，写明身份与核心观点，不混成一段",
            "成果与共识：达成的合作、发布的计划、形成的机制",
            "意义与展望：一段收束，落到具体方向，不空喊口号",
        ],
        "tone": "第三人称客观报道，不抒情、不用「我们」，不替受访者下判断",
        "length": "800–1200 字，3–4 节",
        "avoid": "不写成通稿套话；不虚构未在素材中出现的姓名、职务、数据",
    },
    "celebration": {
        "id": "celebration",
        "platform": "wechat",
        "name": "喜讯捷报",
        "summary": "获奖、入选、获批、立项、排名等好消息",
        "titleRule": "「喜讯丨」+ 主体 + 具体成果，尽量带数字或名次",
        "leadHint": "导语 60 字以内，直接点出最硬的数字或名次，不要铺垫",
        "structure": [
            "来源与背景：谁发布、什么榜单或赛事、第几届或哪一版",
            "本校成果：用具体数字说清入选或获奖规模、学科或领域分布",
            "明细（有名单时）：分项列出，并说明排序规则",
            "意义与表态：这件事说明什么，学校接下来会做什么",
            "背景说明：榜单口径、统计方法、主办方（有素材才写）",
        ],
        "tone": "克制，以事实和数字说话，形容词只留必要的一个",
        "length": "600–900 字，2–3 节（名单可单列一节）",
        "avoid": "不夸大成「历史性突破」「里程碑」；数字必须来自素材，不确定就不写",
    },
    "speech": {
        "id": "speech",
        "platform": "wechat",
        "name": "致辞讲稿",
        "summary": "奠基、典礼、论坛、签约等场合的致辞与讲话",
        "titleRule": "场合 + 致辞，如「在××仪式上的致辞」",
        "leadHint": "称呼与问候，如「尊敬的各位领导、各位嘉宾：大家好！」，不加长段铺垫",
        "structure": [
            "开场：说明代表谁发言，点出这个场合的意义",
            "回顾与基础：本校或本项目的历程、优势、已有成果",
            "规划与愿景：合作方向、学科布局、具体举措",
            "致谢：按层级致谢主办方、协作单位、社会各界",
        ],
        "tone": "第一人称，庄重得体；可引一句古诗文，全篇不超过一处",
        "length": "800–1200 字，3–4 个主体段",
        "avoid": "不用新闻报道的第三人称口吻；不编造出席人姓名与职务",
    },
}

# ---------------------------------------------------------------- 小红书文体

XHS_STYLES: dict[str, dict] = {
    "note": {
        "id": "note",
        "platform": "xhs",
        "name": "校园笔记",
        "summary": "活动体验、校园日常、成果分享等生活化表达",
        "titleRule": "20 字以内，口语化，可用 1 个 emoji；不用「丨」「隆重举行」这类公文标题；标题不得出现校名或校名简称",
        "leadHint": "开头 1–2 句钩子，直接给出最有画面感的场景或最硬的信息，不铺垫背景",
        "structure": [
            "钩子开头：一句话点出这件事最吸引人的地方",
            "3–5 个要点：每个要点单独一段，关键段落可用 emoji 起头，全篇 2–4 处即可，不要每段都放",
            "现场细节：可感知的场景、数字、人物原话，只能用素材里有的事实",
            "结尾互动：一句轻量引导，如「你最想参加哪个？」，不喊口号",
        ],
        "tone": "第一人称或第二人称，口语短句，像在跟同学聊天；官方号但不打官腔",
        "length": "300–600 字，正文 4–8 段，每段 1–2 句，不用小标题",
        "avoid": "不用「隆重举行」「圆满成功」等通稿套语；不堆机构全称；不夸大；不用营销腔",
    },
    "flash": {
        "id": "flash",
        "platform": "xhs",
        "name": "成果速报",
        "summary": "获奖、入选、排名、获批等好消息的快速播报",
        "titleRule": "20 字以内，直接甩数字或名次，可用 1 个 emoji；标题不得出现校名或校名简称",
        "leadHint": "一句话说清结果，不铺垫，不写「喜讯丨」",
        "structure": [
            "结果一句话：谁、取得了什么",
            "关键数字或名单：分段列出，emoji 起头，一段一组",
            "这意味着什么：一句轻解释，不展开成大道理",
            "结尾一句：克制的自豪感表达",
        ],
        "tone": "轻快、有情绪但克制，不用公文措辞",
        "length": "200–400 字，正文 3–6 段，每段 1–2 句",
        "avoid": "不写成喜报公文；数字必须来自素材，不确定就不写；不用「历史性突破」",
    },
}

# 兼容旧调用：STYLES 表示全部文体，按 id 索引。平台内的可用集合见 platform_style_ids()。
STYLES: dict[str, dict] = {**WECHAT_STYLES, **XHS_STYLES}

DEFAULT_STYLE = "news"
DEFAULT_XHS_STYLE = "note"

# ---------------------------------------------------------------- 平台定义

PLATFORMS: dict[str, dict] = {
    "wechat": {
        "id": "wechat",
        "name": "微信公众号",
        "short": "公众号",
        "styles": list(WECHAT_STYLES),
        "defaultStyle": DEFAULT_STYLE,
        "export": "markdown",
    },
    "xhs": {
        "id": "xhs",
        "name": "小红书",
        "short": "小红书",
        "styles": list(XHS_STYLES),
        "defaultStyle": DEFAULT_XHS_STYLE,
        "export": "plain",
    },
}

DEFAULT_PLATFORM = "wechat"

# keyword 命中即归入该文体；顺序即优先级（致辞最明确，先判）
_AUTO_HINTS: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "wechat": (
        (
            "speech",
            ("致辞", "讲话", "发言", "演讲", "寄语", "致辞稿", "开幕词", "闭幕词"),
        ),
        (
            "celebration",
            (
                "喜讯", "获奖", "荣获", "入选", "获批", "立项", "中标", "夺冠", "冠军",
                "一等奖", "特等奖", "金奖", "榜单", "排名", "晋升", "突破",
            ),
        ),
    ),
    "xhs": (
        (
            "flash",
            (
                "喜讯", "获奖", "荣获", "入选", "获批", "立项", "中标", "夺冠", "冠军",
                "一等奖", "特等奖", "金奖", "榜单", "排名", "晋升", "突破", "入选",
            ),
        ),
    ),
}

# 平台级输出格式：决定篇幅、段落形态、标签与配图规格，与文体骨架正交
_PLATFORM_BLOCKS: dict[str, str] = {
    "wechat": """【发布平台】微信公众号
输出格式：标题 + 导语 + 分小节正文，每节一个小标题；段落完整，可用书面语。
配图建议：按小节给出，常规横图即可。""",
    "xhs": """【发布平台】小红书
输出格式：一句抓人的标题 + 短段正文，全部小标题留空（heading 填写 ""），不要分节。
段落要求：每段 2–3 句（太短会像提纲，不成篇），关键处用 emoji 起头做分隔（全篇 2–4 处，不要每段都放）；口语化，避免书面长句与公文措辞。
篇幅硬约束：正文总段数 4–8 段、总字数 300–600 字。挑最有画面的 3–5 个点写，不要把所有环节逐条罗列；但每个点要写足——补场景、动作、原话或数字，写不到 300 字说明细节不够，不要靠拉长句子或空话凑数；超过 8 段或 600 字则删减到自己达标。
【素材改写】素材多为新闻通稿，只取其中的事实（时间、地点、数字、人名职务），句式一律重写，不许照抄原句：
- 不写「X月X日，A 单位在 B 地举行 C 活动」；从画面、场景或结果切入，日期放句中或直接不写
- 禁用通稿动词：举行、召开、举办、隆重、圆满、出席、致辞；改用「办了」「开场」「上台聊了聊」「摆出来」这类说法
- 长句拆成 2–3 个短句，单句不超过 25 字
- 概括句改成具体动作：不写「设置多个体验环节」，写「二楼能拓印书票，还能自己 3D 打印」
- 全篇视角统一：标题和正文都是同一个「我」在带读者逛，不要标题第一人称、正文第三人称
【素材改写】素材多为新闻通稿，只取其中的事实（时间、地点、数字、人名职务），句式一律重写，不许照抄原句：
- 不写「X月X日，A 单位在 B 地举行 C 活动」；从画面、场景或结果切入，日期放句中或直接不写
- 禁用通稿动词：举行、召开、举办、隆重、圆满、出席、致辞；改用「办了」「开场」「上台聊了聊」「摆出来」这类说法
- 长句拆成 2–3 个短句，单句不超过 25 字
- 概括句改成具体动作：不写「设置多个体验环节」，写「二楼能拓印书票，还能自己 3D 打印」
- 全篇视角统一：标题和正文都是同一个「我」在带读者逛，不要标题第一人称、正文第三人称
标题要求：不超过 20 个字，最多 1 个 emoji，不要用「丨」式公文标题。
标题一律不写校名（含「港城莞」「港城大」等简称）——标题字数放不下全称，写简称会违反「校名首现须全称」，识别度交给固定标签。
正文第一段首次出现必须写全称「香港城市大学（东莞）」，之后可用「学校」指代。
话题标签：结尾给 7–10 个，每个以 # 开头，贴合内容，不要堆无关热词。
配图建议：首图竖版 3:4，正文配图 6–9 张，description 写清画面内容。""",
}


def platform_ids() -> list[str]:
    """可显式指定的平台 id。"""
    return list(PLATFORMS)


def resolve_platform(platform: str | None) -> dict:
    """归一平台；未知值落公众号，前端版本不一致时不打断请求。"""
    key = (platform or DEFAULT_PLATFORM).strip().lower()
    return PLATFORMS.get(key, PLATFORMS[DEFAULT_PLATFORM])


def style_ids(platform: str | None = None) -> list[str]:
    """该平台可用的文体 id；不传平台时返回全部（兼容旧调用）。"""
    if platform is None:
        return list(STYLES)
    return list(PLATFORMS[resolve_platform(platform)["id"]]["styles"])


def resolve_style(style: str | None, topic: str, platform: str | None = None) -> dict:
    """把请求里的 platform + style 归一成模板。

    显式指定优先；auto 或未知值按该平台的选题关键词判定，判不出来落该平台默认文体。
    公众号默认新闻（最通用的骨架），小红书默认笔记体。
    """
    plat = resolve_platform(platform)
    allowed = set(plat["styles"])
    key = (style or "auto").strip().lower()
    if key in allowed:
        return STYLES[key]
    # 未知值不报错：前端版本不一致时按 auto 处理，避免整个请求 422。
    # 跨平台文体（如小红书选了 speech）同样按 auto 重判，避免输出公众号骨架。
    for sid, hints in _AUTO_HINTS.get(plat["id"], ()):
        if any(h in topic for h in hints):
            return STYLES[sid]
    return STYLES[plat["defaultStyle"]]


def platform_block(spec: dict) -> str:
    """平台输出格式段；未知平台不外抛，按公众号处理。"""
    return _PLATFORM_BLOCKS.get(spec.get("platform", DEFAULT_PLATFORM), _PLATFORM_BLOCKS[DEFAULT_PLATFORM])


def style_block(spec: dict) -> str:
    """模板 → 注入 system prompt 的文体约束段。"""
    is_xhs = spec.get("platform") == "xhs"
    lines = [
        platform_block(spec),
        "",
        f"【文体】{spec['name']}——{spec['summary']}",
        f"标题要求：{spec['titleRule']}",
        f"导语要求：{spec['leadHint']}",
    ]
    if is_xhs:
        lines.append("内容要求（按此顺序组织，全部写在 sections 的段落里，heading 留空）：")
    else:
        lines.append("结构要求（sections 按此顺序组织，每节一个 heading）：")
    for i, item in enumerate(spec["structure"], 1):
        lines.append(f"  {i}. {item}")
    if not is_xhs:
        lines.append(
            "小节 heading 必须是文章自己的小标题（如「共话在地国际化」「数字里的科研实力」），"
            "不要照抄上面的结构项名称，也不要带「现场与主题：」这类分类前缀。"
        )
    lines.append(f"语气：{spec['tone']}")
    lines.append(f"篇幅：{spec['length']}")
    lines.append(f"避免：{spec['avoid']}")
    lines.append("素材支撑不足的环节写「（素材不足，待补充）」，不要为了凑结构编内容。")
    return "\n".join(lines)


def style_meta(spec: dict, requested: str | None) -> dict:
    """回给前端的文体信息：实际用了哪套、是否自动判定。"""
    plat = resolve_platform(spec.get("platform"))
    key = (requested or "auto").strip().lower()
    return {
        "id": spec["id"],
        "name": spec["name"],
        "auto": key not in set(plat["styles"]),
        "platform": plat["id"],
    }
