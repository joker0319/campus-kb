import type { Issue, RuleId, Severity } from '../types';
import { authFetch } from './auth';

/** 后端 POST /api/review 的响应（见 campus-kb/api/schemas.py） */
interface ApiFinding {
  key: string;
  ruleId: string;
  severity: string;
  line: number;
  message: string;
  excerpt: string;
  suggestion: string;
  hit: string;
}

interface ApiReviewResponse {
  findings: ApiFinding[];
  counts: { total: number; error: number; warn: number; info: number };
  ruleCount: number;
}

export interface ReviewResult {
  issues: readonly Issue[];
  rawCounts: ApiReviewResponse['counts'];
  ruleCount: number;
  durationMs: number;
}

/** 引擎三档严重度 → 前端两档；counts 保留原始分档，只有 Issue 需要收敛 */
export function toSeverity(s: string): Severity {
  return s === 'error' ? 'error' : 'warning';
}

/** 把后端 finding 映射为前端 Issue；key 由后端生成，前端不重算（避免去重规则打架） */
export function toIssue(f: ApiFinding): Issue {
  return {
    key: f.key,
    ruleId: f.ruleId as RuleId,
    severity: toSeverity(f.severity),
    line: f.line,
    message: f.message,
    fix: f.suggestion || '以规范原文为准',
    hit: f.hit || '',
  };
}

/** 调真实校验接口。失败时抛错，由 hook 呈现错误态，不使用假数据兜底。 */
export async function postReview(
  content: string,
  mode: 'submission' | 'archive' = 'submission',
  signal?: AbortSignal,
): Promise<ReviewResult> {
  const started = performance.now();
  const r = await fetch('/api/review', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content, mode }),
    signal,
  });
  if (!r.ok) throw new Error(`校验接口返回 ${r.status}`);
  const data = (await r.json()) as ApiReviewResponse;
  return {
    issues: data.findings.map(toIssue),
    rawCounts: data.counts,
    ruleCount: data.ruleCount,
    durationMs: Math.round(performance.now() - started),
  };
}

/** 后端 POST /api/review-file 的响应（见 campus-kb/api/schemas.py） */
interface ApiReviewFileResponse {
  filename: string;
  text: string;
  findings: ApiFinding[];
  counts: ApiReviewResponse['counts'];
  ruleCount: number;
  report: string;
}

export interface ReviewFileResult {
  filename: string;
  /** 从 docx 提取出的正文，行号与后端命中保持一致 */
  text: string;
  issues: readonly Issue[];
  rawCounts: ApiReviewResponse['counts'];
  ruleCount: number;
  /** 后端生成的 Markdown 报告，供前端下载 */
  report: string;
  durationMs: number;
}

/** 上传 docx：后端提取正文 + 校验 + 生成 Markdown 报告。失败时抛错，不用假数据兜底。 */
export async function reviewFile(file: File, signal?: AbortSignal): Promise<ReviewFileResult> {
  const started = performance.now();
  const form = new FormData();
  form.append('file', file);
  const r = await fetch('/api/review-file', { method: 'POST', body: form, signal });
  if (!r.ok) throw new Error(`文件校验接口返回 ${r.status}`);
  const data = (await r.json()) as ApiReviewFileResponse;
  return {
    filename: data.filename,
    text: data.text,
    issues: data.findings.map(toIssue),
    rawCounts: data.counts,
    ruleCount: data.ruleCount,
    report: data.report,
    durationMs: Math.round(performance.now() - started),
  };
}

/** POST /api/chat 的请求与响应（见 campus-kb/api/schemas.py） */
export interface ChatTurn {
  readonly role: 'user' | 'assistant';
  readonly content: string;
}

export interface ChatSource {
  readonly ref: string;
  readonly kind: string;
  readonly title: string;
  readonly detail: string;
}

export interface ChatResult {
  readonly answer: string;
  readonly sources: readonly ChatSource[];
  readonly model: string;
}

/** AI 问答：把最近若干轮对话带上，后端检索知识库后交给 DeepSeek。 */
export async function postChat(
  message: string,
  history: readonly ChatTurn[] = [],
  signal?: AbortSignal,
): Promise<ChatResult> {
  const r = await authFetch('/api/chat', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ message, history }),
    signal,
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `AI 问答接口返回 ${r.status}`);
  }
  return (await r.json()) as ChatResult;
}

/** POST /api/agent 的工具轨迹与结果（见 campus-kb/api/schemas.py） */
export interface AgentStep {
  readonly tool: string;
  readonly args: Record<string, string>;
  readonly result: {
    readonly kind: string;
    readonly items?: readonly Record<string, unknown>[];
    readonly changes?: readonly Record<string, unknown>[];
    readonly total?: number;
    readonly counts?: { total: number; error: number; warn: number; info: number };
    readonly keyword?: string;
    readonly query?: string;
    /** 选题参谋：月份/主题范围 */
    readonly scope?: string;
    readonly scanned?: number;
    readonly retriedWith?: string;
    /** 成稿类工具：kind 为 draft / revised / figures / export */
    readonly title?: string;
    readonly lead?: string;
    readonly mode?: string;
    readonly style?: { readonly label?: string; readonly id?: string };
    readonly paragraphCount?: number;
    readonly generalParagraphs?: number;
    readonly sourceCount?: number;
    readonly review?: { readonly total?: number; readonly error?: number; readonly warn?: number };
    readonly article?: Record<string, unknown>;
    readonly markdown?: string;
    /** 小红书纯文本（标题 + 正文 + 标签），公众号为空 */
    readonly plain?: string;
    /** 成稿平台：wechat / xhs */
    readonly platform?: { readonly id: string; readonly name: string };
    readonly tags?: readonly string[];
    readonly format?: string;
    readonly content?: string;
    readonly length?: number;
    readonly instruction?: string;
  };
  readonly callId: string;
}

export interface AgentResult {
  readonly answer: string;
  readonly steps: readonly AgentStep[];
  readonly model: string;
  readonly usedTools: readonly string[];
  readonly truncated: boolean;
}

/** Agent 对话：模型自选工具，工具在后端确定性执行；失败时透传后端 detail。 */
export async function postAgent(
  message: string,
  history: readonly ChatTurn[] = [],
  signal?: AbortSignal,
): Promise<AgentResult> {
  const r = await authFetch('/api/agent', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ message, history }),
    signal,
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `Agent 接口返回 ${r.status}`);
  }
  return (await r.json()) as AgentResult;
}

