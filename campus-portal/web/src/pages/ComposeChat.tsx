import { useCallback, useEffect, useRef, useState } from 'react';
import {
  getTrace,
  postOutline,
  postOutlineRevise,
  postRevise,
  streamPipeline,
  type ComposePlatformId,
  type ComposeResult,
  type ComposeSource,
  type ComposeStyle,
  type ComposeStyleId,
  type PipelineOutline,
  type PipelineStepDef,
  type PipelineStepEvent,
} from '../lib/api';
import {
  hydrateDrafts,
  loadDrafts,
  MAX_DRAFTS,
  newDraftId,
  now,
  persistDrafts,
  type Draft,
} from '../lib/drafts';
import { handoffToDesk, takeReviewBack, type ReviewBack } from '../lib/reviewHandoff';
import { createTypewriter } from '../lib/typewriter';
import { DRAFT_OPEN } from './ComposeWrapped';
import { SoftBackdrop } from '../components/SoftBackdrop';
import { ComposeAvatar, ComposeTitle } from '../components/ComposeAvatar';
import { ComposeComposer } from '../components/ComposeComposer';
import { RunTracePanel } from '../components/RunTracePanel';
import s from '../styles/composeChat.module.css';

const PLATFORMS: readonly { id: ComposePlatformId; name: string }[] = [
  { id: 'wechat', name: '公众号' },
  { id: 'xhs', name: '小红书' },
];

/** 一条对话回合：用户提问气泡 + 回复（流式或成稿） */
type Turn = {
  readonly id: number;
  readonly query: string;
  readonly platform: ComposePlatformId;
  readonly style: ComposeStyleId;
  readonly instruction?: string;
  readonly pending?: boolean;
  readonly error?: string;
  readonly styleInfo?: ComposeStyle | null;
  readonly planned?: readonly PipelineStepDef[];
  readonly steps?: readonly PipelineStepEvent[];
  /** 大纲规划：先规划再成稿时，展示在成稿气泡上方 */
  readonly outline?: PipelineOutline;
  /** 大纲确认阶段：generating 生成中 / review 待确认 / done 已确认并成稿 */
  readonly outlineStage?: 'generating' | 'review' | 'done';
  /** 待确认大纲的用户可编辑草稿（标题/小标题/要点），确认时回传 */
  readonly outlineDraft?: PipelineOutline;
  readonly raw?: string;
  readonly result?: ComposeResult;
  readonly versions?: readonly ComposeResult[];
  readonly versionIndex?: number;
  readonly revising?: boolean;
  /** 成稿正文默认折叠（只留标题/导语预览），点开才展开全文 */
  readonly collapsed?: boolean;
  /** 这篇成稿在草稿箱里的 id（校稿台回写改稿时据此定位） */
  readonly draftId?: string;
  /** 服务端运行轨迹 id（meta 事件携带，用于「运行轨迹」面板拉完整记录） */
  readonly runId?: string;
};

