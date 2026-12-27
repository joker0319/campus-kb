"""离线演示模型（mock provider）：不联网、不调模型，按提示词结构确定性地产出可用文本。

用途：
- 没有 API Key 时也能把成稿 / Agent / 资料库查询 / 三个 skill / 评测链路整条跑通
  （前端演示、CI、新人上手），输出固定可复现。
- 只做「结构合规」的占位：正文优先摘取提示词里【素材库】的真实片段并带上对应 A# 引用，
  素材为空时给不含数字/人名/日期的泛化段落；不会假装是真实模型的写作质量。
- 结果里的 model 字段为 "mock"，对话类回答带「离线演示」字样，避免被当成真实生成。

本模块只被 `deepseek.chat / deepseek.stream_chat` 在 provider=mock 时调用；
不依赖 httpx，也不读环境变量。
"""

from __future__ import annotations

import json
import re
from typing import Any

# 素材行格式（compose.build_context）：- [A1] 正文（来源：file 第 N 行）
_MATERIAL_RE = re.compile(r"^-\s*\[(A\d+)\]\s*(.+?)（来源：.*?）\s*$", re.M)

_TITLE_SUFFIXES = (
    "的报道", "的推文", "的文章", "的笔记", "的小红书笔记", "的公众号推文",
    "公众号推文", "推文", "报道", "文章", "笔记",
)
_TITLE_PREFIXES = ("帮我", "请帮我", "请", "给我", "写一篇", "写一个", "写一段", "写", "做一篇", "出一篇", "生成一篇", "生成")

_WECHAT_HEADINGS = ("活动亮点", "现场见闻", "参与指南")


def _messages_parts(messages: list[dict[str, Any]]) -> tuple[str, str]:
    """取 system 全文与最后一条 user 文本；其余轮次不参与判断。"""
    system = ""
    last_user = ""
    for m in messages:
        if m.get("role") == "system":
            system += str(m.get("content") or "") + "\n"
        elif m.get("role") == "user":
            last_user = str(m.get("content") or "")
    return system, last_user


def _topic_of(user: str) -> str:
    m = re.search(r"选题：(.+)", user)
    if m:
        return m.group(1).strip().split("\n", 1)[0].strip()
    m = re.search(r"请围绕(.+?)(?:写|生成|起草)", user)
    if m:
        return m.group(1).strip()
    return "校园动态"


def _make_title(topic: str, limit: int = 24) -> str:
    """从选题句里剥掉指令性前后缀，得到像标题的短语。"""
    text = topic.strip().split("\n", 1)[0]
    text = re.split(r"[，,；;。!?！？]", text, maxsplit=1)[0].strip()
    for pre in _TITLE_PREFIXES:
        if text.startswith(pre):
            text = text[len(pre):].strip()
            break
    for suf in _TITLE_SUFFIXES:
        if text.endswith(suf) and len(text) > len(suf) + 2:
            text = text[: -len(suf)].strip()
            break
    text = text.strip(" ：:「」《》\"'")
    if not text:
        text = "校园动态"
    return text[:limit]


def _excerpt(text: str, limit: int = 70) -> str:
    """素材片段裁成一句完整的话：去掉截断省略号，补齐句末标点。"""
    t = text.strip().rstrip("…").strip()
    if len(t) > limit:
        cut = max(t.rfind(mark, 0, limit) for mark in ("。", "！", "？", "；", "，"))
        t = t[: cut + 1] if cut >= limit // 2 else t[:limit]
    t = t.rstrip("，、；：,;:")
    if t and t[-1] not in "。！？!?":
        t += "。"
    return t


def _materials(user: str) -> list[tuple[str, str]]:
    """从提示词的素材库行里抽 (ref, 摘录)。"""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for ref, body in _MATERIAL_RE.findall(user):
        if ref in seen:
            continue
        seen.add(ref)
        out.append((ref, _excerpt(body)))
    return out


