"""请求 / 响应模型。

字段用 camelCase（ruleId / ruleCount），与前端 types.ts 的 Issue 对齐，
省掉前端一层字段名转换。
"""

from typing import Any

from pydantic import BaseModel, Field

# 引擎原始严重级别（checker.py）：error / warn / info。
# 前端只有 error | warning 两档，映射关系：warn→warning，info→warning（但 counts 保留原始分档）。
Severity = str


class RuleOut(BaseModel):
    id: str
    category: str
    severity: str
    type: str
    desc: str
    suggestion: str = ""
    source: str
    file: str


class RulesResponse(BaseModel):
    total: int
    skipped: list[str] = Field(default_factory=list)
    rules: list[RuleOut]


class ReviewRequest(BaseModel):
    content: str = Field(min_length=1, max_length=200_000, description="稿件正文（纯文本）")
    mode: str = Field(
        default="submission",
        pattern="^(submission|archive)$",
        description="submission=投稿校验（默认，全量规则）；archive=档案检索（跳过投稿格式规则）",
    )


class Finding(BaseModel):
    key: str = Field(description="稳定 key：ruleId@line，同规则同行多次命中时追加 -2/-3 去重")
    ruleId: str
    severity: Severity
    line: int
    message: str
    excerpt: str
    suggestion: str = ""
    hit: str = Field(default="", description="精确命中文本（原文子串），供前端给任意稿件标红；行级规则为整行")


class Counts(BaseModel):
    total: int
    error: int
    warn: int
    info: int


class ReviewResponse(BaseModel):
    findings: list[Finding]
    counts: Counts
    ruleCount: int


class ReviewFileResponse(BaseModel):
    """docx 文件校验结果：提取文本 + 命中 + 可下载的 Markdown 报告。"""

    filename: str
    text: str
    findings: list[Finding]
    counts: Counts
    ruleCount: int
    report: str


class ChatMessage(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(min_length=1, max_length=8000)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000, description="用户本轮提问")
    history: list[ChatMessage] = Field(default_factory=list, description="最近若干轮对话")


class ChatSource(BaseModel):
    ref: str = Field(description="片段编号，如 S1 / A1，供模型回答引用")
    kind: str = Field(description="rule=规范 / archive=档案")
    title: str
    detail: str


class ChatResponse(BaseModel):
    answer: str
    sources: list[ChatSource]
    model: str


class AgentRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000, description="用户本轮提问")
    history: list[ChatMessage] = Field(default_factory=list, description="最近若干轮对话（无 sessionId 时的兜底）")
    sessionId: str | None = Field(
        default=None,
        max_length=64,
        pattern=r"^[A-Za-z0-9_-]*$",
        description="会话 ID；提供后由服务端持久化对话记忆，刷新页面可续聊",
    )


class AgentStep(BaseModel):
    """一次工具调用及其结构化结果，供前端展示 Agent 的执行轨迹。"""

    tool: str
    args: dict
    result: dict
    callId: str = ""


class AgentResponse(BaseModel):
    answer: str
    steps: list[AgentStep]
    model: str
    usedTools: list[str]
    truncated: bool = False


class SessionSummary(BaseModel):
    """会话列表项：标题、归属、用户轮数、摘要预览与更新时间。"""

    id: str
    title: str
    owner: str | None = None
    turns: int
    preview: str = ""
    updatedAt: str = ""


class SessionListResponse(BaseModel):
    total: int
    items: list[SessionSummary]


class SessionTurn(BaseModel):
    role: str
    content: str


class SessionDetail(BaseModel):
    """会话详情：完整轮次（窗口内）与压缩摘要 brief。"""

    id: str
    title: str
    owner: str | None = None
    turns: list[SessionTurn]
    brief: str = ""
    updatedAt: str = ""


class SessionRenameRequest(BaseModel):
    title: str = Field(min_length=1, max_length=80)


class ComposeRequest(BaseModel):
    topic: str = Field(min_length=2, max_length=400, description="文章选题或写作要求")
    platform: str = Field(
        default="wechat",
        description="发布平台：wechat 微信公众号 / xhs 小红书（共用同一检索库，仅输出格式不同）",
    )
    style: str = Field(
        default="auto",
        description=(
            "文体：auto（按选题判定）/ 公众号 news 新闻动态、celebration 喜讯捷报、speech 致辞讲稿"
            " / 小红书 note 校园笔记、flash 成果速报"
        ),
    )
    wordLimit: int | None = Field(
        default=None, ge=20, le=2000,
        description="可选：用户要求的正文字数（如对话页的字数输入框）；不传则从选题文案里解析",
    )