/** 大纲卡片：确认阶段可原地编辑（标题/各节小标题与要点），确认后才继续写成稿。 */
function OutlineCard({
  outline,
  stage,
  onChange,
  onConfirm,
}: {
  outline: PipelineOutline;
  stage?: 'generating' | 'review' | 'done';
  onChange?: (next: PipelineOutline) => void;
  onConfirm?: () => void;
}) {
  const sections = outline.sections ?? [];
  if (sections.length === 0) return null;
  const review = stage === 'review';
  const updateSection = (i: number, heading: string) => {
    if (!onChange) return;
    onChange({
      ...outline,
      sections: sections.map((sec, idx) => (idx === i ? { ...sec, heading } : sec)),
    });
  };
  return (
    <div className={s.outlineCard} role="note" aria-label="文章大纲">
      <div className={s.outlineHead}>
        <span className={s.outlineBadge}>大纲</span>
        {review ? (
          <input
            className={s.outlineTitleInput}
            value={outline.title ?? ''}
            onChange={(e) => onChange?.({ ...outline, title: e.target.value })}
            placeholder="文章标题"
            aria-label="大纲标题"
          />
        ) : (
          outline.title && <span className={s.outlineTitle}>{outline.title}</span>
        )}
      </div>
      <ol className={s.outlineList}>
        {sections.map((sec, i) => (
          <li className={s.outlineSec} key={i}>
            {review ? (
              <div className={s.outlineRow}>
                <span className={s.outlineNum}>{i + 1}</span>
                <input
                  className={s.outlineHeadingInput}
                  value={sec.heading}
                  onChange={(e) => updateSection(i, e.target.value)}
                  placeholder="小节标题"
                  aria-label={`第 ${i + 1} 节小标题`}
                />
              </div>
            ) : (
              <>{sec.heading && <strong>{sec.heading}</strong>}</>
            )}
          </li>
        ))}
      </ol>
      {review ? (
        <div className={s.outlineActions}>
          <button
            type="button"
            className={s.outlineConfirm}
            onClick={onConfirm}
            aria-label="确认成稿"
          >
            确认成稿
          </button>
          <span className={s.outlineHint}>可直接改标题或某一节小标题，确认后按各节主题分别检索素材成稿</span>
        </div>
      ) : (
        <p className={s.outlineCondense}>
          {stage === 'generating' ? '正在生成大纲…' : stage === 'done' ? '已按此大纲成稿（按新大纲关键词重新检索素材）' : '成稿按此大纲展开'}
        </p>
      )}
    </div>
  );
}

/** 把文章结构拼回纯文本（改稿基准正文）。 */
function articleToText(article: ComposeResult['article']): string {
  return article.sections
    .map((sec) => [sec.heading, ...sec.paragraphs.map((p) => p.text)].filter(Boolean).join('\n'))
    .join('\n\n');
}

const MAX_VERSIONS = 4;

let seqId = 0;
const nextId = () => ++seqId;

