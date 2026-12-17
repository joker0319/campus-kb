import { useState } from 'react';
import type { ComposeResult } from '../lib/api';
import { handoffToDesk } from '../lib/reviewHandoff';
import { loadDrafts } from '../lib/drafts';
import s from '../styles/composeChat.module.css';

/**
 * 统一的成稿渲染：与写文章页（ComposeChat）同一套版式——
 * 回复头（成稿/修改版徽标 + 文体）→ 标题 → 导语 → 小节段落（[A1] 引用）→ 标签 →
 * 「展开全文 / 收起正文」折叠条 → 底部操作条（导入校稿台）。
 */
export function ComposeReply({
  result,
  instruction,
  versionNo,
  platformId,
  collapsible = true,
}: {
  result: ComposeResult;
  /** 改稿回合：显示「修改版 · vN」徽标 */
  instruction?: string;
  versionNo?: number;
  platformId?: string;
  /** Agent 里默认折叠正文，点开看全文 */
  collapsible?: boolean;
}) {
  const [collapsed, setCollapsed] = useState(collapsible);
  const isXhs = (platformId ?? result.platform?.id) === 'xhs';
  const articleText = result.article.sections
    .map((sec) => [sec.heading, ...sec.paragraphs.map((p) => p.text)].filter(Boolean).join('\n'))
    .join('\n\n');

  /** 把这一版成稿作为纯文本交给校稿台；校稿台挂载后自动送审。
   * 能匹配到草稿箱里的同一篇就带上 draftId，审完的问题可回写改稿。 */
  const importToDesk = () => {
    const title = result.article.title || result.topic || '成稿';
    const match = loadDrafts().find(
      (d) => d.result.article.title === result.article.title || d.topic === result.topic,
    );
    handoffToDesk(articleText, title, match?.id);
  };

  const paraCount = result.article.sections.reduce((n, sec) => n + sec.paragraphs.length, 0);

  return (
    <div className={s.replyCard}>
      <div className={s.replyHead}>
        <span className={s.replyBadge}>
          {instruction ? `修改版 · v${versionNo ?? 2}` : isXhs ? '小红书笔记' : '成稿'}
        </span>
        <span className={s.replyMeta}>
          {result.style.auto ? `自动 · ${result.style.name}` : result.style.name}
        </span>
        {result.citations.mode === 'general' && (
          <span className={s.warnMeta}>含通识段落 · 需核实</span>
        )}
      </div>
      <h2 className={s.articleTitle}>{result.article.title}</h2>
      {result.article.lead && <p className={s.lead}>{result.article.lead}</p>}
      {!collapsed && (
        <>
          {result.article.sections.map((sec, si) => (
            <section className={s.sec} key={si}>
              {sec.heading && <h3 className={s.secHeading}>{sec.heading}</h3>}
              {sec.paragraphs.map((p, pi) => (
                <p className={s.para} key={pi}>
                  {p.text}
                  {!isXhs &&
                    p.cites.map((c) => (
                      <span className={s.cite} key={c}>
                        [{c}]
                      </span>
                    ))}
                </p>
              ))}
            </section>
          ))}
          {result.article.tags && result.article.tags.length > 0 && (
            <div className={s.tags}>
              {result.article.tags.map((tag) => (
                <span className={s.tag} key={tag}>
                  {tag}
                </span>
              ))}
            </div>
          )}
        </>
      )}
      {collapsed ? (
        <button
          type="button"
          className={s.expandBar}
          onClick={() => setCollapsed(false)}
          aria-expanded={false}
        >
          展开全文
          <span className={s.expandMeta}>{paraCount} 段</span>
          <span className={s.expandArrow} aria-hidden="true">
            ↓
          </span>
        </button>
      ) : (
        <button
          type="button"
          className={s.collapseBar}
          onClick={() => setCollapsed(true)}
          aria-expanded
        >
          收起正文 ↑
        </button>
      )}
      <div className={s.actions} role="toolbar" aria-label="文章操作">
        <button type="button" className={s.actPrimary} onClick={importToDesk}>
          导入校稿台 →
        </button>
      </div>
    </div>
  );
}