class ComposeArticle(BaseModel):
    title: str
    lead: str
    sections: list[dict]
    imageSuggestions: list[dict]
    tags: list[str] = Field(default_factory=list, description="小红书话题标签，公众号为空")


class ComposeSource(BaseModel):
    ref: str
    kind: str
    text: str
    file: str
    line: int


class ComposeCitationReport(BaseModel):
    cited: list[ComposeSource]
    uncitedParagraphs: int
    invalidCites: list[str]
    paragraphCount: int
    grounded: bool
    # grounded=全部段落有据；general=含无引用段落（语料未覆盖，通识撰写需核对）
    mode: str = "grounded"
    generalParagraphs: int = 0
    retrievalMode: str = "grounded"


class ComposeReview(BaseModel):
    counts: dict
    findings: list[dict]


class ComposeFigure(BaseModel):
    """从往期推文里挑出的真实配图（不是模型编的配图建议）。"""

    id: str
    url: str
    caption: str
    kind: str = Field(description="scene 实景 / crowd 合影 / chart 图表截图 / poster 海报长图")
    width: int
    height: int
    sourceTitle: str = Field(description="图片来源的往期推文标题")
    sourcePublished: str
    sectionIndex: int = Field(description="建议插在第几节（0 起）")
    sectionHeading: str
    score: float
    weak: bool = Field(description="true 表示只靠来源文章相关、图注对不上，需人工确认")


class ComposeResponse(BaseModel):
    topic: str
    article: ComposeArticle
    markdown: str
    html: str = Field(default="", description="可直接粘进公众号编辑器的内联样式 HTML 片段")
    plain: str = Field(default="", description="小红书纯文本（标题 + 正文 + 话题标签），可直接粘贴")
    platform: dict = Field(default_factory=dict, description="{id, name}：本次成稿面向的平台")
    sources: list[ComposeSource]
    rules: list[dict]
    meta: dict
    citations: ComposeCitationReport
    review: ComposeReview
    style: dict
    figures: list[ComposeFigure] = Field(default_factory=list)
    model: str


class ReviseRequest(BaseModel):
    """改稿请求：前端把上一版成稿连同素材编号一起回传，服务端无状态。

    sources / rules 必须原样带回，否则正文里的 [A#] 会失去指向。
    """

    topic: str = Field(default="", max_length=400, description="原选题，用于回显")
    instruction: str = Field(min_length=1, max_length=300, description="这次的修改要求")
    article: dict = Field(description="当前草稿结构（title/lead/sections/imageSuggestions/tags）")
    sources: list[ComposeSource] = Field(default_factory=list)
    rules: list[dict] = Field(default_factory=list)
    platform: str = Field(
        default="wechat",
        description="沿用成稿时的平台（wechat / xhs），避免改稿跑平台",
    )
    style: str = Field(
        default="auto",
        description="沿用成稿时的文体 id（公众号 news/celebration/speech，小红书 note/flash），避免改稿跑文体",
    )
    sectionIndex: int | None = Field(
        default=None,
        ge=0,
        description="只重写第几节（从 0 开始）；不传则整篇改稿",
    )


class ReviseResponse(ComposeResponse):
    instruction: str


class OutlineRequest(ComposeRequest):
    """只生成大纲（不调成稿模型），用于「先看大纲 → 确认 → 再成稿」。"""


class OutlineReviseRequest(ComposeRequest):
    """按用户要求改大纲（不写正文）。"""

    outline: dict = Field(description="当前大纲")
    instruction: str = Field(min_length=1, max_length=400, description="修改要求")


