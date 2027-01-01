import { useEffect, useState } from 'react';
import {
  clearAgentMemory,
  getSession,
  streamAgent,
  streamAgentMulti,
  type AgentResult,
  type AgentStep,
  type ChatTurn,
  type CollabEvent,
  type MultiAgentResult,
} from '../lib/api';
import { SoftBackdrop } from '../components/SoftBackdrop';
import { AppRail } from '../components/AppRail';
import { ComposeAvatar, ComposeTitle } from '../components/ComposeAvatar';
import { ComposeComposer } from '../components/ComposeComposer';
import cs from '../styles/composeChat.module.css';
import { ComposeReply } from '../components/ComposeReply';
import { CollabPanel } from '../components/CollabPanel';
import { stepToComposeResult } from '../lib/composeReply';
import {
  deleteDraftRemote,
  hydrateDrafts,
  loadDrafts,
  persistDrafts,
  type Draft,
} from '../lib/drafts';
import shell from '../styles/railShell.module.css';
import s from '../styles/assistant.module.css';
import { createTypewriter } from '../lib/typewriter';

type Turn = {
  readonly id: number;
  readonly query: string;
  readonly result?: AgentResult;
  /** 本回合使用的协作模式：单 Agent 工具循环 / 多 Agent 事件驱动 */
  readonly mode?: 'agent' | 'multi';
  /** 多 Agent 回合的实时任务板事件（流式过程中累积，完成后清空） */
  readonly liveEvents?: readonly CollabEvent[];
  /** 多 Agent 回合的最终结果（任务板 + 验收 + 草稿） */
  readonly multi?: MultiAgentResult;
  readonly error?: string;
  readonly pending?: boolean;
  /** 流式过程中已收到的回答文本与工具轨迹，done 后立刻清空 */
  readonly streamText?: string;
  readonly streamSteps?: readonly AgentStep[];
  readonly model?: string;
  /** 当前正在执行的工具（成稿耗时较久，先给用户看进度） */
  readonly runningTool?: string;
};

const SUGGESTIONS = [
  '帮我写一段介绍学校最新科研进展的推文',
  '档案里记载了奠基仪式的哪些信息？',
  '写一篇校园开放日的小红书笔记',
  '9 月往年都发了哪些推文',
];

const TOOL_LABEL: Record<string, string> = {
  search_rules: '查规范',
  search_archive: '查档案',
  compare_rule_versions: '比版本',
  archive_timeline: '排时间线',
  review_draft: '校稿件',
  topic_ideas: '选题参谋',
  draft_article: '生成文章',
  revise_draft: '修改草稿',
  recommend_figures: '匹配配图',
  export_article: '导出版稿',
};