export interface AgentStreamHandlers {
  /** 首帧：本次使用的模型名 */
  onMeta?: (model: string) => void;
  /** 工具开始执行（成稿可能耗时较久，先给用户一个进行中提示） */
  onToolStart?: (tool: string, args: Record<string, string>) => void;
  /** 一次工具执行完成，index 为本轮轨迹序号（从 0 开始） */
  onStep?: (step: AgentStep, index: number) => void;
  /** 最终回答的文本增量 */
  onDelta?: (text: string) => void;
}

type AgentStreamEvent = {
  type?: string;
  model?: string;
  tool?: string;
  args?: Record<string, string>;
  step?: AgentStep;
  text?: string;
  result?: AgentResult;
  message?: string;
};

/** 清空服务端对话记忆；前端「新对话」时调用，失败不影响本地开启新会话。 */
export async function clearAgentMemory(sessionId: string): Promise<void> {
  const r = await authFetch(`/api/agent/memory/${encodeURIComponent(sessionId)}`, {
    method: 'DELETE',
  });
  if (!r.ok) throw new Error(`清空会话记忆失败：${r.status}`);
}

// ---------- 会话管理（T2.3，配合 T0.5 归属） ----------

export interface SessionSummaryItem {
  readonly id: string;
  readonly title: string;
  readonly owner: string | null;
  readonly turns: number;
  readonly preview: string;
  readonly updatedAt: string;
}

export interface SessionListResult {
  readonly total: number;
  readonly items: readonly SessionSummaryItem[];
}

export interface SessionDetail {
  readonly id: string;
  readonly title: string;
  readonly owner: string | null;
  readonly turns: readonly ChatTurn[];
  readonly brief: string;
  readonly updatedAt: string;
}

async function sessionFail(r: Response, fallback: string): Promise<never> {
  const data = (await r.json().catch(() => null)) as { detail?: unknown } | null;
  const detail = typeof data?.detail === 'string' ? data.detail : '';
  throw new ApiHttpError(r.status, detail || `${fallback}（${r.status}）`);
}

/** 会话列表（GET /api/agent/sessions）：本人 + 无主历史；admin 看全部。 */
export async function listSessions(
  query = '',
  limit = 50,
  offset = 0,
  signal?: AbortSignal,
): Promise<SessionListResult> {
  const params = new URLSearchParams();
  if (query.trim()) params.set('query', query.trim());
  params.set('limit', String(limit));
  params.set('offset', String(offset));
  const r = await authFetch(`/api/agent/sessions?${params.toString()}`, { signal });
  if (!r.ok) await sessionFail(r, '会话列表加载失败');
  return (await r.json()) as SessionListResult;
}

/** 会话详情（GET /api/agent/sessions/{id}）：完整轮次与摘要 brief。 */
export async function getSession(id: string, signal?: AbortSignal): Promise<SessionDetail> {
  const r = await authFetch(`/api/agent/sessions/${encodeURIComponent(id)}`, { signal });
  if (!r.ok) await sessionFail(r, '会话详情加载失败');
  return (await r.json()) as SessionDetail;
}

/** 修改会话标题（PATCH /api/agent/sessions/{id}）。 */
export async function renameSession(id: string, title: string): Promise<SessionDetail> {
  const r = await authFetch(`/api/agent/sessions/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title }),
  });
  if (!r.ok) await sessionFail(r, '标题保存失败');
  return (await r.json()) as SessionDetail;
}

/** 删除会话（DELETE /api/agent/sessions/{id}，含跨轮草稿）。 */
export async function deleteSession(id: string): Promise<void> {
  const r = await authFetch(`/api/agent/sessions/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
  if (!r.ok) await sessionFail(r, '删除会话失败');
}

/** 助手流式问答：工具轨迹与回答边到边显示，结束时返回完整结果（同 postAgent）。 */
export async function streamAgent(
  message: string,
  history: readonly ChatTurn[] = [],
  handlers: AgentStreamHandlers = {},
  sessionId?: string,
  signal?: AbortSignal,
): Promise<AgentResult> {
  const r = await authFetch('/api/agent/stream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify({ message, history, sessionId: sessionId || undefined }),
    signal,
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `助手流式接口返回 ${r.status}`);
  }
  if (!r.body) throw new Error('当前浏览器不支持流式读取');

  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  const box: { result: AgentResult | null } = { result: null };
  let stepIndex = 0;
  let buffer = '';

  const handle = (frame: string) => {
    const line = frame.split('\n').find((ln) => ln.startsWith('data:'));
    if (!line) return;
    let event: AgentStreamEvent;
    try {
      event = JSON.parse(line.slice(5).trim()) as AgentStreamEvent;
    } catch {
      return;
    }
    if (event.type === 'meta' && event.model) {
      handlers.onMeta?.(event.model);
    } else if (event.type === 'toolstart' && event.tool) {
      handlers.onToolStart?.(event.tool, event.args ?? {});
    } else if (event.type === 'step' && event.step) {
      handlers.onStep?.(event.step, stepIndex++);
    } else if (event.type === 'delta' && event.text) {
      handlers.onDelta?.(event.text);
    } else if (event.type === 'done' && event.result) {
      box.result = event.result;
    } else if (event.type === 'error') {
      throw new Error(event.message || '助手调用失败，请重试');
    }
  };

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let cut = buffer.indexOf('\n\n');
      while (cut >= 0) {
        const frame = buffer.slice(0, cut);
        buffer = buffer.slice(cut + 2);
        handle(frame);
        cut = buffer.indexOf('\n\n');
      }
    }
  } finally {
    reader.releaseLock();
  }

  if (!box.result) throw new Error('回答中断，没有收到完整结果');
  return box.result;
}

/** 多 Agent 协作（event_driven_multi_agent）：注册表、任务板与验收（见 campus-kb/api/multi_agent.py） */
export interface AgentProfileInfo {
  readonly name: string;
  readonly role: string;
  readonly description: string;
  readonly capabilities: readonly string[];
  readonly cost: number;
  readonly priority: number;
}

export interface CollabTask {
  readonly id: string;
  readonly kind: string;
  readonly title: string;
  readonly capability: string;
  readonly status: string;
  readonly agent: string;
  readonly role: string;
  readonly round: number;
  readonly cost: number;
  readonly summary: string;
  readonly detail?: string;
  readonly error?: string;
  readonly dependsOn?: readonly string[];
}