class PipelineRequest(ComposeRequest):
    """一键流水线请求：比普通成稿多一个「是否自动修订」开关。"""

    autoRevise: bool = Field(
        default=True, description="发前检查有 error 时是否自动修订一轮"
    )
    useOutline: bool = Field(
        default=False, description="预览开关：先规划大纲，再按大纲成稿（失败自动降级）"
    )
    outlineAboveChars: int | None = Field(
        default=None, ge=0,
        description="按字数阈值自动启用大纲：公众号且字数要求 > 该值时启用（null 关闭）；显式 useOutline=true 时始终启用",
    )
    confirmedOutline: dict | None = Field(
        default=None,
        description="用户确认/改过的大纲（{title, lead, sections:[{heading, points, src}]}）：传入后跳过自动规划，按此大纲成稿",
    )


# ---------- skill：内容策划 / 新闻稿 / 校长致辞 ----------


class SkillPlanRequest(BaseModel):
    """内容策划：按节点给选题清单。"""

    node: str = Field(min_length=1, max_length=40, description="节点：开学/毕业/招生/五一/十一/圣诞/校庆/科研/活动等")
    period: str = Field(default="", max_length=60, description="档期，如「2026-12」「2027 年春季」")
    platform: str = Field(default="wechat", pattern="^(wechat|xhs)$", description="发布平台")
    count: int = Field(default=5, ge=1, le=12, description="选题条数")
    focus: str = Field(default="", max_length=200, description="侧重方向或补充要求")


class SkillNewsRequest(BaseModel):
    """新闻稿：谁、在何时何地做了什么。"""

    who: str = Field(min_length=1, max_length=200, description="人物/主体")
    what: str = Field(min_length=1, max_length=400, description="做了什么/发生了什么事")
    when: str = Field(default="", max_length=60, description="时间")
    where: str = Field(default="", max_length=60, description="地点")
    result: str = Field(default="", max_length=200, description="成果/亮点")
    background: str = Field(default="", max_length=400, description="背景/补充")
    requirements: str = Field(default="", max_length=200, description="其他写作要求")
    platform: str = Field(default="wechat", pattern="^(wechat|xhs)$", description="新闻稿目前只支持 wechat")


class SkillRunRequest(BaseModel):
    """按注册名动态执行 skill；params 为对应 skill 的入参。"""

    skill: str = Field(min_length=1, max_length=80, description="注册表里的 skill name")
    params: dict = Field(default_factory=dict, description="skill 入参")


class SkillSpeechRequest(BaseModel):
    """校长致辞：绑定具体活动内容的致辞草稿。"""

    occasion: str = Field(min_length=1, max_length=60, description="场合：开学典礼/毕业典礼/签约/揭牌/论坛/校庆等")
    event: str = Field(default="", max_length=120, description="活动名称或主题")
    speaker: str = Field(default="校长", max_length=40, description="讲话人职务")
    speakerName: str = Field(default="", max_length=40, description="讲话人姓名（可空）")
    date: str = Field(default="", max_length=40, description="时间")
    place: str = Field(default="", max_length=80, description="地点")
    audience: str = Field(default="", max_length=120, description="听众")
    highlights: str = Field(default="", max_length=400, description="要提到的活动亮点/学校进展")
    length: str = Field(default="", max_length=40, description="篇幅要求，如「1200 字」「8 分钟」")
    requirements: str = Field(default="", max_length=200, description="其他要求")


class ArchiveArticle(BaseModel):
    """往期公众号推文条目：元数据来自抓取记录，摘要来自入库正文。"""
    title: str
    url: str
    published: str
    month: str
    file: str
    excerpt: str
    chars: int
    images: int


class ArchiveMonth(BaseModel):
    month: str
    count: int


class ArchiveResponse(BaseModel):
    total: int
    months: list[ArchiveMonth]
    articles: list[ArchiveArticle]
    query: str = ""
    month: str = ""


class ArchiveArticleResponse(BaseModel):
    title: str
    published: str
    url: str
    file: str
    text: str
    truncated: bool = False


class FeedbackRequest(BaseModel):
    """成稿反馈：对某一版稿件点👍/👎。"""

    rating: str = Field(description="up=👍 可用 / down=👎 不可用")
    title: str = Field(default="", max_length=200, description="稿件标题")
    platform: str = Field(default="", max_length=20, description="wechat / xhs")
    style: str = Field(default="", max_length=40, description="文体 id")
    mode: str = Field(default="", max_length=20, description="grounded / general")
    sessionId: str = Field(default="", max_length=64, description="所属会话")
    instruction: str = Field(default="", max_length=200, description="若有，说明这条反馈针对的修改指令")
    note: str = Field(default="", max_length=500, description="可选：为什么好/不好")


