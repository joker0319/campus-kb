import { useEffect, useRef, useState } from 'react';
import {
  postRevise,
  streamPipeline,
  type ComposePlatformId,
  type ComposeResult,
  type ComposeStyle,
  type ComposeStyleId,
  type PipelineStepDef,
  type PipelineStepEvent,
} from '../lib/api';
import { MAX_DRAFTS, newDraftId, now, persistDrafts, loadDrafts } from '../lib/drafts';
import { handoffToDesk } from '../lib/reviewHandoff';
import { createTypewriter } from '../lib/typewriter';
import { DRAFT_OPEN } from './ComposeWrapped';
import { SoftBackdrop } from '../components/SoftBackdrop';
import { ComposeAvatar, ComposeTitle } from '../components/ComposeAvatar';
import { ComposeComposer } from '../components/ComposeComposer';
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
  readonly raw?: string;
  readonly result?: ComposeResult;
  readonly versions?: readonly ComposeResult[];
  readonly versionIndex?: number;
  readonly revising?: boolean;
  /** 成稿正文默认折叠（只留标题/导语预览），点开才展开全文 */
  readonly collapsed?: boolean;
};

let seqId = 0;
const nextId = () => ++seqId;

/** 写文章页（对话版）：左侧是草稿栏，右侧是消息流：提问气泡 + 成稿回复。 */
export default function ComposeChat() {
  const [turns, setTurns] = useState<readonly Turn[]>([]);
  const [draft, setDraft] = useState('');
  const [platform, setPlatform] = useState<ComposePlatformId>('wechat');
  const [focused, setFocused] = useState(false);
  const [style] = useState<ComposeStyleId>('auto');
  const scrollRef = useRef<HTMLDivElement | null>(null);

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

  const patch = (id: number, next: Partial<Turn>) =>
    setTurns((prev) => prev.map((t) => (t.id === id ? { ...t, ...next } : t)));

  // 底部输入框最后一轮有可改稿件且已有内容时，发送的是改稿要求而不是新选题
  const lastDone = [...turns].reverse().find((t) => t.result);
  const latest = turns[turns.length - 1];
  const revising = Boolean(lastDone && latest?.id === lastDone.id && !latest?.pending);

  const send = async () => {
    const clean = draft.trim();
    if (clean.length < 2 || turns.some((t) => t.pending)) return;
    if (revising && lastDone) {
      setDraft('');
      await revise(lastDone, clean);
      return;
    }
    const id = nextId();
    setTurns((prev) => [
      ...prev,
      { id, query: clean, platform, style, pending: true, versions: [], versionIndex: 0 },
    ]);
    setDraft('');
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
          onStep: (step) =>
            setTurns((prev) =>
              prev.map((t) => (t.id === id ? { ...t, steps: [...(t.steps ?? []), step] } : t)),
            ),
          onDelta: (text) => typer.feed(text),
        },
        true,
        platform,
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

  /** 改稿：保留原回合，把用户的修改要求作为新气泡追加在下方，回复是新版本。 */
  const revise = async (turn: Turn, instruction: string) => {
    const base = turn.result;
    if (!base || !instruction.trim() || turn.pending) return;
    const clean = instruction.trim();
    const id = nextId();
    setTurns((prev) => [
      ...prev,
      {
        id,
        query: `修改：${clean}`,
        platform: turn.platform,
        style: turn.style,
        instruction: clean,
        pending: true,
        versions: [],
        versionIndex: 0,
      },
    ]);
    try {
      const next = await postRevise({
        topic: turn.query,
        instruction: clean,
        article: base.article,
        sources: base.sources,
        rules: base.rules,
        style: base.style.id,
        platform: base.platform?.id ?? turn.platform,
      });
      // 返回文章的「版本」是同一篇的后续版本：保留原回合，把新版本挂在新回合里
      const versions = [...(turn.versions ?? [base]), next].slice(-4);
      persistDrafts(
        loadDrafts().map((d) => (d.topic === turn.query ? { ...d, at: now(), result: next } : d)),
      );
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
      });
      window.dispatchEvent(new Event('campus:drafts-changed'));
    } catch (err) {
      patch(id, {
        pending: false,
        error: err instanceof Error ? err.message : '改稿失败，请稍后重试',
      });
    }
  };

  const busy = turns.some((t) => t.pending);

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
                  </div>
                  <h2 className={s.articleTitle}>{t.result.article.title}</h2>
                  {t.result.article.lead && <p className={s.lead}>{t.result.article.lead}</p>}
                  {!t.collapsed && (
                    <>
                      {t.result.article.sections.map((sec, si) => (
                        <section className={s.sec} key={si}>
                          {sec.heading && <h3 className={s.secHeading}>{sec.heading}</h3>}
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
                          t
                            .result!.article.sections.map((sec) =>
                              [sec.heading, ...sec.paragraphs.map((p) => p.text)]
                                .filter(Boolean)
                                .join('\n'),
                            )
                            .join('\n\n'),
                          t.result!.article.title || t.query,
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
          revising
            ? '不满意就直说怎么改，例如：标题再短一点、把第二部分展开'
            : '今天想写点什么？一句话就行，Enter 成稿'
        }
        ariaLabel="文章选题输入框"
        hint={
          revising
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