export interface CollabEvent {
  readonly type: string;
  readonly seq?: number;
  readonly at?: number;
  readonly round?: number;
  readonly actor?: string;
  readonly taskId?: string | null;
  readonly message?: string;
  readonly kind?: string;
  readonly role?: string;
  readonly capability?: string;
  readonly approved?: boolean;
  readonly required?: number;
  readonly remaining?: number;
  readonly accepted?: boolean;
  readonly [key: string]: unknown;
}

export interface CollabCheck {
  readonly name: string;
  readonly ok: boolean;
  readonly detail: string;
}

export interface CollabAcceptance {
  readonly accepted: boolean;
  readonly checks: readonly CollabCheck[];
  readonly reasons: readonly string[];
}

export interface CollabBoardSummary {
  readonly runId: string;
  readonly question: string;
  readonly rounds: number;
  readonly vetoed: boolean;
  readonly budget: { readonly used: number; readonly limit: number };
  readonly counts: Record<string, number>;
  readonly tasks: readonly CollabTask[];
  readonly events: readonly CollabEvent[];
  readonly artifacts: readonly string[];
}

export interface MultiAgentResult {
  readonly answer: string;
  readonly accepted: boolean;
  readonly acceptance: CollabAcceptance;
  readonly intent: {
    readonly kind?: string;
    readonly label?: string;
    readonly reason?: string;
    readonly params?: Record<string, unknown>;
  };
  readonly runtime: string;
  readonly model: string;
  readonly runId?: string;
  readonly rounds?: number;
  readonly budget: { readonly used: number; readonly limit: number };
  readonly agents: readonly AgentProfileInfo[];
  readonly steps: readonly CollabTask[];
  readonly board: CollabBoardSummary;
  /** 成稿意图带完整草稿，结构与 /api/compose 相同，可直接交给成稿卡片渲染 */
  readonly draft?: Record<string, unknown>;
  readonly plan?: { readonly kind?: string; readonly title?: string; readonly markdown?: string };
}

export interface MultiAgentStreamHandlers {
  onMeta?: (meta: { model?: string; agents?: readonly AgentProfileInfo[] }) => void;
  /** 任务板事件：task.published / task.claimed / task.completed / budget.exhausted / acceptance 等 */
  onEvent?: (event: CollabEvent) => void;
  /** 回复逐 token 增量（仅闲聊等模型流式回复会触发） */
  onToken?: (text: string) => void;
  onDone?: (result: MultiAgentResult) => void;
}

type MultiAgentStreamFrame = CollabEvent & {
  model?: string;
  agents?: readonly AgentProfileInfo[];
  result?: MultiAgentResult;
  message?: string;
  text?: string;
};

/** 多 Agent 协作流式接口：任务板事件实时下发，done 时给出完整结果与验收结论。 */
export async function streamAgentMulti(
  message: string,
  history: readonly ChatTurn[] = [],
  handlers: MultiAgentStreamHandlers = {},
  sessionId?: string,
  signal?: AbortSignal,
): Promise<MultiAgentResult> {
  const r = await authFetch('/api/agent/multi/stream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify({ message, history, sessionId: sessionId || undefined }),
    signal,
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `多 Agent 接口返回 ${r.status}`);
  }
  if (!r.body) throw new Error('当前浏览器不支持流式读取');

  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  const box: { result: MultiAgentResult | null } = { result: null };
  let buffer = '';

  const handle = (frame: string) => {
    const line = frame.split('\n').find((ln) => ln.startsWith('data:'));
    if (!line) return;
    let event: MultiAgentStreamFrame;
    try {
      event = JSON.parse(line.slice(5).trim()) as MultiAgentStreamFrame;
    } catch {
      return;
    }
    if (event.type === 'meta') {
      handlers.onMeta?.({ model: event.model, agents: event.agents });
    } else if (event.type === 'token') {
      handlers.onToken?.(event.text ?? '');
    } else if (event.type === 'done' && event.result) {
      box.result = event.result;
      handlers.onDone?.(event.result);
    } else if (event.type === 'error') {
      throw new Error(event.message || '多 Agent 调用失败，请重试');
    } else {
      handlers.onEvent?.(event);
    }
  };

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let cut = buffer.indexOf('\n\n');
      while (cut >= 0) {
        const frame = buffer.slice(0, cut);
        buffer = buffer.slice(cut + 2);
        handle(frame);
        cut = buffer.indexOf('\n\n');
      }
    }
  } finally {
    reader.releaseLock();
  }

  if (!box.result) throw new Error('回答中断，没有收到完整结果');
  return box.result;
}

/** POST /api/compose 文章生成（见 campus-kb/api/compose.py / schemas.py） */
export interface ComposeSource {
  readonly ref: string;
  readonly kind: string;
  readonly text: string;
  readonly file: string;
  readonly line: number;
}

export interface ComposeParagraph {
  readonly text: string;
  readonly cites: readonly string[];
}

export interface ComposeSection {
  readonly heading: string;
  readonly paragraphs: readonly ComposeParagraph[];
}

export interface ComposeArticle {
  readonly title: string;
  readonly lead: string;
  readonly sections: readonly ComposeSection[];
  readonly imageSuggestions: readonly { readonly after: string; readonly description: string }[];
  /** 小红书话题标签，公众号为空 */
  readonly tags?: readonly string[];
}

/** 发布平台：共用同一检索库，只改输出格式 */
export type ComposePlatformId = 'wechat' | 'xhs';

export interface ComposePlatform {
  readonly id: ComposePlatformId;
  readonly name: string;
}

/** 可选文体：auto 按选题判定，其余显式指定（公众号 news/celebration/speech，小红书 note/flash） */
export type ComposeStyleId = 'auto' | 'news' | 'celebration' | 'speech' | 'note' | 'flash';

export interface ComposeStyle {
  readonly id: string;
  readonly name: string;
  readonly auto: boolean;
  /** 后端回显的平台；首帧 meta 里用于纠正本地切换 */
  readonly platform?: ComposePlatformId;
}