class FeedbackResponse(BaseModel):
    """反馈落盘结果。"""

    id: str
    at: str
    rating: str


class FeedbackSummary(BaseModel):
    total: int
    up: int
    down: int
    upRate: float
    byPlatform: dict
    byMode: dict


class SaveFinalRequest(BaseModel):
    """把某一版成稿保存为最终版（可发布版）。"""

    topic: str = Field(default="", max_length=400)
    title: str = Field(default="", max_length=200)
    platform: str = Field(default="wechat", max_length=20)
    style: str = Field(default="auto", max_length=40)
    mode: str = Field(default="", max_length=20)
    article: dict = Field(description="成稿结构 title/lead/sections/imageSuggestions")
    markdown: str = Field(default="")
    plain: str = Field(default="")
    sources: list[ComposeSource] = Field(default_factory=list)


class FinalVersion(BaseModel):
    id: str
    at: str
    topic: str = ""
    title: str = ""
    platform: str = ""
    style: str = ""
    mode: str = ""


class FinalListResponse(BaseModel):
    total: int
    items: list[FinalVersion]


class FinalDetail(FinalVersion):
    article: dict
    markdown: str = ""
    plain: str = ""
    sources: list[ComposeSource] = Field(default_factory=list)


# ---------- 登录（邮箱验证码）----------


class AuthCodeRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254, description="登录邮箱")


class AuthCodeResponse(BaseModel):
    sent: bool
    cooldown: int = 60
    dev_code: str | None = Field(default=None, description="仅开发环境返回，用于本地联调")


class AuthVerifyRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    code: str = Field(min_length=4, max_length=8)


class AuthSession(BaseModel):
    email: str
    role: str = "editor"
    token: str
    expiresAt: int
    dev: bool = False


class AuthMeResponse(BaseModel):
    email: str
    role: str = "editor"


class UserOut(BaseModel):
    email: str
    role: str
    createdAt: str = ""
    lastLoginAt: str | None = None


class UserListResponse(BaseModel):
    total: int
    users: list[UserOut]


class UserRoleRequest(BaseModel):
    role: str = Field(description="目标角色：admin / editor / viewer")


# ---------- destructive 工具调用审批（T1.3，审批单存 audit 表）----------


class ApprovalOut(BaseModel):
    id: str
    at: str = ""
    principal: str = ""
    role: str = ""
    tool: str = ""
    risk: str = "destructive"
    status: str
    argsDigest: str = ""
    argsSummary: dict = Field(default_factory=dict)
    requestedAt: str = ""
    expiresAt: str = ""
    decidedBy: str | None = None
    decidedAt: str | None = None
    reason: str = ""
    consumedAt: str | None = None


class ApprovalListResponse(BaseModel):
    total: int
    items: list[ApprovalOut]


class ApprovalDecisionRequest(BaseModel):
    reason: str = Field(default="", max_length=500, description="审批意见 / 驳回原因（可选）")


# ---------- 审计管理（T1.2，数据来自 audit 表）----------


class AuditEventOut(BaseModel):
    id: str
    at: str = ""
    actor: str = ""
    action: str = ""
    targetType: str = ""
    targetId: str = ""
    risk: str = ""
    status: str = ""
    detail: dict = Field(default_factory=dict)


class AuditListResponse(BaseModel):
    total: int
    items: list[AuditEventOut]


# ---------- 知识库在线运维（T1.4）----------


class KbDocSummary(BaseModel):
    name: str
    scope: str = "public"
    title: str = ""
    bytes: int = 0
    chars: int = 0
    lines: int = 0
    updatedAt: str = ""


class KbDocListResponse(BaseModel):
    total: int
    items: list[KbDocSummary]


class KbDocDetail(KbDocSummary):
    content: str = ""


class KbDocSaveRequest(BaseModel):
    content: str = Field(min_length=1, max_length=600_000, description="文档正文（UTF-8 文本）")


class KbDocSaveResponse(BaseModel):
    name: str
    action: str
    scope: str = "public"
    bytes: int = 0
    chars: int = 0
    lines: int = 0
    chunks: int = 0
    operationId: str = ""
    durationMs: float = 0.0


