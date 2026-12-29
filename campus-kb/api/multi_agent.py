"""内容助手多 Agent 协作（event_driven_multi_agent）。

把原先压在单一系统提示词里的职责拆开，交给多个各管一段的 Agent：

- 理解（interpreter）：判定意图（规范/档案/校验/成稿/策划/选题/闲聊）并抽取参数；
- 风险（guardian）：输入与输出安全审查，命中即一票否决；
- 上下文（researcher）：规范检索、档案检索、档案时间线、往期选题；
- 成稿（writer）：公众号/小红书成稿、按检查结果修订、内容策划；
- 质检（checker）：发前规范检查（checker.py 规则引擎，结论不靠模型）；
- 后处理（post）：配图占位匹配；
- 回复（responder）：只复述板上证据组织答复，不自行编造事实（自由问答例外）。

调度走 agent_runtime 的事件驱动运行时：共享任务板 + 能力声明 + 事件触发后续任务，
协调器统一控制轮次、模型调用预算、安全否决与最终采纳。

对外入口：
- GET  /api/agents              注册表（每个 Agent 的职责、能力声明与生效模型）
- POST /api/agent/multi        运行一次多 Agent 协作，返回完整结果与任务板快照
- POST /api/agent/multi/stream 同样的运行，事件实时下发（SSE）
- GET  /api/runs /api/runs/{id} /api/runs/stats  运行日志与指标聚合（api/runlog.py）
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from typing import Any, AsyncIterator, Callable

import httpx

from . import agent as agent_tools
from . import artifacts, compose, deepseek, memory, pipeline, privacy, risk, runlog, skills
from . import search as corpus_search
from .agent_runtime import (
    AgentOutput,
    AgentProfile,
    BaseAgent,
    RunContext,
    Task,
    TaskBoard,
    run_event_driven,
)

RUNTIME_NAME = "event_driven_multi_agent"
DEFAULT_BUDGET = 4  # 模型调用预算（成稿 1 + 修订 1 + 自由问答 1，留余量）
DEFAULT_TOKEN_BUDGET = 0  # token 预算上限；0 表示不启用（仅按调用次数计）
DEFAULT_MAX_ROUNDS = 12  # 成稿 + 修订 + 复检 + 后处理 + 输出审查约需 9 轮，留余量
MAX_TASKS = 16
WRITER_COST = 1
DEFAULT_PLAN_COUNT = 5
DEFAULT_TASK_TIMEOUT = 90  # 单个任务最长执行秒数
DEFAULT_TASK_ATTEMPTS = 2  # 单个任务最多尝试次数（失败/超时自动重试一次）
CHAT_RAG_LIMIT = 3  # 闲聊低阈值检索最多带入的片段数
CHAT_RAG_SNIPPET_CHARS = 240  # 每段注入提示词的最大字符数

# 协调器不是业务 Agent（不接任务），但它是调度主角：也进注册表，让接口与前端看得到「谁在调度」
COORDINATOR_PROFILE = AgentProfile(
    name="coordinator",
    role="协调",
    description="事件驱动协调器：发布任务、控制轮次与模型/token 预算、安全一票否决与最终采纳",
    capabilities=frozenset({"coordinate"}),
    cost=0,
    priority=100,
)


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return max(low, min(high, value))


def default_budget() -> int:
    """每次多 Agent 运行允许的模型调用次数，可用 CAMPUS_MULTI_AGENT_BUDGET 调整。"""
    return _env_int("CAMPUS_MULTI_AGENT_BUDGET", DEFAULT_BUDGET, 1, 32)


def default_token_budget() -> int:
    """每次多 Agent 运行的 token 上限（0 表示不启用），可用 CAMPUS_MULTI_AGENT_TOKEN_BUDGET 调整。"""
    return _env_int("CAMPUS_MULTI_AGENT_TOKEN_BUDGET", DEFAULT_TOKEN_BUDGET, 0, 2_000_000)


def default_max_rounds() -> int:
    return _env_int("CAMPUS_MULTI_AGENT_MAX_ROUNDS", DEFAULT_MAX_ROUNDS, 1, 32)


def default_task_timeout() -> float:
    """单任务超时秒数，可用 CAMPUS_MULTI_AGENT_TASK_TIMEOUT 调整（1–600）。"""
    try:
        value = float(os.environ.get("CAMPUS_MULTI_AGENT_TASK_TIMEOUT", str(DEFAULT_TASK_TIMEOUT)))
    except ValueError:
        return float(DEFAULT_TASK_TIMEOUT)
    return max(1.0, min(600.0, value))


def default_task_attempts() -> int:
    """单任务最多尝试次数，可用 CAMPUS_MULTI_AGENT_TASK_ATTEMPTS 调整（1–5）。"""
    return _env_int("CAMPUS_MULTI_AGENT_TASK_ATTEMPTS", DEFAULT_TASK_ATTEMPTS, 1, 5)


def default_model_router(cfg: deepseek.Settings | None = None) -> deepseek.ModelRouter:
    """按 Agent 的模型路由（CAMPUS_AGENT_MODELS / _TEMPERATURES / _MAX_TOKENS）。"""
    settings = cfg or deepseek.get_settings()
    return deepseek.build_model_router(settings)


def _apply_router(agents: list[BaseAgent], cfg: deepseek.Settings) -> list[BaseAgent]:
    """把路由解析出的模型/温度/上限写到各 Agent 的能力声明上（展示与执行共用）。"""
    router = default_model_router(cfg)
    for agent in agents:
        spec = router.resolve(agent.profile.name)
        agent.profile.model = spec.model or cfg.model
        agent.profile.temperature = spec.temperature
        agent.profile.max_tokens = spec.max_tokens
    return agents


# ---------------------------------------------------------------- 意图理解（确定性规则）

_INTENT_LABEL = {
    "rules": "规范查询",
    "archive": "档案检索",
    "review": "稿件校验",
    "write": "文章成稿",
    "plan": "内容策划",
    "topics": "选题参谋",
    "chat": "自由问答",
}

_RE_REVIEW = re.compile(
    r"(检查|校验|校对|审校|复审|审稿|审核)(?:一下|下|一遍)?(?:这[段份篇个])?[：:]"
    r"|(检查|校验|校对|审校|复审|审稿|审核|把关|看看|看一下|看下|过一遍|审一下)"
    r"[^。！？]{0,12}(稿|正文|文字|推文|文章|内容|有没有|问题|一下|语病|错别字|规范|合不合|符不符合|需要改)"
    r"|(有没有|还有没有|有无)[^。！？]{0,12}(不规范|问题|语病|错别字|需要改|要改|修改|调整|优化)"
    r"|(合不合|符不符合).{0,4}规范"
)
_RE_WRITE = re.compile(
    r"写一篇|写一段|写篇|写个|写一份|写一个|起草|草拟|成稿|出稿|帮我写"
    r"|生成.{0,20}(推文|文章|笔记|草稿|稿|文案|脚本)"
    r"|写.{0,20}(推文|文章|笔记|稿|文案|脚本)"
    r"|出(?:一篇|篇|一份|个|一条).{0,12}(推文|文章|笔记|稿|文案|脚本)"
    r"|润色|改写|改写成|重写|换(?:个|一个)?[^。！？]{0,10}标题|取个?标题|拟个?标题"
    r"|(?:把|将)[^。！？]{0,20}(?:改|调整)一下|改一下.{0,8}(?:稿|文字|推文|文章|内容|语气|措辞)"
    r"|改成.{0,10}(风格|推文|文章|笔记|口吻|语气)|更口语|口语一点|更接地气"
)
_RE_TOPICS = re.compile(
    r"(?:往年|往期|往月|去年|今年|这个月|上个月|上学期|下学期|这学期|本学期|新学年|开学以来|最近|近期)"
    r".{0,14}(?:发过|发了|推过|推了|推文|选题|内容|角度|话题)"
    r"|(?:之前|以前|上回|上次).{0,8}(?:推过|发过|写过)"
    r"|(?:还能|能|可以|适合)(?:写|做|发|推)(?:什么|哪些|啥)(?:选题|角度|内容|推文|文章|话题)"
    r"|(?:能|可以)写(?:什么|哪些|啥)(?:[？?。！!]|$)"
    r"|有什么.{0,6}(?:选题|角度|可写|话题|新鲜事)|有什么热门(?:选题|话题|内容)"
    r"|选题(?:建议|推荐)|发过什么|推过什么|发过哪些|推过哪些|能写什么"
)
_RE_PLAN = re.compile(
    r"策划"
    r"|(?:出|给|列|做|排|来|安排)[^。！？]{0,16}选题"
    r"|选题清单|几条选题|选题(?:规划|安排|计划|方案)"
    r"|规划.{0,10}(?:内容|选题|发什么|推送|发文|安排)"
    r"|排期|(?:内容|选题|推文|公众号|宣传|招生)[^。！？]{0,10}(?:怎么|如何)(?:排|安排|规划)"
)
# 明确要「做一份方案/排期」的强信号：即使句子里带了「这学期/最近」也归策划，不归选题参谋
_RE_PLAN_STRONG = re.compile(r"策划|选题(?:清单|安排|规划|计划|方案)|排期")
_RE_ARCHIVE = re.compile(
    r"档案|时间线|历年|沿革|历史|记载|出处|历程|按时间(?:列|梳理|排序|整理)|校史|大事记|重大事件|发展史"
)
_RE_RULES = re.compile(
    r"规范|标点|校名|序数|排名|口径|写法|怎么写|要不要|应该用|标准|格式|全称|简称"
    r"|能不能用|可不可以(?:用|写)|能否(?:用|写)|括号|还是.{0,8}合适|多少字|字数|几个字"
    r"|(?:怎么|如何|怎样|应该|该)(?:标注|注明)|标注.{0,6}(?:规范|格式|要求)"
)

_KNOWN_NODES = (
    "开学", "毕业", "招生", "迎新", "校庆", "元旦", "圣诞", "教师节",
    "五一", "国庆", "科技节", "运动会", "开放日",
)


_FOLLOWUP_RE = re.compile(
    r"^(?:那|那么|再|继续|接着|还有|另外|以及|改成|改为|换成|换一篇|重写|改一下|"
    r"按(?:照|这个|上面|刚才)|同样|也|第\s*\d+\s*(?:点|条|个)|这(?:个|篇|条|份)|上面|刚才|它)"
)
_FOLLOWUP_STRIP = re.compile(r"^(?:那|那么|再|还有|另外|以及|继续|接着)[，,\s]*")
# 「第 2 点展开」「详细说说」这类追问要交给自由问答结合历史展开，不能复用上一轮的业务指令
_EXPAND_RE = re.compile(r"第\s*\d+\s*(?:点|条|个)|展开|详细(?:说|讲|解释)|解释一下")


def _intent(
    kind: str,
    reason: str,
    params: dict[str, Any] | None = None,
    *,
    followup: bool = False,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "label": _INTENT_LABEL[kind],
        "confidence": 1.0,
        "reason": reason,
        "params": params or {},
        "followup": followup,
    }


def _last_user_message(history: list[dict[str, Any]] | None) -> str:
    """会话里最近一条用户发言，用来解析「那再写一篇」这类追问。"""
    for turn in reversed(history or []):
        if not isinstance(turn, dict) or turn.get("role") != "user":
            continue
        content = turn.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
    return ""


def _is_followup(question: str, previous: str) -> bool:
    """判断当前提问是否承接上一轮（短追问 / 指代上文）。"""
    if not previous:
        return False
    q = (question or "").strip()
    if not q:
        return False
    return bool(_FOLLOWUP_RE.search(q))


def _match_kind(text: str) -> str:
    if _RE_REVIEW.search(text):
        return "review"
    if _RE_WRITE.search(text):
        return "write"
    if _RE_PLAN.search(text) and _RE_PLAN_STRONG.search(text):
        return "plan"
    if _RE_TOPICS.search(text):
        return "topics"
    if _RE_PLAN.search(text):
        return "plan"
    if _RE_RULES.search(text):
        return "rules"
    if _RE_ARCHIVE.search(text):
        return "archive"
    return "chat"


def _rule_keyword(question: str) -> str:
    """把「标点规范？」「校名怎么写」里的检索关键词提出来。"""
    kw = re.sub(
        r"(请问|帮我|查一下|查询|一下|的|规范|标准|要求|怎么写|应该|怎么|是什么|有哪些|吗|呢|？|\?|，|,|。|：|:)",
        "",
        _FOLLOWUP_STRIP.sub("", question.strip()),
    ).strip()
    return (kw or question.strip())[:40]


def _strip_topic_noise(question: str) -> str:
    cleaned = re.sub(
        r"(今年|去年|往年|往期|往月|这个月|上个月|还能|可以|能写|写|什么|有哪些|哪些|"
        r"选题|建议|角度|发过|发了|推文|文章|请|帮我|一下|关于|的|都|还|呢|吗|？|\?|，|,|。)",
        "",
        question,
    ).strip()
    return cleaned[:30]


def _extract_node(question: str) -> str:
    for node in _KNOWN_NODES:
        if node in question:
            return node
    stripped = re.sub(
        r"(帮我|请|做|写|出|一份|一个|内容策划|策划|方案|选题|清单|关于|的|？|\?)",
        "",
        question,
    ).strip()
    return stripped[:20] or "校园活动"


def _normalize_month(question: str) -> str:
    m = re.search(r"(20\d{2}[-/年]\d{1,2}月?|\d{1,2}\s*月)", question)
    return re.sub(r"\s+", "", m.group(1)) if m else ""


def detect_intent(
    question: str,
    session_draft: dict[str, Any] | None = None,
    history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """确定性意图判定：不花模型调用，同样的问题永远落到同一类任务。

    带 history 时会解析追问（「那再写一篇」「第 2 点展开」）：当前句没命中业务
    指令时用上一轮用户提问一起判断，参数（主题、节点、关键词、时间范围）也承接上文。
    """
    q = (question or "").strip()
    prev = _last_user_message(history)
    followup = _is_followup(q, prev)
    combined = f"{prev}\n{q}".strip() if followup and prev else q
    platform = "xhs" if "小红书" in combined else "wechat"

    kind = _match_kind(q)
    if kind == "chat" and followup and combined != q and not _EXPAND_RE.search(q):
        kind = _match_kind(combined)

    if kind == "review":
        content = q
        from_session = False
        # 短指令（如「帮我检查一下有没有问题」）指向会话里最近一份草稿，而不是把这句指令本身当稿子
        if session_draft and len(q) <= 40:
            saved = str((session_draft.get("result") or {}).get("markdown") or "")
            if saved.strip():
                content = saved
                from_session = True
        if followup and prev and not from_session:
            content = prev
        return _intent(
            "review",
            "命中校验类指令",
            {"content": content, "fromSession": from_session},
            followup=followup,
        )

    if kind == "write":
        return _intent(
            "write",
            "命中成稿/改稿类指令",
            {"platform": platform, "topic": prev if followup and prev else q},
            followup=followup,
        )

    if kind == "plan":
        source = combined if followup else q
        count_m = re.search(r"(\d{1,2})\s*(?:条|个)", q) or re.search(r"(\d{1,2})\s*(?:条|个)", source)
        count = max(1, min(12, int(count_m.group(1)))) if count_m else DEFAULT_PLAN_COUNT
        period_m = re.search(r"(\d{1,2}\s*月|20\d{2}[-/年]\d{1,2}月?|秋季|春季)", source)
        return _intent(
            "plan",
            "命中内容策划指令",
            {
                "node": _extract_node(source),
                "count": count,
                "period": re.sub(r"\s+", "", period_m.group(1)) if period_m else "",
                "platform": platform,
            },
            followup=followup,
        )

    if kind == "topics":
        month = _normalize_month(q) or (_normalize_month(prev) if followup else "")
        if followup:
            # 上一轮的时间范围不当作话题关键词，只用它补全月份/范围
            prev_body = re.sub(r"(20\d{2}[-/年]\d{1,2}月?|\d{1,2}\s*月)", "", prev or "")
            topic = _strip_topic_noise(prev_body)
            if not month:
                topic = topic or _strip_topic_noise(q)
        else:
            topic = "" if month else _strip_topic_noise(q)
        if not month and not topic:
            topic = "校园"
        return _intent(
            "topics",
            "命中选题参谋类问法",
            {"month": month, "topic": topic},
            followup=followup,
        )

    if kind == "archive":
        timeline = bool(re.search(r"时间线|历程|演变|按时间|排序|历年", q))
        if not timeline and followup:
            timeline = bool(re.search(r"时间线|历程|演变|按时间|排序|历年", combined))
        source = combined if followup else q
        topic_from = prev if followup and prev else q
        topic = re.sub(
            r"(帮我|请|列出|整理|生成|一下|的|时间线|按时间|排序|档案|相关|有哪些|？|\?|那|呢)",
            "",
            topic_from,
        ).strip()
        return _intent(
            "archive",
            "命中档案/时间线类问法",
            {"query": source, "timeline": timeline, "topic": topic or source},
            followup=followup,
        )

    if kind == "rules":
        if _RE_RULES.search(q):
            source = q
        elif followup and prev:
            source = prev
        else:
            source = q
        return _intent(
            "rules",
            "命中规范类问法",
            {"keyword": _rule_keyword(source)},
            followup=followup,
        )

    return _intent("chat", "未命中业务指令，走自由问答", followup=followup)


# ---------------------------------------------------------------- Agent 实现


class IntentAgent(BaseAgent):
    """理解 Agent：把用户问题归到哪一类，并抽出后续任务需要的参数。"""

    profile = AgentProfile(
        name="interpreter",
        role="理解",
        description="判定用户意图（规范/档案/校验/成稿/策划/选题/自由问答）并抽取平台、关键词等参数",
        capabilities=frozenset({"understand"}),
        cost=0,
        priority=95,
    )

    def __init__(self, session_draft: dict[str, Any] | None = None) -> None:
        self._session_draft = session_draft

    async def handle(self, task: Task, board: TaskBoard, context: RunContext) -> AgentOutput:
        question = str(task.payload.get("question") or board.question)
        intent = detect_intent(question, self._session_draft, context.history)
        label = intent["label"]
        suffix = "，承接上文" if intent.get("followup") else ""
        return AgentOutput(
            summary=f"意图：{label}（{intent['reason']}{suffix}）",
            artifacts={"intent": intent},
        )


class SafetyAgent(BaseAgent):
    """风险 Agent：输入与输出安全审查，命中即一票否决。"""

    profile = AgentProfile(
        name="guardian",
        role="风险",
        description="输入与输出安全审查：高风险主题、主权/领土表述、提示注入，命中即拦截",
        capabilities=frozenset({"safety"}),
        cost=0,
        priority=95,
    )

    async def handle(self, task: Task, board: TaskBoard, context: RunContext) -> AgentOutput:
        stage = str(task.payload.get("stage") or "input")
        text = str(task.payload.get("text") or "")
        result = risk.check_topic(text)
        artifact_key = f"safety.{stage}"
        if result.blocked:
            reason = "；".join(h.message for h in result.hits)
            return AgentOutput(
                summary=f"安全审查未通过：{reason[:80]}",
                artifacts={artifact_key: result.summary()},
                approved=False,
                veto=reason,
            )
        return AgentOutput(
            summary="安全审查通过",
            artifacts={artifact_key: result.summary()},
            approved=True,
        )


# 闲聊 RAG 兜底用的停用词：单独出现时不足以说明与知识库相关，避免「你好/你能做什么」召回噪音
_CHAT_STOP_TERMS = frozenset({
    "你好", "您好", "什么", "怎么", "怎样", "哪些", "哪个", "可以", "能否", "你能", "能做",
    "做什", "一下", "请问", "谢谢", "辛苦", "如何", "为什么", "多少", "有没", "没有", "是什",
    "么样", "是否", "帮我", "告诉", "知道", "介绍", "学校",
})


def _chat_rag_terms(question: str) -> list[str]:
    """提取闲聊检索词：去掉口语停用词后保留有信息量的 2-gram/英文词。"""
    return [t for t in deepseek._terms(question, limit=12) if t not in _CHAT_STOP_TERMS]


def _chat_rag_items(question: str, limit: int = CHAT_RAG_LIMIT) -> list[dict[str, Any]]:
    """低阈值检索兜底：只要片段命中任一有效检索词就带入，交给模型判断是否用得上。

    闲聊不保证有问题关键词，所以阈值放到最低（overlap >= 1），但先过滤停用词，
    避免「你好」「你能做什么」这类整句都是虚词的问题把无关片段拉进提示词。
    """
    terms = _chat_rag_terms(question)
    if not terms:
        return []
    try:
        raw = corpus_search.search(question, limit=10).get("results", [])
    except OSError:
        return []
    items: list[dict[str, Any]] = []
    for row in raw:
        text = str(row.get("text") or row.get("excerpt") or "")
        overlap = sum(1 for t in terms if t in text)
        if overlap < 1:
            continue
        items.append({
            "file": str(row.get("file") or ""),
            "line": row.get("line") or 0,
            "excerpt": str(row.get("excerpt") or text)[:CHAT_RAG_SNIPPET_CHARS],
            "overlap": overlap,
            "score": row.get("score"),
            "matchedBy": str(row.get("matchedBy") or ""),
        })
        if len(items) >= limit:
            break
    return items


def _chat_rag_block(items: list[dict[str, Any]]) -> str:
    lines = []
    for i, item in enumerate(items, 1):
        lines.append(f"[S{i}] {item['file']} 第 {item['line']} 行：{item['excerpt']}")
    return "\n".join(lines)


class ResearchAgent(BaseAgent):
    """上下文 Agent：只读检索，素材与出处全部来自本地知识库。"""

    profile = AgentProfile(
        name="researcher",
        role="上下文",
        description="规范检索、档案检索、档案时间线、往期选题、写稿素材与闲聊低阈值检索：只用本地知识库，带出处",
        capabilities=frozenset({"context"}),
        cost=0,
        priority=80,
    )

    def _run(self, task: Task, context: RunContext) -> dict[str, Any]:
        payload = task.payload
        if task.kind == "context.rules":
            return agent_tools._exec_search_rules(
                {"keyword": str(payload.get("keyword") or context.question)}, context.rules
            )
        if task.kind == "context.archive":
            return agent_tools._exec_search_archive(
                {"query": str(payload.get("query") or context.question)}
            )
        if task.kind == "context.timeline":
            return agent_tools._exec_archive_timeline(
                {"topic": str(payload.get("topic") or context.question)}
            )
        if task.kind == "context.topics":
            return agent_tools._exec_topic_ideas(
                {"month": str(payload.get("month") or ""), "topic": str(payload.get("topic") or "")}
            )
        if task.kind == "context.chat":
            query = str(payload.get("query") or context.question)
            items = _chat_rag_items(query)
            if not items:
                return {
                    "text": "知识库低阈值检索未命中相关片段。",
                    "structured": {"kind": "chat_rag", "query": query, "items": [], "total": 0},
                }
            lines = [f"知识库低阈值检索命中 {len(items)} 段（仅作参考，可能不完全相关）："]
            for i, item in enumerate(items, 1):
                lines.append(f"- [S{i}] {item['file']} 第 {item['line']} 行：{item['excerpt']}")
            return {
                "text": "\n".join(lines),
                "structured": {
                    "kind": "chat_rag", "query": query, "items": items, "total": len(items),
                },
            }
        return {"text": f"未知的上下文任务：{task.kind}", "structured": {"kind": "unknown", "items": []}}

    async def handle(self, task: Task, board: TaskBoard, context: RunContext) -> AgentOutput:
        if task.kind == "context.material":
            # 写稿前先由上下文 Agent 检索素材并上板：成稿 Agent 直接用，不再自己检索
            topic = str(task.payload.get("topic") or board.question).strip()
            blocks, rule_items, meta = compose.gather_material(topic, context.rules)
            return AgentOutput(
                summary=f"检索到 {len(blocks)} 段素材 / {len(rule_items)} 条写作规范",
                artifacts={
                    "material": {
                        "topic": topic,
                        "blocks": blocks,
                        "ruleItems": rule_items,
                        "meta": meta,
                    }
                },
            )
        result = self._run(task, context)
        structured = result.get("structured") or {}
        text = str(result.get("text") or "")
        first = text.splitlines()[0].strip() if text else ""
        return AgentOutput(
            summary=(first or "检索完成")[:60],
            artifacts={
                "evidence": {
                    "kind": structured.get("kind") or "",
                    "taskKind": task.kind,
                    "structured": structured,
                    "text": text,
                }
            },
        )


class WriterAgent(BaseAgent):
    """成稿 Agent：成稿、按检查结果修订、内容策划；每次执行消耗 1 点模型预算。"""

    profile = AgentProfile(
        name="writer",
        role="成稿",
        description="公众号/小红书成稿（消费上板素材）、按发前检查结果修订、按节点生成内容策划",
        capabilities=frozenset({"compose"}),
        cost=WRITER_COST,
        priority=80,
    )

    def accepts(self, task: Task, board: TaskBoard) -> bool:
        if task.capability not in self.profile.capabilities:
            return False
        if task.kind == "compose.article":
            return bool(str(task.payload.get("topic") or "").strip())
        if task.kind == "revise.article":
            return bool(str(task.payload.get("instruction") or "").strip()) and board.has("draft")
        if task.kind == "compose.plan":
            return bool(str(task.payload.get("node") or "").strip())
        return False

    async def handle(self, task: Task, board: TaskBoard, context: RunContext) -> AgentOutput:
        if task.kind == "compose.article":
            topic = str(task.payload.get("topic") or board.question).strip()
            platform = str(task.payload.get("platform") or "wechat")
            material = board.get("material")
            compose_kwargs: dict[str, Any] = {}
            if isinstance(material, dict):
                compose_kwargs["material"] = material
            result = await compose.compose_article(
                topic,
                context.rules,
                settings=context.settings,
                client=context.client,
                style=str(task.payload.get("style") or "auto"),
                platform=platform,
                **compose_kwargs,
            )
            counts = (result.get("review") or {}).get("counts") or {}
            cites = result.get("citations") or {}
            title = (result.get("article") or {}).get("title") or topic
            return AgentOutput(
                summary=(
                    f"草稿《{title}》：{cites.get('paragraphCount', 0)} 段，"
                    f"发前检查 {counts.get('error', 0)} 错 / {counts.get('warn', 0)} 警"
                ),
                artifacts={"draft": result},
            )

        if task.kind == "revise.article":
            previous = board.get("draft") or {}
            instruction = str(task.payload.get("instruction") or "").strip()
            before = ((previous.get("review") or {}).get("counts")) or {}
            try:
                revised = await compose.revise_article(
                    str(previous.get("topic") or board.question),
                    previous["article"],
                    instruction,
                    list(previous.get("sources") or []),
                    list(previous.get("rules") or []),
                    context.rules,
                    settings=context.settings,
                    client=context.client,
                    style=str(((previous.get("style") or {}).get("id")) or "auto"),
                    platform=str(((previous.get("platform") or {}).get("id")) or "wechat"),
                )
            except Exception as exc:  # 修订失败保留原稿，由复检与验收如实标注
                return AgentOutput(
                    summary=f"自动修订失败（{exc}），保留原稿",
                    artifacts={"revisionError": str(exc) or exc.__class__.__name__},
                )
            after = ((revised.get("review") or {}).get("counts")) or {}
            return AgentOutput(
                summary=(
                    f"已按检查结果修订，剩 {after.get('error', 0)} 错 / {after.get('warn', 0)} 警"
                    f"（修订前 {before.get('error', 0)} 错）"
                ),
                artifacts={
                    "draft": revised,
                    "revision": {"before": before, "after": after, "instruction": instruction},
                },
            )

        if task.kind == "compose.plan":
            node = str(task.payload.get("node") or "").strip()
            result = await skills.plan_content(
                node,
                period=str(task.payload.get("period") or ""),
                platform=str(task.payload.get("platform") or "wechat"),
                count=int(task.payload.get("count") or DEFAULT_PLAN_COUNT),
                rules=context.rules,
                settings=context.settings,
                client=context.client,
            )
            return AgentOutput(
                summary=f"已生成内容策划：{result.get('title') or node}",
                artifacts={"plan": result},
            )

        raise ValueError(f"成稿 Agent 不支持的任务：{task.kind}")


class CheckerAgent(BaseAgent):
    """质检 Agent：确定性规则引擎校验，结论不靠模型。"""

    profile = AgentProfile(
        name="checker",
        role="质检",
        description="用规则引擎做稿件校验与成稿发前检查；只报命中，不改写结论",
        capabilities=frozenset({"review"}),
        cost=0,
        priority=85,
    )

    async def handle(self, task: Task, board: TaskBoard, context: RunContext) -> AgentOutput:
        if task.kind == "review.draft":
            result = agent_tools._exec_review_draft(
                {"content": str(task.payload.get("content") or "")}, context.rules
            )
            structured = result.get("structured") or {}
            counts = structured.get("counts") or {}
            return AgentOutput(
                summary=(
                    f"校验完成：{counts.get('error', 0)} 错 / {counts.get('warn', 0)} 警"
                    f" / {counts.get('info', 0)} 提示"
                ),
                artifacts={"review": structured},
            )

        if task.kind == "review.article":
            draft = board.get("draft") or {}
            review = draft.get("review")
            if not isinstance(review, dict):
                review = compose.review_article(draft.get("article") or {}, context.rules)
            counts = review.get("counts") or {}
            return AgentOutput(
                summary=f"发前检查：{counts.get('error', 0)} 错 / {counts.get('warn', 0)} 警",
                artifacts={"review": review},
            )

        raise ValueError(f"质检 Agent 不支持的任务：{task.kind}")


class PostAgent(BaseAgent):
    """后处理 Agent：给成稿匹配往期配图占位（只给图注与来源，不下载图片）。"""

    profile = AgentProfile(
        name="post",
        role="后处理",
        description="配图占位匹配：按章节与图注关联往期推文配图，只输出图注与出处",
        capabilities=frozenset({"postprocess"}),
        cost=0,
        priority=70,
    )

    async def handle(self, task: Task, board: TaskBoard, context: RunContext) -> AgentOutput:
        draft = board.get("draft") or {}
        article = draft.get("article") or {}
        try:
            figures = compose.attach_figures(article)
        except Exception as exc:  # 配图是可选后处理，失败不阻断回复
            return AgentOutput(summary=f"配图匹配失败，已跳过（{exc}）", artifacts={"figures": []})
        weak = sum(1 for f in figures if isinstance(f, dict) and f.get("weak"))
        return AgentOutput(
            summary=(
                f"匹配 {len(figures)} 处配图占位"
                + (f"（{weak} 处关联度一般，需人工确认）" if weak else "")
            ),
            artifacts={"figures": figures},
        )


CHAT_SYSTEM = """【多Agent自由问答】你是香港城市大学（东莞）媒体传讯处的内容助手。
当前问题没有命中规范检索、档案查询、稿件校验、成稿或策划等业务指令，请用简洁中文直接回答。
不要编造学校事实、数字、人名或时间；需要查证时提示用户可以问规范、查档案或让我成稿。"""


class ResponderAgent(BaseAgent):
    """回复 Agent：只基于板上证据组织答复；自由问答才调模型。"""

    profile = AgentProfile(
        name="responder",
        role="回复",
        description="按意图把板上证据组织成答复：引用类结论只复述工具返回，自由问答结合低阈值检索并支持流式吐字",
        capabilities=frozenset({"respond"}),
        cost=0,
        priority=80,
    )

    def cost_for(self, task: Task) -> int:
        return 1 if task.payload.get("llm") else 0

    def _chat_rag_items(self, board: TaskBoard) -> list[dict[str, Any]]:
        """取上下文 Agent 的低阈值检索结果（没有命中或未检索时返回空）。"""
        evidence = board.get("evidence")
        if not isinstance(evidence, dict):
            return []
        structured = evidence.get("structured")
        if not isinstance(structured, dict) or structured.get("kind") != "chat_rag":
            return []
        return [item for item in (structured.get("items") or []) if isinstance(item, dict)]

    async def _chat_answer(self, board: TaskBoard, context: RunContext) -> str:
        system = CHAT_SYSTEM
        rag_items = self._chat_rag_items(board)
        if rag_items:
            system = (
                f"{system}\n\n【知识库检索片段（低阈值兜底，仅作参考，可能不完全相关）】\n"
                f"{_chat_rag_block(rag_items)}\n"
                "若片段能回答问题，请优先依据片段作答并用 [S1] 这样的编号标注来源；"
                "若片段与问题无关请忽略，不要编造学校事实。"
            )
        if context.brief and context.brief.strip():
            # 注入模型前先脱敏：历史摘要里可能带手机号/邮箱等个人信息
            system = f"{system}\n\n【早前对话摘要】\n{privacy.sanitize_text(context.brief.strip())}"
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for turn in (context.history or [])[-12:]:
            role = turn.get("role")
            if role in ("user", "assistant") and isinstance(turn.get("content"), str):
                messages.append({"role": role, "content": privacy.sanitize_text(turn["content"])})
        messages.append({"role": "user", "content": board.question})
        if context.on_token is not None:
            # 流式模式：逐片把增量文本推给 SSE（token 事件），最后拼成完整回复
            parts: list[str] = []
            async for delta in deepseek.stream_chat(
                context.settings,
                messages,
                temperature=0.3,
                timeout=60,
                client=context.client,
                error_label="多 Agent 回复生成失败",
            ):
                piece = delta.get("content") if isinstance(delta, dict) else None
                if isinstance(piece, str) and piece:
                    parts.append(piece)
                    try:
                        context.on_token(piece)
                    except Exception:  # 流式消费方异常不影响回复生成
                        pass
            answer = "".join(parts).strip()
        else:
            message = await deepseek.chat(
                context.settings,
                messages,
                temperature=0.3,
                timeout=60,
                client=context.client,
                error_label="多 Agent 回复生成失败",
            )
            answer = str(message.get("content") or "").strip()
        if not answer:
            return "暂时无法组织回复，请稍后重试。"
        if rag_items:
            lines = [
                f"- [S{i}] {item.get('file')} 第 {item.get('line')} 行"
                for i, item in enumerate(rag_items, 1)
            ]
            answer = answer + "\n\n参考来源：\n" + "\n".join(lines)
        return answer

    async def handle(self, task: Task, board: TaskBoard, context: RunContext) -> AgentOutput:
        intent = board.get("intent") or {}
        kind = str(intent.get("kind") or "chat")
        if kind == "chat":
            answer = await self._chat_answer(board, context)
        else:
            answer = build_answer(board)
        return AgentOutput(
            summary=f"已组织回复（{len(answer)} 字）",
            artifacts={"reply": {"answer": answer, "kind": kind}},
        )


def build_agents(session_draft: dict[str, Any] | None = None) -> list[BaseAgent]:
    """本次运行启用的 Agent 列表，顺序即同优先级时的注册顺序。"""
    return [
        IntentAgent(session_draft=session_draft),
        SafetyAgent(),
        ResearchAgent(),
        WriterAgent(),
        CheckerAgent(),
        PostAgent(),
        ResponderAgent(),
    ]


def registered_agents(cfg: deepseek.Settings | None = None) -> list[dict[str, Any]]:
    """注册表快照：协调器 + 每个业务 Agent 的职责、能力声明与当前生效模型。"""
    agents = build_agents()
    try:
        _apply_router(agents, cfg or deepseek.get_settings())
    except Exception:  # 只读展示接口，配置读取失败不影响注册表本身
        pass
    # 协调器排在最前：它不接业务任务，但负责派单、预算/轮次控制、否决与最终采纳
    return [COORDINATOR_PROFILE.snapshot(), *[agent.info() for agent in agents]]


# ---------------------------------------------------------------- 回复组装（只复述证据）


def _first_line(text: str, limit: int = 60) -> str:
    line = (text or "").splitlines()[0].strip() if text else ""
    return line[:limit]


def _rules_answer(evidence: dict[str, Any]) -> str:
    structured = evidence.get("structured") or {}
    items = structured.get("items") or []
    if not items:
        return str(evidence.get("text") or "规则库中未检索到相关规范条目，可换个关键词再问。")
    keyword = structured.get("keyword") or ""
    lines = [f"按规则库检索到 {len(items)} 条相关规范" + (f"（关键词：{keyword}）" if keyword else "") + "："]
    for item in items[:8]:
        line = f"- [{item.get('id')}] {item.get('desc', '')}"
        if item.get("suggestion"):
            line += f"；建议：{item['suggestion']}"
        if item.get("source"):
            line += f"（出处：{item['source']}）"
        lines.append(line)
    return "\n".join(lines)


def _archive_answer(evidence: dict[str, Any]) -> str:
    structured = evidence.get("structured") or {}
    items = structured.get("items") or []
    if not items:
        return str(evidence.get("text") or "档案库中未检索到相关记录。")
    lines = [
        f"档案库命中 {structured.get('total', len(items))} 处"
        f"（扫描 {structured.get('scanned', 0)} 份），前 {min(5, len(items))} 条："
    ]
    for item in items[:5]:
        lines.append(f"- {item.get('file')} 第 {item.get('line')} 行：{item.get('excerpt')}")
    return "\n".join(lines)


def _timeline_answer(evidence: dict[str, Any]) -> str:
    structured = evidence.get("structured") or {}
    items = structured.get("items") or []
    undated = structured.get("undated") or []
    if not items and not undated:
        return str(evidence.get("text") or "档案库中未检索到相关记录。")
    lines = [
        f"「{structured.get('topic', '')}」相关档案时间线"
        f"（命中 {structured.get('total', len(items) + len(undated))} 处）："
    ]
    for item in items[:8]:
        lines.append(
            f"- {item.get('date') or '无日期'} · {item.get('file')} 第 {item.get('line')} 行：{item.get('excerpt')}"
        )
    if undated:
        lines.append(f"- 另有 {len(undated)} 条档案文件名无日期，未参与排序")
    return "\n".join(lines)


def _topics_answer(evidence: dict[str, Any]) -> str:
    structured = evidence.get("structured") or {}
    items = structured.get("items") or []
    if not items:
        return str(evidence.get("text") or "没有找到相关往期推文，暂时给不出选题方向。")
    lines = [f"「{structured.get('scope', '')}」相关往期推文共 {structured.get('total', len(items))} 篇，可续写的方向："]
    for item in items[:8]:
        meta = " · ".join(str(x) for x in (item.get("published"), item.get("file")) if x)
        lines.append(f"- {item.get('title', '')}" + (f"（{meta}）" if meta else ""))
    return "\n".join(lines)


def _review_answer(review: dict[str, Any]) -> str:
    counts = review.get("counts") or {}
    items = review.get("items") or []
    if not items:
        return "规则引擎校验完成：未发现规范问题。"
    lines = [
        f"规则引擎校验完成：发现 {counts.get('total', len(items))} 项"
        f"（错误 {counts.get('error', 0)} / 警告 {counts.get('warn', 0)} / 提示 {counts.get('info', 0)}）："
    ]
    for item in items[:10]:
        line = (
            f"- [{item.get('ruleId')}] 第 {item.get('line')} 行 · {item.get('severity')}："
            f"{item.get('message')}"
        )
        if item.get("suggestion"):
            line += f"；建议：{item['suggestion']}"
        lines.append(line)
    lines.append("校验结论以规则引擎输出为准。")
    return "\n".join(lines)


def _draft_answer(board: TaskBoard) -> str:
    draft = board.get("draft") or {}
    article = draft.get("article") or {}
    review = draft.get("review") or {}
    counts = review.get("counts") or {}
    cites = draft.get("citations") or {}
    figures = board.get("figures") or draft.get("figures") or []
    platform = (draft.get("platform") or {}).get("name") or "微信公众号"
    style = (draft.get("style") or {}).get("label") or (draft.get("style") or {}).get("name") or "auto"
    lines = [
        f"已生成草稿《{article.get('title', '')}》（{platform} · {style}）："
        f"{cites.get('paragraphCount', 0)} 段，引用 {len(draft.get('sources') or [])} 条素材，"
        f"发前检查 {counts.get('error', 0)} 错 / {counts.get('warn', 0)} 警。"
    ]
    if cites.get("generalParagraphs"):
        lines.append(f"注意：有 {cites.get('generalParagraphs', 0)} 段为通识撰写（无直接出处），发布前请核对。")
    if figures:
        lines.append(f"已匹配 {len(figures)} 处配图占位（仅图注与来源，发布前请换成实拍图）。")
    if int(counts.get("error", 0) or 0) > 0:
        lines.append("修订后仍有规范问题，需人工处理：")
        for item in (review.get("findings") or [])[:5]:
            if item.get("severity") == "error":
                lines.append(
                    f"- [{item.get('ruleId')}] 第 {item.get('line')} 行：{item.get('message')}"
                )
    if board.get("revisionError"):
        lines.append("自动修订未成功，以上为原稿检查结果。")
    lines.append("完整草稿与可复制正文见下方卡片。")
    return "\n".join(lines)


def build_answer(board: TaskBoard) -> str:
    """按意图把板上产物组织成答复；事实只来自任务板，不另调模型。"""
    intent = board.get("intent") or {}
    kind = str(intent.get("kind") or "chat")
    evidence = board.get("evidence") or {}

    if kind == "rules":
        return _rules_answer(evidence)
    if kind == "archive":
        if evidence.get("taskKind") == "context.timeline" or (evidence.get("structured") or {}).get("kind") == "timeline":
            return _timeline_answer(evidence)
        return _archive_answer(evidence)
    if kind == "topics":
        return _topics_answer(evidence)
    if kind == "review":
        return _review_answer(board.get("review") or {})
    if kind == "write":
        return _draft_answer(board)
    if kind == "plan":
        plan = board.get("plan") or {}
        return str(plan.get("markdown") or "内容策划生成失败，请稍后重试。").strip()
    return str((board.get("reply") or {}).get("answer") or "")


def _output_text(board: TaskBoard) -> str:
    """输出安全审查的文本：成稿正文 + 来源引用 + 配图图注 + 策划 + 回复 + 历史助手回复。

    成稿里的素材原文、图注和上一轮助手已经说过的话都会触达用户，同样属于输出面，
    不能只扫 markdown；历史只取与模型注入窗口一致的最近 12 条 assistant 回复。
    """
    parts: list[str] = []
    draft = board.get("draft")
    if isinstance(draft, dict):
        if draft.get("markdown"):
            parts.append(str(draft["markdown"]))
        # 来源引用块：blocks 每项含 ref / kind / text / file / line
        for src in draft.get("sources") or []:
            if isinstance(src, dict):
                line = " ".join(str(src.get(k) or "") for k in ("title", "text", "file"))
                if line.strip():
                    parts.append(line)
            elif isinstance(src, str) and src.strip():
                parts.append(src)
    plan = board.get("plan")
    if isinstance(plan, dict) and plan.get("markdown"):
        parts.append(str(plan["markdown"]))
    reply = board.get("reply")
    if isinstance(reply, dict) and reply.get("answer"):
        parts.append(str(reply["answer"]))
    figures: list[Any] = []
    if isinstance(draft, dict):
        figures.extend(draft.get("figures") or [])
    figures.extend(board.get("figures") or [])
    for fig in figures:
        if isinstance(fig, dict):
            caption = " ".join(
                str(fig.get(k) or "") for k in ("caption", "sectionHeading", "sourceTitle")
            )
            if caption.strip():
                parts.append(caption)
    for turn in (board.history or [])[-12:]:
        if (
            isinstance(turn, dict)
            and turn.get("role") == "assistant"
            and isinstance(turn.get("content"), str)
            and turn["content"].strip()
        ):
            parts.append(turn["content"])
    return "\n".join(parts)


# ---------------------------------------------------------------- 事件驱动工作流


def _workflow(board: TaskBoard, task: Task, output: AgentOutput) -> None:
    """监听任务完成事件，发布后续任务：只做编排，不直接调 Agent。"""
    intent = board.get("intent") or {}
    kind = str(intent.get("kind") or "chat")
    params = intent.get("params") or {}
    tk = task.kind

    if tk == "understand":
        board.publish(
            "safety.input",
            "safety",
            title="输入安全审查",
            payload={"text": board.question, "stage": "input"},
            depends_on=(task.id,),
        )
        return

    if tk == "safety.input":
        if kind == "rules":
            board.publish(
                "context.rules", "context", title="检索写作规范",
                payload={"keyword": params.get("keyword") or board.question},
                depends_on=(task.id,),
            )
        elif kind == "archive":
            if params.get("timeline"):
                board.publish(
                    "context.timeline", "context", title="整理档案时间线",
                    payload={"topic": params.get("topic") or board.question},
                    depends_on=(task.id,),
                )
            else:
                board.publish(
                    "context.archive", "context", title="检索档案",
                    payload={"query": params.get("query") or board.question},
                    depends_on=(task.id,),
                )
        elif kind == "topics":
            board.publish(
                "context.topics", "context", title="检索往期推文",
                payload={"month": params.get("month", ""), "topic": params.get("topic", "")},
                depends_on=(task.id,),
            )
        elif kind == "review":
            board.publish(
                "review.draft", "review", title="稿件规范校验",
                payload={"content": params.get("content", "")},
                depends_on=(task.id,),
            )
        elif kind == "write":
            board.publish(
                "context.material", "context", title="检索写作素材",
                payload={
                    "topic": params.get("topic") or board.question,
                    "platform": params.get("platform") or "wechat",
                },
                depends_on=(task.id,),
            )
        elif kind == "plan":
            board.publish(
                "compose.plan", "compose", title="生成内容策划",
                payload={
                    "node": params.get("node", ""),
                    "count": params.get("count") or DEFAULT_PLAN_COUNT,
                    "period": params.get("period", ""),
                    "platform": params.get("platform") or "wechat",
                },
                depends_on=(task.id,),
            )
        else:
            board.publish(
                "context.chat", "context", title="检索知识库（低阈值兜底）",
                payload={"query": board.question},
                depends_on=(task.id,),
            )
        return

    if tk in (
        "context.rules", "context.archive", "context.timeline", "context.topics",
        "review.draft", "compose.plan",
    ):
        board.publish("respond", "respond", title="组织回复", payload={}, depends_on=(task.id,))
        return

    if tk == "context.chat":
        board.publish(
            "respond", "respond", title="组织回复", payload={"llm": True}, depends_on=(task.id,)
        )
        return

    if tk == "context.material":
        board.publish(
            "compose.article", "compose", title="生成文章草稿",
            payload={
                "topic": str(task.payload.get("topic") or board.question),
                "platform": str(task.payload.get("platform") or "wechat"),
            },
            depends_on=(task.id,),
        )
        return

    if tk == "compose.article":
        board.publish("review.article", "review", title="发前规范检查", payload={}, depends_on=(task.id,))
        return

    if tk == "review.article":
        # 优先取本次质检任务自己的产物，避免并发检查任务互相覆盖
        review = output.artifacts.get("review") or board.get_task_artifact(task.id, "review") or {}
        counts = (review.get("counts")) or {}
        errors = int(counts.get("error", 0) or 0)
        if errors > 0 and not board.flag("revise.attempted"):
            if board.budget.can_spend(WRITER_COST):
                board.set_flag("revise.attempted", True)
                board.publish(
                    "revise.article", "compose", title="按检查结果自动修订",
                    payload={"instruction": pipeline.revise_instruction(board.get("review") or {})},
                    depends_on=(task.id,),
                )
                return
            board.emit(
                "budget.exhausted",
                message="预算不足，跳过自动修订；保留当前草稿并在验收中标出未解决问题",
            )
        board.publish("postprocess.article", "postprocess", title="匹配配图占位", payload={}, depends_on=(task.id,))
        return

    if tk == "revise.article":
        board.publish("review.article", "review", title="修订后复检", payload={}, depends_on=(task.id,))
        return

    if tk == "postprocess.article":
        board.publish("respond", "respond", title="组织回复", payload={}, depends_on=(task.id,))
        return

    if tk == "respond":
        board.publish(
            "safety.output", "safety", title="输出安全审查",
            payload={"text": _output_text(board), "stage": "output"},
            depends_on=(task.id,),
        )
        return


# ---------------------------------------------------------------- 协调器最终采纳


def acceptance(board: TaskBoard) -> dict[str, Any]:
    """协调器的最终采纳检查：安全、必要产物、回复、发前检查与预算，全部通过才采纳。"""
    intent = board.get("intent") or {}
    kind = str(intent.get("kind") or "chat")
    checks: list[dict[str, Any]] = []

    safety_in = board.get("safety.input") or {}
    safety_out = board.get("safety.output") or {}
    blocked = bool(safety_in.get("blocked")) or bool(safety_out.get("blocked"))
    hits = [
        str(h.get("message") or "")
        for h in list(safety_in.get("hits") or []) + list(safety_out.get("hits") or [])
    ]
    checks.append({
        "name": "安全审查",
        "ok": not blocked,
        "detail": "通过" if not blocked else "拦截：" + "；".join(h for h in hits if h),
    })

    required = {
        "rules": "evidence", "archive": "evidence", "topics": "evidence",
        "review": "review", "write": "draft", "plan": "plan", "chat": "reply",
    }.get(kind, "reply")
    checks.append({
        "name": "必要产物",
        "ok": board.has(required),
        "detail": f"{required} 已产出" if board.has(required) else f"缺少 {required}",
    })

    reply = board.get("reply") or {}
    answer = str(reply.get("answer") or "")
    checks.append({
        "name": "回复已生成",
        "ok": bool(answer.strip()),
        "detail": f"{len(answer)} 字" if answer.strip() else "没有生成回复",
    })

    if kind == "write":
        draft = board.get("draft")
        if not isinstance(draft, dict) or not draft:
            checks.append({"name": "发前检查零错误", "ok": False, "detail": "尚无草稿可供检查"})
        else:
            counts = ((draft.get("review") or {}).get("counts")) or {}
            errors = int(counts.get("error", 0) or 0)
            checks.append({
                "name": "发前检查零错误",
                "ok": errors == 0,
                "detail": "无 error 级命中" if errors == 0 else f"仍有 {errors} 项 error，需人工复核",
            })

    budget_ok = not board.budget_shortfall and not board.token_shortfall
    budget_detail = f"已用 {board.budget.used}/{board.budget.limit}"
    if board.token_budget > 0:
        budget_detail += f"，token {board.tokens['totalTokens']}/{board.token_budget}"
    checks.append({
        "name": "预算未耗尽",
        "ok": budget_ok,
        "detail": budget_detail if budget_ok else f"预算不足：{budget_detail}",
    })

    reasons = [f"{c['name']}：{c['detail']}" for c in checks if not c["ok"]]
    return {"accepted": len(reasons) == 0, "checks": checks, "reasons": reasons}


# ---------------------------------------------------------------- 对外入口


def _steps_from_board(board: TaskBoard) -> list[dict[str, Any]]:
    return [
        {
            "taskId": t.id,
            "kind": t.kind,
            "title": t.title,
            "capability": t.capability,
            "agent": t.claimed_by,
            "role": t.role,
            "status": t.status,
            "summary": t.summary or t.error or t.detail,
            "round": t.round,
            "cost": t.cost,
        }
        for t in board.tasks
    ]


async def run_multi_agent(
    question: str,
    rules: list[dict[str, Any]],
    *,
    history: list[dict[str, Any]] | None = None,
    settings: deepseek.Settings | None = None,
    client: httpx.AsyncClient | None = None,
    session_id: str | None = None,
    brief: str = "",
    max_rounds: int | None = None,
    budget_limit: int | None = None,
    token_budget: int | None = None,
    owner: str | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_token: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """运行一次事件驱动的多 Agent 协作，返回完整结果（含任务板与验收结论）。

    budget_limit 按模型调用次数计费；token_budget 为可选的 token 上限（0/None 走环境变量，
    环境变量也为 0 时不启用），超出后不再派发需要模型调用（cost>0）的后续任务。
    `owner` 为发起者邮箱，写入 runlog 用于运行列表/详情/统计的归属过滤。
    """
    cfg = settings or deepseek.get_settings()
    if not cfg.configured:
        raise deepseek.DeepSeekNotConfigured("未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")
    q = (question or "").strip()
    if not q:
        raise ValueError("问题不能为空")

    saved_draft = None
    if session_id:
        try:
            saved_draft = memory.load_draft(session_id)
        except (ValueError, OSError):
            saved_draft = None

    ctx = RunContext(
        question=q,
        rules=rules,
        settings=cfg,
        client=client,
        session_id=session_id,
        history=history or [],
        brief=brief,
        on_token=on_token,
    )
    resolved_rounds = max_rounds if max_rounds is not None else default_max_rounds()
    resolved_budget = budget_limit if budget_limit is not None else default_budget()
    resolved_token_budget = token_budget if token_budget is not None else default_token_budget()

    def sink(event: dict[str, Any]) -> None:
        # 事件先给调用方（如 SSE 队列），再顺序追加到 JSONL；落盘失败不影响主流程
        if on_event is not None:
            on_event(event)
        runlog.append_event(board.run_id, event)

    board = TaskBoard(
        q,
        budget_limit=resolved_budget,
        token_budget=resolved_token_budget,
        max_tasks=MAX_TASKS,
        history=history or [],
        artifact_validator=artifacts.validate_artifacts,
        on_event=sink,
    )
    agents = _apply_router(build_agents(session_draft=saved_draft), cfg)
    agent_infos = [COORDINATOR_PROFILE.snapshot(), *[a.info() for a in agents]]
    runlog.start_run(
        board.run_id,
        question=q,
        runtime=RUNTIME_NAME,
        model=cfg.model,
        agents=agent_infos,
        budget=resolved_budget,
        max_rounds=resolved_rounds,
        owner=owner or "",
    )
    try:
        outcome = await run_event_driven(
            board,
            agents,
            initial_tasks=[{"kind": "understand", "capability": "understand", "title": "理解用户请求"}],
            on_task_done=_workflow,
            accept=acceptance,
            max_rounds=resolved_rounds,
            context=ctx,
            task_timeout=default_task_timeout(),
            max_attempts=default_task_attempts(),
        )
    except Exception as exc:  # 运行期异常也要留下收尾汇总，便于复盘
        runlog.finish_run(
            board.run_id,
            {
                "accepted": False,
                "error": str(exc) or exc.__class__.__name__,
                "rounds": board.round,
                "budget": board.budget.snapshot(),
                "tokens": dict(board.tokens),
                "usage": list(board.usage),
                "durationMs": int(board.events[-1]["at"]) if board.events else 0,
                "model": cfg.model,
                "intent": {},
                "vetoed": board.vetoed,
            },
        )
        raise

    intent = board.get("intent") or {}
    kind = str(intent.get("kind") or "chat")
    veto = outcome.get("veto") or {}
    veto_kind = str(veto.get("kind") or "")
    draft = board.get("draft") if isinstance(board.get("draft"), dict) else None
    plan = board.get("plan") if isinstance(board.get("plan"), dict) else None
    reply = board.get("reply") or {}
    answer = str(reply.get("answer") or "")

    if veto_kind == "safety.input":
        answer = f"该请求未通过输入安全审查：{veto.get('reason', '')}。已停止处理，未调用模型。"
    elif veto_kind == "safety.output":
        answer = f"生成结果未通过输出安全审查：{veto.get('reason', '')}。已拦截，未下发草稿。"
        draft = None
        plan = None
    elif not answer.strip():
        reasons = (outcome.get("acceptance") or {}).get("reasons") or []
        answer = "本次多 Agent 协作未能产出最终回复" + ("：" + "；".join(reasons) if reasons else "。")

    # 成稿成功后写回会话草稿，之后切回单 Agent 助手也能直接对这篇改稿/配图/导出
    if session_id and kind == "write" and draft is not None and veto_kind != "safety.output":
        try:
            memory.save_draft(
                session_id,
                str(draft.get("topic") or q),
                str(((draft.get("style") or {}).get("id")) or "auto"),
                str(((draft.get("platform") or {}).get("id")) or "wechat"),
                draft,
            )
        except (ValueError, OSError):
            pass

    duration_ms = int(board.events[-1]["at"]) if board.events else 0
    result: dict[str, Any] = {
        "answer": answer.strip(),
        "accepted": bool(outcome.get("accepted")),
        "acceptance": outcome.get("acceptance") or {},
        "intent": intent,
        "runtime": RUNTIME_NAME,
        "model": cfg.model,
        "runId": outcome.get("runId"),
        "rounds": outcome.get("rounds"),
        "budget": outcome.get("budget"),
        "tokenBudget": {"used": board.tokens["totalTokens"], "limit": resolved_token_budget},
        "tokens": dict(board.tokens),
        "usage": list(board.usage),
        "durationMs": duration_ms,
        "agents": agent_infos,
        "steps": _steps_from_board(board),
        "board": outcome.get("snapshot") or board.summary(),
    }
    if draft is not None:
        result["draft"] = draft
    if plan is not None:
        result["plan"] = plan
    runlog.finish_run(
        board.run_id,
        {
            "accepted": bool(outcome.get("accepted")),
            "error": None,
            "rounds": outcome.get("rounds"),
            "budget": outcome.get("budget"),
            "tokenBudget": {"used": board.tokens["totalTokens"], "limit": resolved_token_budget},
            "tokens": dict(board.tokens),
            "usage": list(board.usage),
            "durationMs": duration_ms,
            "model": cfg.model,
            "intent": {"kind": kind, "label": str(intent.get("label") or "")},
            "vetoed": bool(outcome.get("vetoed")),
            "veto": outcome.get("veto"),
            "answerLength": len(answer.strip()),
        },
    )
    return result


async def run_multi_agent_stream(
    question: str,
    rules: list[dict[str, Any]],
    *,
    history: list[dict[str, Any]] | None = None,
    settings: deepseek.Settings | None = None,
    client: httpx.AsyncClient | None = None,
    session_id: str | None = None,
    brief: str = "",
    max_rounds: int | None = None,
    budget_limit: int | None = None,
    token_budget: int | None = None,
    owner: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """流式版本：meta → 任务板事件 + 回复增量 token → acceptance → done。

    调度在后台任务里跑，事件经队列实时吐出；闲聊回复走模型流式调用，
    逐片产出 `token` 事件（text 字段），其余确定性回复在 done 一次给出。
    """
    cfg = settings or deepseek.get_settings()
    if not cfg.configured:
        raise deepseek.DeepSeekNotConfigured("未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥")

    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    def emit(event: dict[str, Any]) -> None:
        queue.put_nowait(event)

    def on_token(piece: str) -> None:
        queue.put_nowait({"type": "token", "text": piece})

    async def driver() -> None:
        try:
            result = await run_multi_agent(
                question,
                rules,
                history=history,
                settings=cfg,
                client=client,
                session_id=session_id,
                brief=brief,
                max_rounds=max_rounds,
                budget_limit=budget_limit,
                token_budget=token_budget,
                owner=owner,
                on_event=emit,
                on_token=on_token,
            )
        except Exception as exc:  # 运行期异常转 error 事件，由端点/前端展示
            queue.put_nowait({"type": "error", "message": str(exc) or exc.__class__.__name__})
        else:
            queue.put_nowait({"type": "done", "result": result})
        finally:
            queue.put_nowait(None)

    yield {
        "type": "meta",
        "runtime": RUNTIME_NAME,
        "model": cfg.model,
        "models": default_model_router(cfg).snapshot(),
        "agents": registered_agents(cfg),
        "maxRounds": max_rounds if max_rounds is not None else default_max_rounds(),
        "budget": budget_limit if budget_limit is not None else default_budget(),
        "tokenBudget": token_budget if token_budget is not None else default_token_budget(),
    }
    task = asyncio.create_task(driver())
    try:
        while True:
            item = await queue.get()
            if item is None:
                break
            yield item
    finally:
        if not task.done():
            task.cancel()
        with contextlib.suppress(BaseException):
            await task


def registry() -> dict[str, Any]:
    """GET /api/agents 的返回：运行时名称、默认预算/轮次、Agent 注册表与模型路由。"""
    try:
        models = default_model_router(deepseek.get_settings()).snapshot()
    except Exception:
        models = {}
    return {
        "runtime": RUNTIME_NAME,
        "budget": default_budget(),
        "tokenBudget": default_token_budget(),
        "maxRounds": default_max_rounds(),
        "maxTasks": MAX_TASKS,
        "agents": registered_agents(),
        "models": models,
    }


__all__ = [
    "RUNTIME_NAME",
    "acceptance",
    "build_agents",
    "build_answer",
    "default_model_router",
    "detect_intent",
    "registered_agents",
    "registry",
    "run_multi_agent",
    "run_multi_agent_stream",
]