/** 往期推文里的真实配图（后端从图库挑的，不是模型编的配图建议） */
export interface ComposeFigure {
  readonly id: string;
  readonly url: string;
  readonly caption: string;
  /** scene 实景 / crowd 合影 / chart 图表截图 / poster 海报长图 */
  readonly kind: string;
  readonly width: number;
  readonly height: number;
  readonly sourceTitle: string;
  readonly sourcePublished: string;
  readonly sectionIndex: number;
  readonly sectionHeading: string;
  readonly score: number;
  /** true 表示只跟来源文章相关、图注对不上，需人工确认 */
  readonly weak: boolean;
}

export interface ComposeResult {
  readonly topic: string;
  readonly article: ComposeArticle;
  readonly markdown: string;
  /** 内联样式的 HTML 片段，粘进公众号编辑器即带版式；小红书为空 */
  readonly html: string;
  /** 小红书纯文本（标题 + 正文 + 标签），可直接粘贴发布 */
  readonly plain?: string;
  readonly platform?: ComposePlatform;
  readonly sources: readonly ComposeSource[];
  readonly rules: readonly Record<string, unknown>[];
  readonly meta: { readonly terms: readonly string[]; readonly scanned: number };
  readonly citations: {
    readonly cited: readonly ComposeSource[];
    readonly uncitedParagraphs: number;
    readonly invalidCites: readonly string[];
    readonly paragraphCount: number;
    readonly grounded: boolean;
    /** grounded=语料严格接地；general=语料未覆盖，通识撰写需核对 */
    readonly mode?: 'grounded' | 'general';
    readonly generalParagraphs?: number;
  };
  readonly review: {
    readonly counts: {
      readonly total: number;
      readonly error: number;
      readonly warn: number;
      readonly info: number;
    };
    readonly findings: readonly {
      readonly ruleId: string;
      readonly line: number;
      readonly severity: string;
      readonly message: string;
      readonly suggestion: string;
    }[];
  };
  readonly style: ComposeStyle;
  readonly figures?: readonly ComposeFigure[];
  readonly model: string;
  /** 一键流水线轨迹：普通成稿无此字段 */
  readonly pipeline?: PipelineTrace;
}

export interface TraceBoardTask {
  readonly id: string;
  readonly label: string;
  readonly status: string;
  readonly detail: string;
  readonly by: string;
}

export interface TraceBoardEvent {
  readonly type: string;
  readonly actor: string;
  readonly taskId?: string | null;
  readonly message: string;
  readonly at: number;
}

export interface PipelineBoard {
  readonly tasks: readonly TraceBoardTask[];
  readonly events: readonly TraceBoardEvent[];
  readonly artifactNames: readonly string[];
}

/** 一次运行的 trace 记录（GET /api/traces/{runId} 与 /api/traces 列表）。 */
export interface TraceStep {
  readonly id: string;
  readonly label: string;
  readonly detail: string;
  readonly at?: number;
  readonly ms?: number;
}

export interface TraceRunDetail {
  readonly runId: string;
  readonly at?: number;
  readonly topic?: string;
  readonly platform?: string;
  readonly style?: string;
  readonly ok: boolean;
  readonly error?: string | null;
  readonly steps: readonly TraceStep[];
  readonly totalMs?: number;
  readonly finalCounts?: ComposeResult['review']['counts'] | null;
  readonly board?: PipelineBoard | null;
}

export interface TraceRunSummary {
  readonly runId: string;
  readonly at: number;
  readonly topic: string;
  readonly platform: string;
  readonly style: string;
  readonly ok: boolean;
  readonly error?: string | null;
  readonly stepCount: number;
  readonly totalMs: number;
  readonly finalCounts?: ComposeResult['review']['counts'] | null;
}

export interface TraceListResponse {
  readonly total: number;
  readonly items: readonly TraceRunSummary[];
}

export interface PipelineTrace {
  readonly autoRevise: boolean;
  readonly revisions: readonly {
    readonly instruction: string;
    readonly before: { readonly error: number; readonly warn: number };
    readonly after: { readonly error: number; readonly warn: number };
  }[];
  /** 黑板快照（任务状态 + 事件 + 产物名） */
  readonly board?: PipelineBoard;
  readonly finalCounts: {
    readonly total: number;
    readonly error: number;
    readonly warn: number;
    readonly info: number;
  };
}

/** 流水线步骤定义（meta 里给 planned，step 事件给完成态） */
export interface PipelineStepDef {
  readonly id: string;
  readonly label: string;
}

export interface OutlineSection {
  readonly heading: string;
  readonly points: readonly string[];
  readonly src: readonly string[];
}

export interface PipelineOutline {
  readonly title?: string;
  readonly lead?: string;
  readonly sections: readonly OutlineSection[];
}

export interface PipelineStepEvent extends PipelineStepDef {
  readonly detail: string;
  readonly review?: ComposeResult['review'];
  /** plan 步骤带的大纲结构（先规划、再成稿） */
  readonly outline?: PipelineOutline;
}

/** 文章生成：选题 + 文体 → 检索知识库成稿 → 出处与规范校验；失败时透传后端 detail。 */
export async function postCompose(
  topic: string,
  style: ComposeStyleId = 'auto',
  platform: ComposePlatformId = 'wechat',
  signal?: AbortSignal,
): Promise<ComposeResult> {
  const r = await authFetch('/api/compose', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ topic, style, platform }),
    signal,
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `文章生成接口返回 ${r.status}`);
  }
  return (await r.json()) as ComposeResult;
}

export interface StreamHandlers {
  /** 每次收到模型原文增量 */
  onDelta?: (text: string) => void;
  /** 后端定下的文体（首帧就给，用来提前显示"自动判断为…"） */
  onMeta?: (style: ComposeStyle) => void;
}

type StreamEvent = {
  type?: string;
  text?: string;
  style?: ComposeStyle;
  result?: ComposeResult;
  message?: string;
};

/**
 * 流式成稿：以 SSE 边收边回调，结束时返回完整结果（结构同 postCompose）。
 * 首帧前的静默是后端在检索素材，不是卡住。
 */