class KbRebuildRequest(BaseModel):
    warmVectors: bool = Field(default=True, description="是否顺带重建本地向量索引")


class KbRebuildResponse(BaseModel):
    docs: int = 0
    publicDocs: int = 0
    chunks: int = 0
    dense: bool = False
    scopes: dict = Field(default_factory=dict)
    removedIndexFiles: int = 0
    indexDir: str = ""
    operationId: str = ""
    durationMs: float = 0.0


class KbSnapshotOut(BaseModel):
    id: str
    createdAt: str = ""
    createdBy: str = ""
    label: str = ""
    files: int = 0
    bytes: int = 0
    error: str = ""


class KbSnapshotListResponse(BaseModel):
    total: int
    items: list[KbSnapshotOut]


class KbSnapshotCreateRequest(BaseModel):
    label: str = Field(default="", max_length=200, description="快照备注（可选）")


class KbSnapshotCreateResponse(BaseModel):
    snapshotId: str
    label: str = ""
    files: int = 0
    bytes: int = 0
    createdAt: str = ""
    operationId: str = ""
    durationMs: float = 0.0


class KbRollbackResponse(BaseModel):
    snapshotId: str
    restored: int = 0
    removed: int = 0
    backupSnapshotId: str = ""
    docs: int = 0
    operationId: str = ""
    durationMs: float = 0.0


class KbOperationOut(BaseModel):
    id: str
    action: str = ""
    target: str = ""
    actor: str = ""
    status: str = ""
    createdAt: str = ""
    finishedAt: str = ""
    durationMs: float = 0.0
    result: dict = Field(default_factory=dict)
    error: str = ""


class KbOperationListResponse(BaseModel):
    total: int
    items: list[KbOperationOut]


class MaintenanceRunRequest(BaseModel):
    """手动触发数据保留清理：dryRun 只统计不删除；targets 留空表示全部目标。"""

    dryRun: bool = False
    targets: list[str] | None = None


class MaintenanceRunResponse(BaseModel):
    startedAt: str = ""
    durationMs: float = 0.0
    dryRun: bool = False
    actor: str = ""
    policy: dict[str, Any] = Field(default_factory=dict)
    results: dict[str, Any] = Field(default_factory=dict)


class MaintenanceBackupRequest(BaseModel):
    label: str = Field(default="", max_length=80)
    keep: int = Field(default=10, ge=0, le=1000)


class MaintenanceBackupResponse(BaseModel):
    path: str = ""
    backend: str = ""
    bytes: int = 0
    createdAt: str = ""
    tables: dict[str, int] = Field(default_factory=dict)
    pruned: list[str] = Field(default_factory=list)


class ExportDocxRequest(BaseModel):
    """校稿台「导出 docx」：把当前稿件文本写成 Word 文件。"""

    content: str = Field(min_length=1, max_length=200_000, description="稿件正文")
    title: str = Field(default="", max_length=200, description="可选标题，写到文档开头")


# ---------- 草稿（按登录用户隔离持久化） ----------


class DraftItem(BaseModel):
    """一篇草稿：id / 时间戳 / 选题 / 完整成稿结果（与前端 ComposeResult 同构）。"""

    id: str = Field(min_length=1, max_length=64)
    at: int = Field(default=0, ge=0)
    topic: str = Field(default="", max_length=400)
    result: dict = Field(description="成稿结果（ComposeResult 结构，原样存取）")


class DraftListResponse(BaseModel):
    total: int
    items: list[DraftItem]


class DraftsSaveRequest(BaseModel):
    """整份覆盖该用户的草稿列表（前端以「本地列表 ± 本次改动」整体提交）。"""

    drafts: list[DraftItem] = Field(default_factory=list, max_length=20)


# ---------- 运行追踪（Run / Step Trace） ----------


class TraceStep(BaseModel):
    id: str = ""
    label: str = ""
    detail: str = ""
    at: int = 0
    ms: int = 0


class TraceRun(BaseModel):
    """一次流水线运行的摘要（列表页用）。"""

    runId: str
    at: int = 0
    topic: str = ""
    platform: str = "wechat"
    style: str = "auto"
    ok: bool = False
    error: str | None = None
    stepCount: int = 0
    totalMs: int = 0
    finalCounts: dict | None = None