/** 写文章页（对话版）：左侧是草稿栏，右侧是消息流：提问气泡 + 成稿回复。 */
export default function ComposeChat() {
  const [turns, setTurns] = useState<readonly Turn[]>([]);
  const [draft, setDraft] = useState('');
  const [platform, setPlatform] = useState<ComposePlatformId>('wechat');
  const [focused, setFocused] = useState(false);
  const [style] = useState<ComposeStyleId>('auto');
  // 预览开关：先规划大纲再成稿（实测无稳定收益、耗时约 +1 倍，默认关，可手动开启对比）
  const [useOutline, setUseOutline] = useState(false);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  /** 成稿后「只重写某一节」：当前展开改写面板的小节 / 正在重写的小节 / 出错信息 */
  const [sectionEdit, setSectionEdit] = useState<{
    turnId: number;
    index: number;
    instruction: string;
  } | null>(null);
  const [sectionBusy, setSectionBusy] = useState<{ turnId: number; index: number } | null>(null);
  const [sectionError, setSectionError] = useState<string | null>(null);

  // 草稿栏点击草稿 → 还原成一条已完成的回合
  useEffect(() => {
    const onOpen = (e: Event) => {
      const d = (e as CustomEvent<{ id: string; topic: string; result: ComposeResult }>).detail;
      if (!d) return;
      // 打开草稿 = 切到这一篇：清掉当前对话，只留这一个回合，避免旧回合内容混着看
      setTurns([
        {
          id: nextId(),
          query: d.topic,
          platform: d.result.platform?.id ?? 'wechat',
          style: d.result.style.id as ComposeStyleId,
          result: d.result,
          versions: [d.result],
          versionIndex: 0,
          draftId: d.id,
          collapsed: false,
        },
      ]);
    };
    const onNew = () => setTurns([]);
    window.addEventListener(DRAFT_OPEN, onOpen);
    window.addEventListener('campus:new-article', onNew);
    return () => {
      window.removeEventListener(DRAFT_OPEN, onOpen);
      window.removeEventListener('campus:new-article', onNew);
    };
  }, []);

  // 新回合到来时滚到该回合顶部
  useEffect(() => {
    const last = scrollRef.current?.lastElementChild;
    last?.scrollIntoView?.({ block: 'start', behavior: 'smooth' });
  }, [turns.length]);

  const patch = useCallback(
    (id: number, next: Partial<Turn>) =>
      setTurns((prev) => prev.map((t) => (t.id === id ? { ...t, ...next } : t))),
    [],
  );

  // 底部输入框最后一轮有可改稿件且已有内容时，发送的是改稿要求而不是新选题
  const lastDone = [...turns].reverse().find((t) => t.result);
  const latest = turns[turns.length - 1];
  const revising = Boolean(lastDone && latest?.id === lastDone.id && !latest?.pending);

  /** 成稿入口：勾了大纲规划就先出大纲；否则直接一次成稿。 */
  const outlineReviewTurn = turns.find((t) => t.outlineStage === 'review');
  const send = async () => {
    const clean = draft.trim();
    if (clean.length < 2 || turns.some((t) => t.pending)) return;
    if (outlineReviewTurn) {
      setDraft('');
      await reviseOutlineTurn(outlineReviewTurn.id, clean);
      return;
    }
    if (revising && lastDone) {
      setDraft('');
      await revise(lastDone, clean);
      return;
    }
    setDraft('');
    if (useOutline) {
      await startOutline(clean);
      return;
    }
    await runCompose(clean);
  };

  /** 只出大纲、不写成稿：停在待确认，用户可改可确认。 */
  const startOutline = async (topic: string) => {
    const id = nextId();
    setTurns((prev) => [
      ...prev,
      { id, query: topic, platform, style, versionIndex: 0, outlineStage: 'generating' },
    ]);
    try {
      const outline = await postOutline(topic, style, platform);
      setTurns((prev) =>
        prev.map((t) =>
          t.id === id ? { ...t, outline, outlineDraft: outline, outlineStage: 'review' } : t,
        ),
      );
    } catch (err) {
      setTurns((prev) =>
        prev.map((t) =>
          t.id === id
            ? {
                ...t,
                outlineStage: undefined,
                error: err instanceof Error ? err.message : '大纲生成失败，请稍后重试',
              }
            : t,
        ),
      );
    }
  };

  /** 用户确认大纲后成稿：带着（可能改过的）大纲走流水线，跳过自动规划。 */
  const confirmOutline = async (turnId: number) => {
    const turn = turns.find((t) => t.id === turnId);
    if (!turn || turn.outlineStage !== 'review') return;
    const outline = turn.outlineDraft ?? turn.outline;
    if (!outline) return;
    setTurns((prev) =>
      prev.map((t) => (t.id === turnId ? { ...t, outlineStage: 'done', pending: true } : t)),
    );
    await runCompose(turn.query, outline, turnId);
  };

  /** 底部输入框改大纲兜底：重生成大纲，仍停在待确认。 */
  const reviseOutlineTurn = async (turnId: number, instruction: string) => {
    const turn = turns.find((t) => t.id === turnId);
    const base = turn?.outlineDraft ?? turn?.outline;
    if (!turn || !base || turn.outlineStage !== 'review') return;
    setTurns((prev) =>
      prev.map((t) => (t.id === turnId ? { ...t, outlineStage: 'generating' as const } : t)),
    );
    try {
      const next = await postOutlineRevise(turn.query, base, instruction, turn.style, turn.platform);
      setTurns((prev) =>
        prev.map((t) => (t.id === turnId ? { ...t, outline: next, outlineDraft: next, outlineStage: 'review' } : t)),
      );
    } catch (err) {
      setTurns((prev) =>
        prev.map((t) =>
          t.id === turnId
            ? {
                ...t,
                outlineStage: 'review',
                error: err instanceof Error ? err.message : '大纲修改失败，请稍后重试',
              }
            : t,
        ),
      );
    }
  };

  /** 真正跑成稿流水线（确认大纲后 / 未开大纲直接发送 都走这里）。 */
  const runCompose = async (topic: string, confirmedOutline?: PipelineOutline, turnId?: number) => {
    const id = turnId ?? nextId();
    if (turnId === undefined) {
      setTurns((prev) => [
        ...prev,
        { id, query: topic, platform, style, pending: true, versions: [], versionIndex: 0 },
      ]);
    }
    const clean = topic;
    let metaStyle: ComposeStyle | null = null;
    const typer = createTypewriter((shown) => patch(id, { raw: shown }));
    try {
      const result = await streamPipeline(
        clean,
        style,
        {
          onMeta: (meta, planned, _sourceCount) => {
            metaStyle = meta;
            patch(id, { styleInfo: meta, planned });
          },
          onRunId: (runId) => patch(id, { runId }),
          onStep: (step) =>
            setTurns((prev) =>
              prev.map((t) =>
                t.id === id
                  ? {
                      ...t,
                      steps: [...(t.steps ?? []), step],
                      outline: step.outline ?? t.outline,
                    }
                  : t,
              ),
            ),
          onDelta: (text) => typer.feed(text),
        },
        true,
        platform,
        undefined,
        useOutline,
        undefined,
        confirmedOutline,
      );
      typer.stop();
      const draftId = newDraftId();
      persistDrafts(
        [{ id: draftId, at: now(), topic: clean, result }, ...loadDrafts()].slice(0, MAX_DRAFTS),
      );
      window.dispatchEvent(new Event('campus:drafts-changed'));
      patch(id, {
        result,
        versions: [result],
        versionIndex: 0,
        draftId,
        collapsed: true,
        pending: false,
        raw: undefined,
        styleInfo: metaStyle,
      });
    } catch (err) {
      typer.stop();
      patch(id, {
        pending: false,
        raw: undefined,
        error: err instanceof Error ? err.message : '一键成稿失败，请稍后重试',
      });
    }
  };

  /** 改稿核心：给定基准正文与成稿元信息，把修改要求作为新气泡追加在下方，回复是新版本。 */
  const reviseFrom = useCallback(
    async (base: {
      /** 调用方已建好回合时传入，避免重复追加一条 */
      turnId?: number;
      articleText: string;
      title?: string;
      topics: string;
      sources: readonly ComposeSource[];
      rules: readonly Record<string, unknown>[];
      styleId: string;
      platform: ComposePlatformId;
      query: string;
      instruction: string;
      versions: readonly ComposeResult[];
      draftId?: string;
    }) => {
      const clean = base.instruction.trim();
      if (!clean) return;
      const id = base.turnId ?? nextId();
      if (base.turnId === undefined) {
        // 普通改稿：新增一条改稿回合（保留原回合，新版本追加在下方）
        if (turns.some((t) => t.pending)) return;
        setTurns((prev) => [
          ...prev,
          {
            id,
            query: `修改：${clean}`,
            platform: base.platform,
            style: base.styleId as ComposeStyleId,
            instruction: clean,
            pending: true,
            versions: [],
            versionIndex: 0,
          },
        ]);
      } else {
        // 校稿台回写：回合已带着原稿载入，这里把它标成改稿回合（显示修改气泡与生成中）
        patch(id, {
          query: `修改：${clean}`,
          instruction: clean,
          pending: true,
          versions: base.versions,
          versionIndex: 0,
        });
      }
      try {
        // 改稿接口吃结构化 article；这里用当前文本重新组装一个最小 article，标题沿用原稿
        const composed = {
          topic: base.query,
          article: {
            title: base.title || base.query,
            lead: '',
            sections: [
              {
                heading: '',
                paragraphs: base.articleText
                  .split(/\n+/)
                  .map((l) => l.trim())
                  .filter(Boolean)
                  .map((text) => ({ text, cites: [] as string[] })),
              },
            ],
            imageSuggestions: [],
          },
          markdown: '',
          html: '',
          sources: base.sources,
          rules: base.rules,
          meta: { terms: [], scanned: 0 },
          citations: {
            cited: [],
            uncitedParagraphs: 0,
            invalidCites: [],
            paragraphCount: 0,
            grounded: true,
          },
          review: { counts: { total: 0, error: 0, warn: 0, info: 0 }, findings: [] },
          style: { id: base.styleId, name: '', auto: false, platform: base.platform },
        } as unknown as ComposeResult;
        const next = await postRevise({
          topic: base.topics,
          instruction: clean,
          article: composed.article,
          sources: base.sources,
          rules: base.rules,
          style: base.styleId,
          platform: base.platform,
        });
        const versions = [...base.versions, next].slice(-MAX_VERSIONS);
        // 草稿同步为最新版本：优先按 draftId 定位，其次按选题
        const list = loadDrafts();
        const idx = base.draftId ? list.findIndex((d) => d.id === base.draftId) : -1;
        const target = idx >= 0 ? idx : list.findIndex((d) => d.topic === base.query);
        if (target >= 0) {
          persistDrafts(list.map((d, i) => (i === target ? { ...d, at: now(), result: next } : d)));
        }
        window.dispatchEvent(new Event('campus:drafts-changed'));
        patch(id, {
          result: next,
          versions,
          versionIndex: versions.length - 1,
          styleInfo: {
            id: next.style.id,
            name: next.style.name,
            auto: false,
            platform: next.style.platform,
          },
          pending: false,
          collapsed: false,
          draftId: base.draftId,
        });
        window.dispatchEvent(new Event('campus:drafts-changed'));
      } catch (err) {
        patch(id, {
          pending: false,
          error: err instanceof Error ? err.message : '改稿失败，请稍后重试',
        });
      }
    },
    [patch, turns],
  );

  /** 改稿：保留原回合，把用户的修改要求作为新气泡追加在下方，回复是新版本。 */
  const revise = async (turn: Turn, instruction: string) => {
    const base = turn.result;
    if (!base || !instruction.trim() || turn.pending) return;
    await reviseFrom({
      articleText: articleToText(base.article),
      title: base.article.title,
      topics: turn.query,
      sources: base.sources,
      rules: base.rules,
      styleId: base.style.id,
      platform: base.platform?.id ?? turn.platform,
      query: turn.query,
      instruction,
      versions: turn.versions ?? [base],
      draftId: turn.draftId,
    });
  };

  /** 成稿后只重写某一节：其余小节、标题、导语原样保留，结果直接替换当前版本并同步草稿箱。 */
  const rewriteSection = async (turn: Turn, index: number, instruction: string) => {
    const base = turn.result;
    if (!base || sectionBusy) return;
    const clean = instruction.trim() || '围绕本节小标题重写这一节，内容更具体充实';
    setSectionBusy({ turnId: turn.id, index });
    setSectionError(null);
    try {
      const next = await postRevise({
        topic: turn.query,
        instruction: clean,
        article: base.article,
        sources: base.sources,
        rules: base.rules,
        style: base.style.id,
        platform: turn.platform,
        sectionIndex: index,
      });
      const versions = [...(turn.versions ?? [base]), next].slice(-MAX_VERSIONS);
      patch(turn.id, { result: next, versions, versionIndex: versions.length - 1, collapsed: false });
      const list = loadDrafts();
      const idx = turn.draftId ? list.findIndex((d) => d.id === turn.draftId) : -1;
      const target = idx >= 0 ? idx : list.findIndex((d) => d.topic === turn.query);
      if (target >= 0) {
        persistDrafts(
          list.map((d, i) => (i === target ? { ...d, at: now(), result: next } : d)),
        );
      }
      window.dispatchEvent(new Event('campus:drafts-changed'));
      setSectionEdit(null);
    } catch (err) {
      setSectionError(err instanceof Error ? err.message : '重写本节失败，请稍后重试');
    } finally {
      setSectionBusy(null);
    }
  };

  const busy = turns.some((t) => t.pending);

  // 校稿台回写改稿：从校稿台带着选中的问题跳回来，直接对那篇稿生成新版本。
  // 先载入原稿回合（用户立刻能看到稿件），再自动发起改稿；找不到草稿时先 hydrate 再试。
  const reviewBackHandled = useRef(false);
  const pendingBack = useRef<{
    id: number;
    instruction: string;
    target: { id: string; topic: string; result: ComposeResult };
  } | null>(null);

  /** 用回写数据把原稿载入成回合，并发起改稿。 */
  const startReviewBack = useCallback(
    (back: ReviewBack, target: Draft) => {
      const articleText = back.text.trim() || articleToText(target.result.article);
      const instruction = back.instruction.trim();
      if (!articleText || !instruction) return;
      const openingId = nextId();
      pendingBack.current = { id: openingId, instruction, target };
      const timer = window.setTimeout(() => {
        const job = pendingBack.current;
        pendingBack.current = null;
        if (!job) return;
        setTurns(() => [
          {
            id: job.id,
            query: job.target.topic,
            platform: job.target.result.platform?.id ?? 'wechat',
            style: job.target.result.style.id as ComposeStyleId,
            result: job.target.result,
            versions: [job.target.result],
            versionIndex: 0,
            draftId: job.target.id,
            collapsed: false,
          },
        ]);
        // 通知外壳把侧栏草稿箱的选中态切到这一篇
        window.dispatchEvent(
          new CustomEvent('campus:active-draft', { detail: { id: job.target.id } }),
        );
        void reviseFrom({
          turnId: job.id,
          articleText,
          title: job.target.result.article.title,
          topics: job.target.topic,
          sources: job.target.result.sources,
          rules: job.target.result.rules,
          styleId: job.target.result.style.id,
          platform: job.target.result.platform?.id ?? 'wechat',
          query: job.target.topic,
          instruction: job.instruction,
          versions: [job.target.result],
          draftId: job.target.id,
        });
      }, 0);
      return timer;
    },
    [reviseFrom],
  );

  useEffect(() => {
    if (reviewBackHandled.current) return;
    reviewBackHandled.current = true;
    const back = takeReviewBack();
    if (!back) return;
    const findTarget = () => {
      const list = loadDrafts();
      const byId = back.draftId ? list.find((d) => d.id === back.draftId) : undefined;
      if (byId) return byId;
      // 没有 id 或 id 对不上：按标题、再按选题匹配（校稿台顶部显示的就是标题）
      return (
        list.find((d) => d.result.article.title === back.name) ??
        list.find((d) => d.topic === back.name)
      );
    };
    const target = findTarget();
    if (target) {
      void startReviewBack(back, target);
      return;
    }
    // 本地没有这篇（换设备 / 清缓存 / 后端刚恢复）：先向后端拉一次草稿再试
    void hydrateDrafts().then(() => {
      const again = findTarget();
      if (!again) return;
      // 校验后仍在挂载期之外，直接用新回合接管当前对话
      window.dispatchEvent(
        new CustomEvent('campus:review-back-ready', { detail: { back, target: again } }),
      );
    });
    const onReady = (e: Event) => {
      const { back: b, target: t } = (e as CustomEvent<{ back: ReviewBack; target: Draft }>).detail;
      if (b && t) void startReviewBack(b, t);
    };
    window.addEventListener('campus:review-back-ready', onReady);
    return () => window.removeEventListener('campus:review-back-ready', onReady);
  }, [startReviewBack]);

  return (
    <div className={s.page} data-focus={focused ? 'true' : 'false'}>
      <SoftBackdrop />
      <header className={s.bar}>
        <a className={s.back} href="#/">
          ← 返回首页
        </a>
        <span className={s.barName}>写文章</span>
        <span className={s.barTag}>一句话 → 成稿，对话里继续改</span>
      </header>

      <div className={s.body} ref={scrollRef}>
        <div className={s.thread}>
          {turns.length === 0 && (
            <section className={s.intro}>
              <ComposeAvatar />
              <ComposeTitle scene="写点什么" />
              <div className={s.platformRow} role="group" aria-label="发布平台">
                {PLATFORMS.map((p) => (
                  <button
                    key={p.id}
                    type="button"
                    className={`${s.chip} ${platform === p.id ? s.chipOn : ''}`}
                    onClick={() => setPlatform(p.id)}
                    aria-pressed={platform === p.id}
                  >
                    {p.name}
                  </button>
                ))}
              </div>
              <label className={s.outlineToggle}>
                <input
                  type="checkbox"
                  checked={useOutline}
                  onChange={(e) => setUseOutline(e.target.checked)}
                />
                先列大纲再成稿（预览）
              </label>
              <div className={s.suggestList} role="group" aria-label="示例提问">
                {['写一篇介绍学校最新科研进展的推文', '写一篇校园开放日的小红书笔记'].map((q) => (
                  <button
                    key={q}
                    type="button"
                    className={s.suggest}
                    onClick={() => {
                      if (q.includes('小红书')) setPlatform('xhs');
                      setDraft(q);
                    }}
                  >
                    {q} ↗
                  </button>
                ))}
              </div>
            </section>
          )}

          {turns.map((t) => (
            <div className={s.turn} key={t.id}>
              <div className={`${s.userBubble} ${t.instruction ? s.reviseBubble : ''}`}>
                {t.instruction ? (
                  <>
                    <span className={s.reviseTag}>修改</span>
                    {t.instruction}
                  </>
                ) : (
                  t.query
                )}
              </div>

              {(t.outlineDraft ?? t.outline) && (
                <OutlineCard
                  outline={(t.outlineDraft ?? t.outline) as PipelineOutline}
                  stage={t.outlineStage}
                  onChange={(next) => patch(t.id, { outlineDraft: next })}
                  onConfirm={() => void confirmOutline(t.id)}
                />
              )}

              {t.pending && (
                <div className={s.botMsg}>
                  {t.steps && t.steps.length > 0 ? (
                    <div className={s.steps}>
                      {t.steps.map((st, i) => (
                        <span className={s.stepChip} key={i}>
                          ✓ {st.label}
                        </span>
                      ))}
                    </div>
                  ) : (
                    <p className={s.thinking}>
                      {t.styleInfo
                        ? `${t.styleInfo.name} · 检索素材、成稿中…`
                        : '正在检索语料、构思结构…'}
                    </p>
                  )}
                </div>
              )}

              {t.error && (
                <div className={s.botMsg}>
                  <p className={s.errorText} role="alert">
                    {t.error}
                  </p>
                </div>
              )}

              {t.result && (
                <div className={s.botMsg}>
                  <div className={s.replyHead}>
                    <span className={s.replyBadge}>
                      {t.instruction
                        ? `修改版 · v${t.versions?.length ?? 1}`
                        : t.result.platform?.id === 'xhs'
                          ? '小红书笔记'
                          : '成稿'}
                    </span>
                    {t.styleInfo && (
                      <span className={s.replyMeta}>
                        {t.styleInfo.auto ? `自动 · ${t.styleInfo.name}` : t.styleInfo.name}
                      </span>
                    )}
                    {t.result.citations.mode === 'general' && (
                      <span className={s.warnMeta}>
                        {(t.result.citations.generalParagraphs ?? 0) > 0
                          ? `${t.result.citations.generalParagraphs} 段通识 · 需核对`
                          : '部分通识'}
                      </span>
                    )}
                    <span className={s.replySpacer} />
                    <RunTracePanel
                      runId={t.runId}
                      board={t.result.pipeline?.board}
                      steps={t.steps}
                      onLoadDetail={getTrace}
                    />
                  </div>
                  <h2 className={s.articleTitle}>{t.result.article.title}</h2>
                  {t.result.article.lead && <p className={s.lead}>{t.result.article.lead}</p>}
                  {!t.collapsed && (
                    <>
                      {t.result.article.sections.map((sec, si) => (
                        <section className={s.sec} key={si}>
                          <div className={sec.heading ? s.secHead : s.secHeadBare}>
                            {sec.heading && <h3 className={s.secHeading}>{sec.heading}</h3>}
                            <button
                              type="button"
                              className={s.secRewriteBtn}
                              aria-label={`重写第 ${si + 1} 节`}
                              onClick={() => {
                                setSectionError(null);
                                setSectionEdit({ turnId: t.id, index: si, instruction: '' });
                              }}
                            >
                              重写本节
                            </button>
                          </div>
                          {sectionEdit?.turnId === t.id && sectionEdit.index === si && (
                            <div className={s.secRewritePanel}>
                              <input
                                className={s.secRewriteInput}
                                value={sectionEdit.instruction}
                                onChange={(e) =>
                                  setSectionEdit({ ...sectionEdit, instruction: e.target.value })
                                }
                                onKeyDown={(e) => {
                                  if (e.key === 'Enter') {
                                    e.preventDefault();
                                    void rewriteSection(t, si, sectionEdit.instruction);
                                  }
                                }}
                                placeholder="输入要求（可留空，直接按本节小标题重写）"
                                aria-label={`第 ${si + 1} 节重写要求`}
                              />
                              <button
                                type="button"
                                className={s.secRewriteGo}
                                aria-label={`开始重写第 ${si + 1} 节`}
                                disabled={sectionBusy !== null}
                                onClick={() => void rewriteSection(t, si, sectionEdit.instruction)}
                              >
                                {sectionBusy?.turnId === t.id && sectionBusy.index === si ? '重写中…' : '重写'}
                              </button>
                              <button
                                type="button"
                                className={s.secRewriteCancel}
                                onClick={() => setSectionEdit(null)}
                              >
                                取消
                              </button>
                            </div>
                          )}
                          {sectionError && sectionEdit?.turnId === t.id && sectionEdit.index === si && (
                            <p className={s.secRewriteError} role="alert">
                              {sectionError}
                            </p>
                          )}
                          {sectionBusy?.turnId === t.id && sectionBusy.index === si && (
                            <p className={s.secRewriting}>正在重写本节，其他小节保持不变…</p>
                          )}
                          {sec.paragraphs.map((p, pi) => (
                            <p className={s.para} key={pi}>
                              {p.text}
                              {t.platform !== 'xhs' &&
                                p.cites.map((c) => (
                                  <span className={s.cite} key={c}>
                                    [{c}]
                                  </span>
                                ))}
                            </p>
                          ))}
                        </section>
                      ))}
                      {t.result.article.tags && t.result.article.tags.length > 0 && (
                        <div className={s.tags}>
                          {t.result.article.tags.map((tag) => (
                            <span className={s.tag} key={tag}>
                              {tag}
                            </span>
                          ))}
                        </div>
                      )}
                    </>
                  )}
                  {t.collapsed && (
                    <button
                      type="button"
                      className={s.expandBar}
                      onClick={() => patch(t.id, { collapsed: false })}
                      aria-expanded={false}
                    >
                      展开全文
                      <span className={s.expandMeta}>
                        {t.result.article.sections.reduce((n, sec) => n + sec.paragraphs.length, 0)}{' '}
                        段
                      </span>
                      <span className={s.expandArrow} aria-hidden="true">
                        ↓
                      </span>
                    </button>
                  )}
                  {!t.collapsed && (
                    <button
                      type="button"
                      className={s.collapseBar}
                      onClick={() => patch(t.id, { collapsed: true })}
                      aria-expanded
                    >
                      收起正文 ↑
                    </button>
                  )}

                  {/* 旧的操作条（评价/保存最终版/复制排版/复制 Markdown）换成导入校稿台 */}
                  <div className={s.actions} role="toolbar" aria-label="文章操作">
                    <button
                      type="button"
                      className={s.actPrimary}
                      onClick={() =>
                        handoffToDesk(
                          articleToText(t.result!.article),
                          t.result!.article.title || t.query,
                          t.draftId,
                        )
                      }
                    >
                      导入校稿台 →
                    </button>
                  </div>
                </div>
              )}
            </div>
          ))}
        </div>
      </div>

      <ComposeComposer
        value={draft}
        onChange={setDraft}
        onSend={() => void send()}
        placeholder={
          outlineReviewTurn
            ? '想改大纲就直说，例如：第二节换成讲招生政策、标题再短一点；只输新主题词会整份重写'
            : revising
              ? '不满意就直说怎么改，例如：标题再短一点、把第二部分展开'
              : '今天想写点什么？一句话就行，Enter 成稿'
        }
        ariaLabel="文章选题输入框"
        hint={
          outlineReviewTurn
            ? '改大纲 · Enter 重生成大纲（确认或改完后再成稿） · Shift+Enter 换行'
            : revising
              ? '修改要求 · Enter 在原稿上改 · Shift+Enter 换行'
              : `${platform === 'xhs' ? '小红书' : '公众号'} · Enter 成稿 · Shift+Enter 换行`
        }
        disabled={busy}
        sendLabel="一键成稿"
        minLength={2}
        onFocusChange={setFocused}
      />
    </div>
  );
}