export async function streamCompose(
  topic: string,
  style: ComposeStyleId = 'auto',
  handlers: StreamHandlers = {},
  platform: ComposePlatformId = 'wechat',
  signal?: AbortSignal,
): Promise<ComposeResult> {
  const r = await authFetch('/api/compose/stream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify({ topic, style, platform }),
    signal,
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `文章生成接口返回 ${r.status}`);
  }
  if (!r.body) throw new Error('当前浏览器不支持流式读取');

  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  // 闭包里赋值不会被 TS 的控制流分析看见，所以装在对象里
  const box: { result: ComposeResult | null } = { result: null };
  let buffer = '';

  const handle = (frame: string) => {
    const line = frame.split('\n').find((ln) => ln.startsWith('data:'));
    if (!line) return;
    let event: StreamEvent;
    try {
      event = JSON.parse(line.slice(5).trim()) as StreamEvent;
    } catch {
      return;
    }
    if (event.type === 'delta' && event.text) {
      handlers.onDelta?.(event.text);
    } else if (event.type === 'meta' && event.style) {
      handlers.onMeta?.(event.style);
    } else if (event.type === 'done' && event.result) {
      box.result = event.result;
    } else if (event.type === 'error') {
      throw new Error(event.message || '生成失败，请重试');
    }
  };

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let cut = buffer.indexOf('\n\n');
      while (cut >= 0) {
        const frame = buffer.slice(0, cut);
        buffer = buffer.slice(cut + 2);
        handle(frame);
        cut = buffer.indexOf('\n\n');
      }
    }
  } finally {
    reader.releaseLock();
  }

  if (!box.result) throw new Error('生成中断，没有收到完整稿件');
  return box.result;
}

export interface PipelineStreamHandlers {
  /** 首帧：文体、计划步骤、检索到的素材数 */
  onMeta?: (style: ComposeStyle, steps: readonly PipelineStepDef[], sourceCount: number) => void;
  /** 首帧附带的运行 id（有服务端 trace 时才有） */
  onRunId?: (runId: string) => void;
  /** 某一步完成（含详情；review 步带完整校验结果） */
  onStep?: (step: PipelineStepEvent) => void;
  /** 成稿模型原文增量 */
  onDelta?: (text: string) => void;
}

type PipelineStreamEvent = {
  type?: string;
  runId?: string;
  style?: ComposeStyle;
  steps?: readonly PipelineStepDef[];
  sourceCount?: number;
  step?: PipelineStepEvent;
  text?: string;
  result?: ComposeResult;
  message?: string;
};

/**
 * 一键成稿：检索 → 成稿 → 发前检查 → 自动修订 → 导出，全程 SSE 回调。
 * done 结果与 streamCompose 同结构，额外带 pipeline 轨迹。
 */
/** 只生成大纲（不调成稿）：给「确认后再成稿」用。 */
export async function postOutline(
  topic: string,
  style: ComposeStyleId = 'auto',
  platform: ComposePlatformId = 'wechat',
): Promise<PipelineOutline> {
  const r = await authFetch('/api/pipeline/outline', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ topic, style, platform }),
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `大纲生成失败（${r.status}）`);
  }
  return ((await r.json()) as { outline: PipelineOutline }).outline;
}

/** 按用户要求改大纲（不写正文），返回修改后的完整大纲。 */
export async function postOutlineRevise(
  topic: string,
  outline: PipelineOutline,
  instruction: string,
  style: ComposeStyleId = 'auto',
  platform: ComposePlatformId = 'wechat',
): Promise<PipelineOutline> {
  const r = await authFetch('/api/pipeline/outline/revise', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ topic, style, platform, outline, instruction }),
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `大纲修改失败（${r.status}）`);
  }
  return ((await r.json()) as { outline: PipelineOutline }).outline;
}

export async function streamPipeline(
  topic: string,
  style: ComposeStyleId = 'auto',
  handlers: PipelineStreamHandlers = {},
  autoRevise = true,
  platform: ComposePlatformId = 'wechat',
  signal?: AbortSignal,
  useOutline = false,
  wordLimit?: number,
  confirmedOutline?: PipelineOutline,
): Promise<ComposeResult> {
  const payload: Record<string, unknown> = { topic, style, autoRevise, platform, useOutline };
  if (wordLimit !== undefined) payload.wordLimit = wordLimit;
  if (confirmedOutline) payload.confirmedOutline = confirmedOutline;
  const r = await authFetch('/api/pipeline/stream', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify(payload),
    signal,
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `一键成稿接口返回 ${r.status}`);
  }
  if (!r.body) throw new Error('当前浏览器不支持流式读取');

  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  const box: { result: ComposeResult | null } = { result: null };
  let buffer = '';

  const handle = (frame: string) => {
    const line = frame.split('\n').find((ln) => ln.startsWith('data:'));
    if (!line) return;
    let event: PipelineStreamEvent;
    try {
      event = JSON.parse(line.slice(5).trim()) as PipelineStreamEvent;
    } catch {
      return;
    }
    if (event.type === 'meta' && event.style) {
      handlers.onMeta?.(event.style, event.steps ?? [], event.sourceCount ?? 0);
      if (event.runId) handlers.onRunId?.(event.runId);
    } else if (event.type === 'step') {
      // 后端 step 事件把 id/label/detail 放在顶层（不是嵌套 step 字段）
      const s = event as PipelineStreamEvent & { id?: string; label?: string; detail?: string };
      if (s.id) {
        handlers.onStep?.({
          id: s.id,
          label: s.label ?? '',
          detail: s.detail ?? '',
          review: (s as PipelineStreamEvent & { review?: PipelineStepEvent['review'] }).review,
          outline: (s as PipelineStreamEvent & { outline?: PipelineOutline }).outline,
        });
      } else if (event.step) {
        handlers.onStep?.(event.step);
      }
    } else if (event.type === 'delta' && event.text) {
      handlers.onDelta?.(event.text);
    } else if (event.type === 'done' && event.result) {
      box.result = event.result;
    } else if (event.type === 'error') {
      throw new Error(event.message || '一键成稿失败，请重试');
    }
  };

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let cut = buffer.indexOf('\n\n');
      while (cut >= 0) {
        const frame = buffer.slice(0, cut);
        buffer = buffer.slice(cut + 2);
        handle(frame);
        cut = buffer.indexOf('\n\n');
      }
    }
  } finally {
    reader.releaseLock();
  }

  if (!box.result) throw new Error('成稿中断，没有收到完整结果');
  return box.result;
}