class TraceListResponse(BaseModel):
    total: int
    items: list[TraceRun]


# ---------- 任务队列（批量成稿） ----------


class JobCreateRequest(BaseModel):
    """一次提交一批选题后台排队成稿。"""

    topics: list[str] = Field(min_length=1, max_length=10, description="选题列表，1–10 条")
    platform: str = Field(default="wechat", description="发布平台：wechat / xhs")
    style: str = Field(default="auto", description="文体，默认 auto")
    autoRevise: bool = Field(default=True, description="发前检查有 error 时是否自动修订一轮")
    wordLimit: int | None = Field(
        default=None, ge=20, le=2000,
        description="可选：整批统一的字数要求（不传则每条从选题文案解析）",
    )


class JobCreateResponse(BaseModel):
    id: str
    status: str
    items: list[dict] = Field(default_factory=list)
    replayed: bool = Field(default=False, description="幂等命中：返回的是已存在任务")


class JobItem(BaseModel):
    topic: str
    status: str
    runId: str | None = None
    draftId: str | None = None


class JobSummary(BaseModel):
    id: str
    topics: int
    platform: str
    status: str
    counts: dict = Field(default_factory=dict)
    createdAt: str = ""


class JobDetail(BaseModel):
    id: str
    platform: str = "wechat"
    style: str = "auto"
    status: str
    createdAt: str = ""
    items: list[dict] = Field(default_factory=list)


class JobListResponse(BaseModel):
    total: int
    items: list[JobSummary]


class JobRetryResponse(BaseModel):
    id: str
    status: str
    requeued: int


class JobResumeResponse(BaseModel):
    id: str
    status: str
    resumed: int


class DeadLetterItem(BaseModel):
    jobId: str
    index: int
    topic: str
    attempts: int = 0
    error: str = ""
    deadAt: str = ""


class DeadLetterListResponse(BaseModel):
    total: int
    items: list[DeadLetterItem]


class AgentInfo(BaseModel):
    """多 Agent 注册表里一个 Agent 的能力声明。"""

    name: str
    role: str
    description: str
    capabilities: list[str]
    cost: int
    priority: int
    model: str = ""
    temperature: float | None = None
    maxTokens: int | None = None


class AgentsResponse(BaseModel):
    runtime: str
    budget: int
    tokenBudget: int = 0
    maxRounds: int
    maxTasks: int
    agents: list[AgentInfo]
    models: dict = Field(default_factory=dict)


class MultiAgentResponse(BaseModel):
    """一次事件驱动多 Agent 协作的完整结果（含任务板与最终验收）。"""

    answer: str
    accepted: bool
    acceptance: dict
    intent: dict
    runtime: str
    model: str
    runId: str | None = None
    rounds: int | None = None
    budget: dict
    tokenBudget: dict = Field(default_factory=dict)
    tokens: dict = Field(default_factory=dict)
    usage: list[dict] = Field(default_factory=list)
    durationMs: int = 0
    agents: list[AgentInfo]
    steps: list[dict]
    board: dict
    draft: dict | None = None
    plan: dict | None = None


class RunSummary(BaseModel):
    """一次多 Agent 运行的摘要（列表页用）。"""

    runId: str
    at: int = 0
    question: str = ""
    runtime: str = ""
    model: str = ""
    accepted: bool = False
    error: str | None = None
    rounds: int = 0
    durationMs: int = 0
    tokens: dict = Field(default_factory=dict)
    intentKind: str = ""
    eventCount: int = 0


class RunListResponse(BaseModel):
    total: int
    items: list[RunSummary]


class RunStatsResponse(BaseModel):
    """多 Agent 运行聚合指标（/api/runs/stats）。"""

    totalRuns: int = 0
    acceptedRuns: int = 0
    acceptanceRate: float = 0.0
    vetoedRuns: int = 0
    unfinishedRuns: int = 0
    avgRounds: float = 0.0
    avgDurationMs: int = 0
    tokens: dict = Field(default_factory=dict)
    byAgent: dict = Field(default_factory=dict)
    byModel: dict = Field(default_factory=dict)
    byIntent: dict = Field(default_factory=dict)
    eventCount: int = 0