const SESSION_KEY = 'campus-agent-session';
const TURNS_KEY = 'campus-agent-turns';
const newSessionId = () =>
  `s-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;

/** 深链 #/assistant?session=<id>：从会话管理页「继续对话」跳转过来。 */
function sessionFromHash(): string | null {
  const query = window.location.hash.split('?')[1] ?? '';
  const id = new URLSearchParams(query).get('session');
  return id && /^[A-Za-z0-9_-]{1,64}$/.test(id) ? id : null;
}

/** 服务端只存问答文本：按 user/assistant 配对还原成助手的回合视图。 */
function turnsFromHistory(stored: readonly ChatTurn[]): Turn[] {
  const out: Turn[] = [];
  let nextId = 0;
  let pendingQuery: string | null = null;
  const flushUnanswered = () => {
    if (pendingQuery === null) return;
    nextId += 1;
    out.push({ id: nextId, query: pendingQuery, error: '这一轮还没有保存回答' });
    pendingQuery = null;
  };
  for (const turn of stored) {
    if (turn.role === 'user') {
      flushUnanswered();
      pendingQuery = turn.content;
    } else if (pendingQuery !== null) {
      nextId += 1;
      out.push({
        id: nextId,
        query: pendingQuery,
        result: { answer: turn.content, steps: [], model: '', usedTools: [], truncated: false },
      });
      pendingQuery = null;
    }
  }
  flushUnanswered();
  return out;
}

/** 会话 ID 与已完成的回合存本地：刷新后 UI 能续上，服务端记忆随后端继续生效。 */
function restoreSession(): string {
  try {
    const saved = localStorage.getItem(SESSION_KEY);
    if (saved && /^[A-Za-z0-9_-]{1,64}$/.test(saved)) return saved;
    const fresh = newSessionId();
    localStorage.setItem(SESSION_KEY, fresh);
    return fresh;
  } catch {
    return newSessionId();
  }
}

function isRestorableTurn(value: unknown): value is Turn {
  if (typeof value !== 'object' || value === null) return false;
  const t = value as Record<string, unknown>;
  return !t.pending && (t.result !== undefined || t.error !== undefined);
}

function restoreTurns(): readonly Turn[] {
  try {
    const raw = localStorage.getItem(TURNS_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed.filter(isRestorableTurn) : [];
  } catch {
    return [];
  }
}

/** 从工具轨迹里挑出给用户看的依据条目（文件名/规则号/命中行）。 */
function cleanAnswer(text: string): string {
  return text
    .replace(/\*\*(.+?)\*\*/g, '$1') // 去掉模型输出的粗体星号，纯文本展示
    .replace(/^#{1,6}\s+/gm, ''); // 去掉 markdown 标题符号
}

function stepItems(step: AgentResult['steps'][number]): readonly string[] {
  const items = step.result.items ?? [];
  if (step.result.kind === 'rules') {
    return items.slice(0, 4).map((x) => {
      const r = x as { id?: string; desc?: string };
      return r.id ? `[${r.id}] ${r.desc ?? ''}` : (r.desc ?? '—');
    });
  }
  if (step.result.kind === 'archive') {
    return items.slice(0, 4).map((x) => {
      const r = x as { file?: string; line?: number; excerpt?: string };
      return `${r.file ?? ''}${r.line ? ` · 第 ${r.line} 行` : ''}：${r.excerpt ?? ''}`;
    });
  }
  if (step.result.kind === 'review') {
    return items.slice(0, 4).map((x) => {
      const r = x as { ruleId?: string; line?: number; message?: string };
      return `[${r.ruleId ?? ''}] 第 ${r.line ?? ''} 行 · ${r.message ?? ''}`;
    });
  }
  if (step.result.kind === 'versionDiff') {
    const changes = step.result.changes ?? [];
    return changes.slice(0, 4).map((x) => {
      const c = x as { topic?: string; current?: string; old?: readonly string[] };
      return `${c.topic ?? ''}：现行「${c.current ?? ''}」，旧版「${(c.old ?? []).join('、')}」`;
    });
  }
  if (step.result.kind === 'timeline') {
    return items.slice(0, 6).map((x) => {
      const r = x as { date?: string; file?: string; line?: number; excerpt?: string };
      return `${r.date || '无日期'} · ${r.file ?? ''} 第 ${r.line ?? ''} 行：${r.excerpt ?? ''}`;
    });
  }
  if (step.result.kind === 'draft' || step.result.kind === 'revised') {
    const mode = step.result.mode === 'grounded' ? '逐段有据' : '含通识段落 · 需核实';
    return [
      `《${step.result.title ?? '未命名'}》`,
      `文体 ${step.result.style?.label ?? '自动'} · ${mode}`,
      `${step.result.paragraphCount ?? 0} 段 · ${step.result.sourceCount ?? 0} 条素材 · 规范命中 ${step.result.review?.total ?? 0} 项`,
    ];
  }
  if (step.result.kind === 'figures') {
    return items.slice(0, 6).map((x) => {
      const f = x as { sectionHeading?: string; caption?: string; weak?: boolean };
      return `${f.sectionHeading ?? '正文'}：${f.caption ?? ''}${f.weak ? '（需人工确认）' : ''}`;
    });
  }
  if (step.result.kind === 'export') {
    return [`格式 ${step.result.format ?? 'markdown'} · ${step.result.length ?? 0} 字符`];
  }
  if (step.result.kind === 'ideas') {
    return items.slice(0, 8).map((x) => {
      const r = x as { title?: string; published?: string; file?: string };
      return `${r.title ?? ''}${r.published ? ` · ${r.published}` : ''}${r.file ? ` · ${r.file}` : ''}`;
    });
  }
  return [];
}

/** 工具轨迹：流式过程中与成稿后共用一套展示，避免两处结构漂移。 */
function StepsView({ steps }: { steps: readonly AgentStep[] }) {
  if (steps.length === 0) {
    return <p className={s.ansNoTool}>本轮未调用工具，直接作答。</p>;
  }
  return (
    <>
      <div className={s.ansSrcHead}>执行轨迹</div>
      <div className={s.stepList}>
        {steps.map((step, i) => {
          const items = stepItems(step);
          return (
            <div className={s.step} key={`${step.callId}-${i}`}>
              <div className={s.stepHead}>
                <span className={s.stepIdx}>{i + 1}</span>
                <span className={s.stepTool}>{TOOL_LABEL[step.tool] ?? step.tool}</span>
                <span className={s.stepArgs}>{Object.values(step.args).join(' · ')}</span>
              </div>
              {items.length > 0 ? (
                <div className={s.stepItems}>
                  {items.map((line, j) => (
                    <div className={s.stepItem} key={j}>
                      {line}
                    </div>
                  ))}
                </div>
              ) : null}
              {step.result.kind === 'review' && step.result.counts ? (
                <div className={s.stepCount}>
                  命中 {step.result.counts.total} 项 · 错误 {step.result.counts.error} / 警告{' '}
                  {step.result.counts.warn}
                </div>
              ) : null}
              {['draft', 'revised', 'export'].includes(step.result.kind) ? (
                <ComposeReply
                  result={stepToComposeResult(step.result, step.result.kind === 'export')}
                  instruction={
                    step.result.kind === 'revised'
                      ? (step.result.instruction ?? '修改要求')
                      : undefined
                  }
                  versionNo={step.result.kind === 'revised' ? 2 : undefined}
                  platformId={step.result.platform?.id}
                />
              ) : null}
            </div>
          );
        })}
      </div>
    </>
  );
}

/** 资料库查询（Agent）：一句话进去，模型检索知识库自选工具，产出有出处的回答，辅助写公众号文章。 */
export default function Assistant() {
  const [draft, setDraft] = useState('');
  const [focused, setFocused] = useState(false);
  const [drafts, setDrafts] = useState<Draft[]>(loadDrafts);
  const [deepLinkId] = useState<string | null>(sessionFromHash);
  const [loadError, setLoadError] = useState('');
  const [sessionId, setSessionId] = useState<string>(() => deepLinkId ?? restoreSession());
  const [turns, setTurns] = useState<readonly Turn[]>(() => (deepLinkId ? [] : restoreTurns()));
  const [mode, setMode] = useState<'agent' | 'multi'>('agent');
  // 回合递增 id：初始值取已恢复回合的最大 id，避免与历史 id 撞号
  const [seq, setSeq] = useState<number>(() => turns.reduce((max, t) => Math.max(max, t.id), 0));

  // 从会话管理页跳转：拉取服务端历史并还原为回合视图
  useEffect(() => {
    if (!deepLinkId) return;
    let alive = true;
    void Promise.resolve().then(async () => {
      try {
        const detail = await getSession(deepLinkId);
        if (!alive) return;
        const restored = turnsFromHistory(detail.turns);
        setSessionId(detail.id);
        setTurns(restored);
        setSeq(restored.reduce((max, t) => Math.max(max, t.id), 0));
        setLoadError('');
        try {
          localStorage.setItem(SESSION_KEY, detail.id);
        } catch {
          // 存不下就只在本次页面内使用
        }
      } catch (err) {
        if (alive) setLoadError(err instanceof Error ? err.message : '会话加载失败');
      }
    });
    return () => {
      alive = false;
    };
  }, [deepLinkId]);

  // 已完成的回合落本地，刷新后接着读；正在流式的回合不存，避免半句残留
  useEffect(() => {
    try {
      localStorage.setItem(TURNS_KEY, JSON.stringify(turns.filter((t) => !t.pending)));
    } catch {
      // 隐私模式下 localStorage 不可写，对话仍可正常使用
    }
  }, [turns]);

  // 只在「发出新回合」时滚到该回合顶部，让对话从上往下读；
  // 流式 delta 不再强制置底，否则用户得从底部往上滑才能看到自己发的那条。
  const [scrollToId, setScrollToId] = useState<number | null>(null);

  useEffect(() => {
    if (scrollToId === null) return;
    document.getElementById(`turn-${scrollToId}`)?.scrollIntoView({ block: 'start' });
  }, [scrollToId]);

  // 左侧栏草稿：与写文章页共用 store，生成/删除后刷新
  useEffect(() => {
    const sync = () => setDrafts(loadDrafts());
    window.addEventListener('campus:drafts-changed', sync);
    void hydrateDrafts();
    return () => window.removeEventListener('campus:drafts-changed', sync);
  }, []);

  const openDraft = (id: string) => {
    // 草稿正文在写文章页继续改：带上 ?draft=<id>，写文章页挂载后自动打开这一篇
    window.location.hash = `#/compose?draft=${encodeURIComponent(id)}`;
  };

  const removeDraft = (id: string) => {
    setDrafts(persistDrafts(loadDrafts().filter((d) => d.id !== id)));
    void deleteDraftRemote(id);
  };

  const patch = (id: number, next: Partial<Turn>) =>
    setTurns((prev) => prev.map((t) => (t.id === id ? { ...t, ...next } : t)));

  /** 新对话：换会话 ID，本地与服务端记忆一起清掉。 */
  const startNew = async () => {
    const previous = sessionId;
    const fresh = newSessionId();
    setSessionId(fresh);
    setTurns([]);
    try {
      localStorage.setItem(SESSION_KEY, fresh);
      localStorage.removeItem(TURNS_KEY);
      await clearAgentMemory(previous);
    } catch {
      // 后端清理失败只影响旧会话残留，本地新会话已可用
    }
  };

  const send = async () => {
    const query = draft.trim();
    if (!query || turns.some((t) => t.pending)) return;
    const id = seq + 1;
    const useMulti = mode === 'multi';
    setSeq(id);
    setTurns((prev) => [...prev, { id, query, pending: true, mode }]);
    setScrollToId(id);
    setDraft('');

    // 把本轮之前的对话带进上下文；只取 user/assistant 文本，工具轨迹不入库
    const history: ChatTurn[] = turns.flatMap((t) => {
      const answer = t.result?.answer ?? t.multi?.answer;
      return answer
        ? [
            { role: 'user' as const, content: t.query },
            { role: 'assistant' as const, content: answer },
          ]
        : [];
    });

    if (useMulti) {
      // 多 Agent 协作：不走逐字回放，任务板事件实时推进，done 后一次性给出结果
      try {
        const result = await streamAgentMulti(
          query,
          history,
          {
            onMeta: (meta) => patch(id, { model: meta.model }),
            onEvent: (event) =>
              setTurns((prev) =>
                prev.map((t) =>
                  t.id === id ? { ...t, liveEvents: [...(t.liveEvents ?? []), event] } : t,
                ),
              ),
            onToken: (text) =>
              setTurns((prev) =>
                prev.map((t) =>
                  t.id === id ? { ...t, streamText: `${t.streamText ?? ''}${text}` } : t,
                ),
              ),
          },
          sessionId,
        );
        patch(id, {
          multi: result,
          model: result.model,
          pending: false,
          liveEvents: undefined,
          streamText: undefined,
        });
      } catch (err: unknown) {
        patch(id, {
          error: err instanceof Error ? err.message : '调用失败',
          pending: false,
          liveEvents: undefined,
          streamText: undefined,
        });
      }
      return;
    }

    // 模型 chunk 不均匀，逐字回放避免回答「一堆一堆」地跳。
    // 定义在 try 之外：出错时也要能停掉，否则回放会继续覆盖已清空的状态
    const typer = createTypewriter((shown) => {
      setTurns((prev) => prev.map((t) => (t.id === id ? { ...t, streamText: shown } : t)));
    });

    try {
      const result = await streamAgent(
        query,
        history,
        {
          onMeta: (model) => patch(id, { model }),
          onToolStart: (tool) => patch(id, { runningTool: TOOL_LABEL[tool] ?? tool }),
          onStep: (step) =>
            setTurns((prev) =>
              prev.map((t) =>
                t.id === id ? { ...t, streamSteps: [...(t.streamSteps ?? []), step] } : t,
              ),
            ),
          onDelta: (text) => typer.feed(text),
        },
        sessionId,
      );
      typer.stop();
      patch(id, {
        result,
        pending: false,
        streamText: undefined,
        streamSteps: undefined,
        runningTool: undefined,
      });
    } catch (err: unknown) {
      typer.stop();
      patch(id, {
        error: err instanceof Error ? err.message : '调用失败',
        pending: false,
        streamText: undefined,
        streamSteps: undefined,
        runningTool: undefined,
      });
    }
  };

  return (
    <div className={shell.shell}>
      <AppRail
        active="assistant"
        drafts={drafts.map((d) => ({
          id: d.id,
          topic: d.topic,
          at: d.at,
          platform: d.result.platform?.id === 'xhs' ? '小红书' : '公众号',
        }))}
        onOpenDraft={openDraft}
        onRemoveDraft={removeDraft}
      />
      <div className={shell.editor}>
        <div className={cs.page} data-focus={focused ? 'true' : 'false'}>
          <SoftBackdrop />
          <header className={cs.bar}>
            <a className={cs.back} href="#/">
              ← 返回首页
            </a>
            <span className={cs.barName}>资料库查询</span>
            <span className={cs.barTag}>查规范、翻档案、问选题，对话里直接用</span>
            <div className={s.modeSwitch} role="group" aria-label="协作模式">
              <button
                type="button"
                className={mode === 'agent' ? `${s.modeBtn} ${s.modeBtnActive}` : s.modeBtn}
                aria-pressed={mode === 'agent'}
                onClick={() => setMode('agent')}
                title="单 Agent：模型自选工具，逐个执行"
              >
                单 Agent
              </button>
              <button
                type="button"
                className={mode === 'multi' ? `${s.modeBtn} ${s.modeBtnActive}` : s.modeBtn}
                aria-pressed={mode === 'multi'}
                onClick={() => setMode('multi')}
                title="多 Agent：共享任务板 + 能力声明 + 协调器调度"
              >
                多 Agent 协作
              </button>
            </div>
            <button
              type="button"
              className={cs.newChat}
              onClick={() => void startNew()}
              disabled={turns.length === 0 || turns.some((t) => t.pending)}
              title="清空当前对话，开启新会话"
            >
              新对话
            </button>
          </header>

          <div className={cs.body}>
            <div className={cs.thread}>
              {turns.length === 0 && (
                <section className={cs.intro}>
                  <ComposeAvatar />
                  <ComposeTitle scene="查点什么" />
                  <div className={cs.suggestList} role="group" aria-label="示例提问">
                    {SUGGESTIONS.map((q) => (
                      <button
                        type="button"
                        key={q}
                        className={cs.suggest}
                        onClick={() => {
                          setDraft(q);
                        }}
                      >
                        {q}
                      </button>
                    ))}
                  </div>
                </section>
              )}

              <div className={cs.threadList} aria-live="polite">
                {loadError ? (
                  <p className={cs.errorText} role="alert">
                    历史会话加载失败：{loadError}
                  </p>
                ) : null}
                {turns.map((t) => (
                  <div className={cs.turn} id={`turn-${t.id}`} key={t.id}>
                    <div className={cs.userBubble}>{t.query}</div>
                    {t.pending ? (
                      <div className={cs.botMsg}>
                        <span className={s.ansTool}>
                          {t.mode === 'multi' ? '多 Agent' : 'Agent'}
                        </span>
                        {t.model ? <span className={s.ansAi}>{t.model}</span> : null}
                        {t.mode === 'multi' ? (
                          <>
                            <CollabPanel events={t.liveEvents ?? []} pending />
                            {t.streamText ? (
                              <p className={`${s.ansSummary} ${s.ansAiText}`}>
                                {cleanAnswer(t.streamText)}
                                <span className={s.streamCursor} aria-hidden="true" />
                              </p>
                            ) : null}
                          </>
                        ) : t.streamText ? (
                          <p className={`${s.ansSummary} ${s.ansAiText}`}>
                            {cleanAnswer(t.streamText)}
                            <span className={s.streamCursor} aria-hidden="true" />
                          </p>
                        ) : (
                          <p className={s.ansSummary}>
                            {t.runningTool
                              ? `正在执行「${t.runningTool}」…`
                              : '正在判断该用哪个工具…'}
                          </p>
                        )}
                        {t.mode !== 'multi' && t.streamSteps && t.streamSteps.length > 0 ? (
                          <StepsView steps={t.streamSteps} />
                        ) : null}
                      </div>
                    ) : t.error ? (
                      <div className={cs.botMsg}>
                        <p className={cs.errorText}>查询失败：{t.error}</p>
                        <p className={s.ansEmpty}>请确认后端服务正常，或稍后重试。</p>
                      </div>
                    ) : t.multi ? (
                      <div className={cs.botMsg}>
                        <span className={s.ansTool}>多 Agent</span>
                        <span className={s.ansAi}>{t.multi.intent?.label ?? '协作'}</span>
                        <p className={`${s.ansSummary} ${s.ansAiText}`}>
                          {cleanAnswer(t.multi.answer)}
                        </p>
                        <CollabPanel result={t.multi} />
                        <p className={s.ansAiNote}>
                          多 Agent
                          协作由协调器调度：理解、风险、上下文、成稿、质检、后处理、回复分工协作；事实与结论只来自本地知识库与规则引擎。
                        </p>
                      </div>
                    ) : t.result ? (
                      <div className={cs.botMsg}>
                        <span className={s.ansTool}>Agent</span>
                        {t.result.model ? <span className={s.ansAi}>{t.result.model}</span> : null}
                        {t.result.truncated ? (
                          <p className={s.ansTruncated}>本轮工具调用达到上限，结果可能不完整。</p>
                        ) : null}
                        <p className={`${s.ansSummary} ${s.ansAiText}`}>
                          {cleanAnswer(t.result.answer)}
                        </p>

                        {t.result.model || t.result.steps.length > 0 ? (
                          <StepsView steps={t.result.steps} />
                        ) : null}

                        {t.result.model ? (
                          <p className={s.ansAiNote}>
                            由 DeepSeek
                            组织回答；工具结果来自本地知识库与规则引擎，稿件合规性以规则引擎输出为准。
                          </p>
                        ) : null}
                      </div>
                    ) : null}
                  </div>
                ))}
              </div>
            </div>
          </div>

          <ComposeComposer
            value={draft}
            onChange={setDraft}
            onSend={() => void send()}
            placeholder="今天帮你查点什么？问规范、翻档案、找选题，一句话就行"
            ariaLabel="助手输入框"
            hint={
              mode === 'multi'
                ? '多 Agent 协作 · Enter 发送 · Shift+Enter 换行'
                : '资料库查询 · Enter 发送 · Shift+Enter 换行'
            }
            disabled={turns.some((t) => t.pending)}
            sendLabel="发送"
            minLength={1}
            onFocusChange={setFocused}
          />
        </div>
      </div>
    </div>
  );
}