export interface RevisePayload {
  readonly topic: string;
  readonly instruction: string;
  readonly article: ComposeArticle;
  readonly sources: readonly ComposeSource[];
  readonly rules: readonly Record<string, unknown>[];
  /** 沿用成稿时的文体，避免改稿把致辞写成新闻腔 */
  readonly style: string;
  /** 沿用成稿时的平台，避免小红书稿被改成公众号长文 */
  readonly platform?: ComposePlatformId;
  /** 只重写第几节（从 0 开始）；不传则整篇改稿 */
  readonly sectionIndex?: number;
}

/**
 * 改稿：把上一版草稿连同素材编号一起回传，后端按指令继续改。
 * sources 必须原样带回，否则正文里的 [A#] 会失去指向。
 */
export async function postRevise(
  payload: RevisePayload,
  signal?: AbortSignal,
): Promise<ComposeResult> {
  const r = await authFetch('/api/compose/revise', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal,
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `改稿接口返回 ${r.status}`);
  }
  return (await r.json()) as ComposeResult;
}

/** GET /api/rules 的一条规则（见 campus-kb/api/main.py list_rules） */ export interface ApiRule {
  id: string;
  category: string;
  severity: string;
  type: string;
  desc: string;
  suggestion: string;
  source: string;
  file: string;
}

export interface RulesResult {
  total: number;
  rules: readonly ApiRule[];
}

/** 取全部规则，供助手「问规范」按关键词在前端确定性筛选。 */
export async function getRules(signal?: AbortSignal): Promise<RulesResult> {
  const r = await fetch('/api/rules', { signal });
  if (!r.ok) throw new Error(`规则接口返回 ${r.status}`);
  const data = (await r.json()) as { total: number; rules: ApiRule[] };
  return { total: data.total, rules: data.rules };
}

/** GET /api/search 的一条命中（见 campus-kb/api/search.py） */
export interface ApiArchiveHit {
  file: string;
  line: number;
  excerpt: string;
  hits: number;
}

export interface ArchiveResult {
  query: string;
  total: number;
  scanned: number;
  results: readonly ApiArchiveHit[];
}

/** 语料库全文检索：多关键词空格分隔 AND。 */
export async function searchArchive(
  query: string,
  limit = 20,
  signal?: AbortSignal,
): Promise<ArchiveResult> {
  const params = new URLSearchParams({ q: query, limit: String(limit) });
  const r = await fetch(`/api/search?${params.toString()}`, { signal });
  if (!r.ok) throw new Error(`检索接口返回 ${r.status}`);
  return (await r.json()) as ArchiveResult;
}

/** 往期公众号推文档案（见 campus-kb/api/archive.py） */
export interface WechatArticle {
  readonly title: string;
  readonly url: string;
  readonly published: string;
  readonly month: string;
  readonly file: string;
  readonly excerpt: string;
  readonly chars: number;
  readonly images: number;
}

export interface WechatMonth {
  readonly month: string;
  readonly count: number;
}

export interface WechatArchive {
  readonly total: number;
  readonly months: readonly WechatMonth[];
  readonly articles: readonly WechatArticle[];
  readonly query: string;
  readonly month: string;
}

export interface WechatArticleDetail {
  readonly title: string;
  readonly published: string;
  readonly url: string;
  readonly file: string;
  readonly text: string;
  readonly truncated: boolean;
}

/** 按发布日期倒序的往期推文，支持关键词与月份筛选。 */
export async function getArchive(query = '', month = ''): Promise<WechatArchive> {
  const params = new URLSearchParams();
  if (query) params.set('q', query);
  if (month) params.set('month', month);
  const qs = params.toString();
  const r = await fetch(`/api/archive${qs ? `?${qs}` : ''}`);
  if (!r.ok) throw new Error(`档案接口返回 ${r.status}`);
  return (await r.json()) as WechatArchive;
}

/** 单篇入库正文，用于页面内预览；原文链接走文章自身的 url。 */
export async function getArchiveArticle(file: string): Promise<WechatArticleDetail> {
  const params = new URLSearchParams({ file });
  const r = await fetch(`/api/archive/article?${params.toString()}`);
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `正文接口返回 ${r.status}`);
  }
  return (await r.json()) as WechatArticleDetail;
}

// ---------- 成稿反馈与最终版（P3 闭环） ----------

export type FeedbackRating = 'up' | 'down';

export interface FeedbackPayload {
  readonly rating: FeedbackRating;
  readonly title?: string;
  readonly platform?: string;
  readonly style?: string;
  readonly mode?: string;
  readonly sessionId?: string;
  readonly instruction?: string;
  readonly note?: string;
}

/** 对一版成稿点👍/👎：只记录，不影响生成。 */
export async function postFeedback(
  payload: FeedbackPayload,
): Promise<{ id: string; at: string; rating: string }> {
  const r = await authFetch('/api/feedback', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!r.ok) throw new Error(`反馈提交失败：${r.status}`);
  return (await r.json()) as { id: string; at: string; rating: string };
}

export interface SaveFinalPayload {
  readonly topic: string;
  readonly title?: string;
  readonly platform?: string;
  readonly style?: string;
  readonly mode?: string;
  readonly article: ComposeArticle;
  readonly markdown?: string;
  readonly plain?: string;
  readonly sources?: readonly ComposeSource[];
}

export interface FinalVersion {
  readonly id: string;
  readonly at: string;
  readonly topic: string;
  readonly title: string;
  readonly platform: string;
  readonly style: string;
  readonly mode: string;
}

/** 把这一版保存为最终版（可发布版），返回记录。 */
export async function saveFinal(payload: SaveFinalPayload): Promise<FinalVersion> {
  const r = await authFetch('/api/final', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `保存最终版失败：${r.status}`);
  }
  return (await r.json()) as FinalVersion;
}

/** 列出已保存的最终版（摘要）。 */
export async function getFinals(): Promise<{ total: number; items: readonly FinalVersion[] }> {
  const r = await authFetch('/api/final');
  if (!r.ok) throw new Error(`最终版列表失败：${r.status}`);
  return (await r.json()) as { total: number; items: readonly FinalVersion[] };
}

/** 校稿台「导出 docx」：后端把稿件文本写成 Word，返回 Blob。 */
export async function exportDocx(content: string, title = ''): Promise<Blob> {
  const r = await fetch('/api/export/docx', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content, title }),
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `导出 docx 失败：${r.status}`);
  }
  return r.blob();
}