def _make_article(system: str, user: str) -> dict[str, Any]:
    topic = _topic_of(user)
    # 只用【输出结构】判断平台：通用系统提示里也提到「小红书标题不写校名」，不能当平台信号
    is_xhs = "【输出结构】小红书笔记" in system
    mats = _materials(user)
    if is_xhs:
        title = _make_title(topic, limit=16)
        paragraphs: list[dict[str, Any]] = []
        first = f"作为香港城市大学（东莞）的学生，我最近一直在关注{title}，把看到的重点整理给你。"
        if mats:
            first_cite = [mats[0][0]]
            paragraphs.append({"text": first, "cites": first_cite})
            for ref, excerpt in mats[:5]:
                paragraphs.append({"text": excerpt, "cites": [ref]})
        else:
            paragraphs.append({"text": first, "cites": []})
            paragraphs += [
                {"text": "相关安排以学校官方渠道发布为准，想了解的同学可以多留意通知。", "cites": []},
                {"text": "如果你也在准备参与，不妨提前把时间空出来，约上朋友一起。", "cites": []},
                {"text": "有新的消息我会继续更新，也欢迎在评论区聊聊你的期待。", "cites": []},
            ]
        # 补足最低 4 段，避免段落过少显得像半成品
        while len(paragraphs) < 4:
            paragraphs.append({"text": "更多细节以官方发布为准，记得留意后续通知。", "cites": []})
        return {
            "title": title,
            "lead": f"带你快速了解{title}的重点。",
            "sections": [{"heading": "", "paragraphs": paragraphs}],
            "tags": ["#香港城市大学（东莞）", "#校园生活", "#大学生活", "#校园打卡", "#学生日常"],
            "imageSuggestions": [{"after": "第1段", "description": "校园现场照片"}],
        }

    title = _make_title(topic)
    lead = f"香港城市大学（东莞）围绕{title}整理了相关看点，以下为具体内容。"
    sections: list[dict[str, Any]] = []
    if mats:
        groups: list[list[tuple[str, str]]] = [mats[i::3] for i in range(3)]
        for heading, group in zip(_WECHAT_HEADINGS, groups):
            if not group:
                continue
            paragraphs = [{"text": excerpt, "cites": [ref]} for ref, excerpt in group]
            sections.append({"heading": heading, "paragraphs": paragraphs})
    else:
        sections = [
            {"heading": "活动亮点", "paragraphs": [
                {"text": "相关安排正在有序推进，具体信息以学校官方发布为准。", "cites": []},
                {"text": "师生可通过学校官方渠道了解最新进展，并结合自身情况参与。", "cites": []},
            ]},
            {"heading": "现场见闻", "paragraphs": [
                {"text": "围绕这一主题，学校持续做好各项服务保障，及时回应师生关切。", "cites": []},
            ]},
            {"heading": "参与指南", "paragraphs": [
                {"text": "有意参与的同学请留意官方通知，按要求提前做好准备。", "cites": []},
            ]},
        ]
    return {
        "title": title,
        "lead": lead,
        "sections": sections,
        "imageSuggestions": [{"after": s["heading"], "description": "现场照片"} for s in sections[:2]],
    }


def _make_outline(system: str, user: str) -> dict[str, Any]:
    topic = _topic_of(user)
    is_xhs = "小红书" in system and "【输出结构】小红书笔记" in system
    mats = _materials(user)
    refs = [r for r, _ in mats]

    def _src(start: int, count: int = 2) -> list[str]:
        return refs[start:start + count]

    if is_xhs:
        return {
            "title": _make_title(topic, limit=16),
            "lead": "一句钩子开头，点出这条笔记能帮读者看到什么。",
            "sections": [{
                "heading": "",
                "points": ["先给场景与现场感", "再给 2–3 个具体看点", "结尾邀请互动"],
                "src": _src(0, 3),
            }],
        }
    return {
        "title": _make_title(topic),
        "lead": "导语要点：点明主题与最值得关注的看点。",
        "sections": [
            {"heading": "活动亮点", "points": ["核心安排与看点", "参与对象与范围"], "src": _src(0)},
            {"heading": "现场见闻", "points": ["现场细节与氛围", "师生反馈"], "src": _src(2)},
            {"heading": "参与指南", "points": ["时间地点与参与方式", "注意事项"], "src": _src(4)},
        ],
    }


def _make_section_rewrite(user: str) -> dict[str, Any]:
    m = re.search(r"【要重写的小节】第\s*\d+\s*节：\s*(.+)", user)
    heading = m.group(1).strip() if m else ""
    mats = _materials(user)
    if mats:
        paragraphs = [{"text": excerpt, "cites": [ref]} for ref, excerpt in mats[:3]]
    else:
        paragraphs = [{"text": "这一节围绕给定主题展开，具体信息以学校官方发布为准。", "cites": []}]
    return {"sections": [{"heading": heading, "paragraphs": paragraphs}]}