/** 读取一次运行的完整运行轨迹（步骤 + 黑板快照）。 */
export async function getTrace(runId: string): Promise<TraceRunDetail> {
  const r = await authFetch(`/api/traces/${encodeURIComponent(runId)}`);
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `运行轨迹接口返回 ${r.status}`);
  }
  return (await r.json()) as TraceRunDetail;
}

/** 列出最近的运行（摘要，按时间倒序）。 */
export async function listTraces(limit = 20): Promise<TraceListResponse> {
  const r = await authFetch(`/api/traces?limit=${limit}`);
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `运行轨迹列表返回 ${r.status}`);
  }
  return (await r.json()) as TraceListResponse;
}

// ---------- 任务队列（批量成稿） ----------

export interface JobItem {
  readonly topic: string;
  readonly status: 'pending' | 'running' | 'done' | 'failed' | 'dead';
  readonly runId?: string | null;
  readonly draftId?: string | null;
  readonly title?: string;
  readonly error?: string | null;
  readonly attempts?: number;
}

export interface JobDetail {
  readonly id: string;
  readonly platform: string;
  readonly style: string;
  readonly status: string;
  readonly createdAt: string;
  readonly items: readonly JobItem[];
}

export interface JobSummary {
  readonly id: string;
  readonly topics: number;
  readonly platform: string;
  readonly status: string;
  readonly counts: {
    readonly pending: number;
    readonly running: number;
    readonly done: number;
    readonly failed: number;
    readonly dead?: number;
  };
  readonly createdAt: string;
}

/** 提交一批选题后台排队成稿。 */
export async function createJob(
  topics: readonly string[],
  platform: ComposePlatformId = 'wechat',
  style: ComposeStyleId = 'auto',
): Promise<JobDetail> {
  const r = await authFetch('/api/jobs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ topics, platform, style }),
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `提交任务失败（${r.status}）`);
  }
  return (await r.json()) as JobDetail;
}

export async function getJob(jobId: string): Promise<JobDetail> {
  const r = await authFetch(`/api/jobs/${encodeURIComponent(jobId)}`);
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `任务查询失败（${r.status}）`);
  }
  return (await r.json()) as JobDetail;
}

export async function listJobs(
  limit = 20,
): Promise<{ total: number; items: readonly JobSummary[] }> {
  const r = await authFetch(`/api/jobs?limit=${limit}`);
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `任务列表失败（${r.status}）`);
  }
  return (await r.json()) as { total: number; items: readonly JobSummary[] };
}

// ---------------------------------------------------------------- 账号风格画像

export interface StyleProfileStats {
  readonly sampleSize?: number;
  readonly chars?: { readonly p25: number; readonly median: number; readonly p75: number };
  readonly hanChars?: { readonly p25: number; readonly median: number; readonly p75: number };
  readonly sentences?: {
    readonly count: number;
    readonly avgLength: number;
    readonly shortRatio: number;
    readonly longRatio: number;
  };
  readonly title?: {
    readonly length: { readonly p25: number; readonly median: number; readonly p75: number };
    readonly withExclamation: number;
    readonly withVerticalBar: number;
    readonly withNumber: number;
  };
  readonly sourceLineRate?: number;
  readonly ruleFindings?: {
    readonly total: number;
    readonly error: number;
    readonly warn: number;
    readonly info: number;
    readonly perArticle: number;
  };
}

export interface StyleProfilePlatform {
  readonly platform: string;
  readonly exists: boolean;
  readonly label?: string;
  readonly status?: 'active' | 'pending' | '';
  readonly persona?: string;
  readonly statsAt?: string;
  readonly updated?: string;
  readonly stats?: StyleProfileStats;
}

export interface StyleProfileList {
  readonly updated?: string;
  readonly platforms: Record<string, StyleProfilePlatform>;
}

export type StyleProfilePlatformId = 'wechat' | 'xhs';

/** 读取各平台账号画像（统计约定 + 文风状态）。 */
export async function fetchStyleProfiles(): Promise<StyleProfileList> {
  const r = await authFetch('/api/style-profile');
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `画像读取失败（${r.status}）`);
  }
  return (await r.json()) as StyleProfileList;
}

/** 人工确认待审文风：pending → active，确认后才进提示词。 */
export async function approveStyleProfile(platform: StyleProfilePlatformId): Promise<void> {
  const r = await authFetch(`/api/style-profile/${platform}/approve`, { method: 'POST' });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `确认失败（${r.status}）`);
  }
}

/** 驳回待审文风（默认清空 persona）。 */
export async function rejectStyleProfile(platform: StyleProfilePlatformId): Promise<void> {
  const r = await authFetch(`/api/style-profile/${platform}/reject`, { method: 'POST' });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `驳回失败（${r.status}）`);
  }
}

// ---------- 策划工具（三个 skill）：内容策划 / 新闻稿 / 校长致辞 ----------

export type SkillPlatform = 'wechat' | 'xhs';

export interface SkillReference {
  readonly school: string;
  readonly title: string;
  readonly published: string;
  readonly nodes: readonly string[];
}

export interface SkillResult {
  readonly kind: 'plan' | 'news' | 'speech';
  readonly title: string;
  readonly markdown: string;
  readonly draftPath: string;
  readonly references: readonly SkillReference[];
  readonly review?: {
    readonly counts?: {
      readonly total: number;
      readonly error: number;
      readonly warn: number;
      readonly info: number;
    };
  };
  readonly citations?: {
    readonly mode?: 'grounded' | 'general';
  };
}

export interface SkillPlanInput {
  readonly node: string;
  readonly period?: string;
  readonly platform?: SkillPlatform;
  readonly count?: number;
  readonly focus?: string;
}

export interface SkillNewsInput {
  readonly who: string;
  readonly what: string;
  readonly when?: string;
  readonly where?: string;
  readonly result?: string;
  readonly background?: string;
  readonly requirements?: string;
  readonly platform?: 'wechat';
}

export interface SkillSpeechInput {
  readonly occasion: string;
  readonly event?: string;
  readonly speaker?: string;
  readonly speakerName?: string;
  readonly date?: string;
  readonly place?: string;
  readonly audience?: string;
  readonly highlights?: string;
  readonly length?: string;
  readonly requirements?: string;
}

/** SKILL.md 注册表里的 skill 名称：前端只按名调用，是否启用/提示词都以注册表为准。 */
export const SKILL_NAMES = {
  plan: 'campus-content-plan',
  news: 'campus-news-release',
  speech: 'campus-principal-speech',
} as const;

export interface SkillMeta {
  readonly name: string;
  readonly description: string;
  readonly version: string;
  readonly handler: string;
  readonly enabled: boolean;
  readonly mcpTool?: string;
  readonly hasInstructions?: boolean;
  readonly source: string;
  readonly chars: number;
}

/** 读取动态 skill 注册表（扫描 SKILL.md 得到的可用 skill 元数据）。 */
export async function listSkills(): Promise<readonly SkillMeta[]> {
  const r = await authFetch('/api/skills');
  if (!r.ok) throw new Error(`获取 skill 列表失败（${r.status}）`);
  const data = (await r.json()) as { items?: readonly SkillMeta[] };
  return data.items ?? [];
}

async function runSkill(
  skill: string,
  params: Record<string, unknown>,
  fallback: string,
): Promise<SkillResult> {
  const r = await authFetch('/api/skills/run', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ skill, params }),
  });
  if (!r.ok) {
    const data = (await r.json().catch(() => null)) as { detail?: unknown } | null;
    const detail = typeof data?.detail === 'string' ? data.detail : '';
    throw new Error(detail || `${fallback}（${r.status}）`);
  }
  return (await r.json()) as SkillResult;
}

/** 内容策划：按节点出选题清单，落一份草稿文件（经注册表按名分发）。 */
export function postSkillPlan(input: SkillPlanInput): Promise<SkillResult> {
  return runSkill(SKILL_NAMES.plan, { ...input }, '内容策划生成失败');
}

/** 新闻稿：要素卡 → 新闻稿正文，落一份草稿文件（经注册表按名分发）。 */
export function postSkillNews(input: SkillNewsInput): Promise<SkillResult> {
  return runSkill(SKILL_NAMES.news, { ...input }, '新闻稿生成失败');
}

/** 校长致辞：活动要素 → 致辞稿，落一份草稿文件（经注册表按名分发）。 */
export function postSkillSpeech(input: SkillSpeechInput): Promise<SkillResult> {
  const { speakerName = '', ...rest } = input;
  return runSkill(SKILL_NAMES.speech, { ...rest, speaker_name: speakerName }, '致辞生成失败');
}

// ---------- 管理后台：工具调用审计与人工审批（T1.2 / T1.3，仅 admin） ----------

export class ApiHttpError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export type AuditStatus = 'ok' | 'error' | 'denied';
export type ToolRisk = 'read' | 'write' | 'destructive';

export interface AuditEventItem {
  readonly id: string;
  readonly at: string;
  readonly actor: string;
  readonly action: string;
  readonly targetType: string;
  readonly targetId: string;
  readonly risk: string;
  readonly status: string;
  readonly detail: Record<string, unknown>;
}

export interface AuditListResult {
  readonly total: number;
  readonly items: readonly AuditEventItem[];
}

export interface AuditQuery {
  readonly action?: string;
  readonly status?: AuditStatus | '';
  readonly actor?: string;
  readonly tool?: string;
  readonly risk?: ToolRisk | '';
  readonly limit?: number;
  readonly offset?: number;
}

async function adminFail(r: Response, fallback: string): Promise<never> {
  const data = (await r.json().catch(() => null)) as { detail?: unknown } | null;
  const detail = typeof data?.detail === 'string' ? data.detail : '';
  throw new ApiHttpError(r.status, detail || `${fallback}（${r.status}）`);
}

/** 审计事件分页查询（GET /api/admin/audit，仅 admin；非 admin 返回 403）。 */
export async function getAuditEvents(
  query: AuditQuery = {},
  signal?: AbortSignal,
): Promise<AuditListResult> {
  const params = new URLSearchParams();
  if (query.action) params.set('action', query.action);
  if (query.status) params.set('status', query.status);
  if (query.actor?.trim()) params.set('actor', query.actor.trim());
  if (query.tool?.trim()) params.set('tool', query.tool.trim());
  if (query.risk) params.set('risk', query.risk);
  if (query.limit != null) params.set('limit', String(query.limit));
  if (query.offset != null) params.set('offset', String(query.offset));
  const qs = params.toString();
  const r = await authFetch(`/api/admin/audit${qs ? `?${qs}` : ''}`, { signal });
  if (!r.ok) await adminFail(r, '获取审计记录失败');
  return (await r.json()) as AuditListResult;
}

export type ApprovalStatus = 'pending' | 'approved' | 'rejected' | 'consumed' | 'expired';

export interface ApprovalItem {
  readonly id: string;
  readonly at: string;
  readonly principal: string;
  readonly role: string;
  readonly tool: string;
  readonly risk: string;
  readonly status: ApprovalStatus;
  readonly argsDigest: string;
  readonly argsSummary: Record<string, unknown>;
  readonly requestedAt: string;
  readonly expiresAt: string;
  readonly decidedBy: string | null;
  readonly decidedAt: string | null;
  readonly reason: string;
  readonly consumedAt: string | null;
}

export interface ApprovalListResult {
  readonly total: number;
  readonly items: readonly ApprovalItem[];
}

/** 待审/历史审批单列表（GET /api/admin/approvals，仅 admin）。 */
export async function getApprovals(
  status: ApprovalStatus | '' = '',
  limit = 50,
  signal?: AbortSignal,
): Promise<ApprovalListResult> {
  const params = new URLSearchParams();
  if (status) params.set('status', status);
  params.set('limit', String(limit));
  const r = await authFetch(`/api/admin/approvals?${params.toString()}`, { signal });
  if (!r.ok) await adminFail(r, '获取审批列表失败');
  return (await r.json()) as ApprovalListResult;
}

async function decideApproval(
  id: string,
  decision: 'approve' | 'reject',
  reason: string,
): Promise<ApprovalItem> {
  const r = await authFetch(`/api/admin/approvals/${encodeURIComponent(id)}/${decision}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ reason }),
  });
  if (!r.ok) await adminFail(r, decision === 'approve' ? '审批通过失败' : '驳回失败');
  return (await r.json()) as ApprovalItem;
}

export function approveApproval(id: string, reason = ''): Promise<ApprovalItem> {
  return decideApproval(id, 'approve', reason);
}

export function rejectApproval(id: string, reason = ''): Promise<ApprovalItem> {
  return decideApproval(id, 'reject', reason);
}