def _extract_draft(user: str) -> dict[str, Any] | None:
    """改稿提示词里的【当前草稿】JSON，按原文返回（mock 不做改动）。"""
    m = re.search(r"【当前草稿】\s*(\{.*?\})\s*(?:\n\n|$)", user, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _make_plan(user: str) -> str:
    """内容策划（PLAN_SYSTEM）的 Markdown 选题清单。"""
    def field(name: str, default: str) -> str:
        m = re.search(rf"{name}：(.+)", user)
        return m.group(1).strip() if m else default

    node = field("节点", "校园节点")
    period = field("档期", "未指定")
    platform = field("平台", "公众号")
    focus = field("侧重方向", "无")
    m = re.search(r"选题数量：(\d+)", user)
    count = max(1, min(12, int(m.group(1)))) if m else 5

    angles = [
        ("活动报道", "现场流程与核心看点", "按时间顺序写清安排与亮点"),
        ("人物故事", "参与者的真实感受与细节", "从一位师生的视角切入"),
        ("数据盘点", "关键安排与参与规模", "用清单形式梳理要点"),
        ("互动征集", "向师生征集问题或期待", "结尾设置互动话题"),
        ("科普解读", "背景知识与常见疑问", "用问答形式解释"),
        ("服务指南", "时间、地点与参与方式", "做成一图看懂式的提示"),
    ]
    lines = [
        f"# 内容策划｜{node}｜{platform}",
        "",
        f"> 档期：{period}；侧重方向：{focus}；离线演示模型（mock）生成，仅用于验证流程。",
        "",
    ]
    for i in range(count):
        angle, point, ref = angles[i % len(angles)]
        lines += [
            f"## {i + 1}. {angle}",
            f"- 建议标题：{node}·{angle}（第 {i + 1} 条）",
            f"- 发布时机：{period if period != '未指定' else '节点前后'}",
            f"- 切入角度：{angle}",
            f"- 内容要点：{point}",
            f"- 借鉴要点：{ref}",
            "",
        ]
    lines += ["---", "说明：本内容由离线演示模型（mock）生成，仅用于验证流程。"]
    return "\n".join(lines)


def _make_judgment() -> dict[str, Any]:
    return {
        "scores": {"grounded": 4, "compliance": 4, "structure": 4, "readability": 4, "tone": 4},
        "criticalFailure": False,
        "failureTags": [],
        "reason": "离线演示评分（mock）：未调用真实评审模型。",
    }


def reply(messages: list[dict[str, Any]], *, json_mode: bool = False,
          tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """返回 OpenAI 风格的 message 字典：{"content": str, "tool_calls": []}。"""
    system, user = _messages_parts(messages)
    content: str

    if tools:
        content = (
            "（离线演示模式）资料库查询链路已连通，但当前使用 mock 模型，未调用真实模型与工具。"
            "配置 CAMPUS_AI_PROVIDER=deepseek 与 DEEPSEEK_API_KEY 后可获得真实检索回答。"
        )
        return {"content": content, "tool_calls": []}

    if "成对盲评" in system:
        content = json.dumps(
            {"winner": "tie", "reason": "离线演示盲评（mock）：未调用真实评审模型，判为平局。"},
            ensure_ascii=False,
        )
    elif "终审编辑" in system or "评审模型" in system:
        content = json.dumps(_make_judgment(), ensure_ascii=False)
    elif "只重写文章中的一节" in system:
        content = json.dumps(_make_section_rewrite(user), ensure_ascii=False)
    elif "正在修改一篇已成型草稿" in system:
        draft = _extract_draft(user) or _make_article(system, user)
        content = json.dumps(draft, ensure_ascii=False)
    elif "内容策划" in system and "选题清单" in system:
        # 必须排在「大纲」判断之前：策划系统提示里写了「不写大纲」，否则会被误判成大纲
        content = _make_plan(user)
    elif "大纲" in system:
        content = json.dumps(_make_outline(system, user), ensure_ascii=False)
    elif json_mode or "【输出结构】" in system:
        content = json.dumps(_make_article(system, user), ensure_ascii=False)
    elif "【知识库片段】" in system:
        content = (
            "（离线演示模式）根据知识库片段，相关口径以规则与档案原文为准；"
            "当前为 mock 模型，未调用真实模型生成回答。"
        )
    elif "【多Agent自由问答】" in system:
        content = (
            "（离线演示模式）当前为 mock 模型，未调用真实模型；"
            "可以问我规范、档案与选题，或让我成稿。"
        )
    else:
        content = "文风以短句、第一人称见长，语气亲切自然，段落简短，常用场景切入与互动提问。（离线演示）"
    return {"content": content, "tool_calls": []}


def stream_pieces(text: str, size: int = 24) -> list[str]:
    """把整段文本切成固定大小的流式分片（模拟 SSE 增量）。"""
    return [text[i:i + size] for i in range(0, len(text), size)]
