/** 助手工具结果 → 统一成稿结构（与写文章页 ComposeResult 对齐），供 ComposeReply 复用。 */

import type { ComposePlatformId, ComposeResult } from './api';

/** 把 markdown 粗体/标题标记去掉，按普通文本展示。 */
function cleanText(text: string): string {
  return text.replace(/\*\*(.+?)\*\*/g, '$1').replace(/^#{1,6}\s+/gm, '');
}

type ParsedArticle = {
  title: string;
  lead: string;
  sections: { heading: string; paragraphs: { text: string; cites: string[] }[] }[];
  tags: string[];
};

/** 从 Markdown 里还原出「标题 / 导语 / 小节段落 / 标签」，没有结构化 article 时兜底。 */
function parseMarkdown(md: string): ParsedArticle {
  const out: ParsedArticle = { title: '', lead: '', sections: [], tags: [] };
  const lines = md.split(/\r?\n/);
  let buf: string[] = [];
  let cur: ParsedArticle['sections'][number] | null = null;

  const flush = () => {
    const text = buf.join(' ').trim();
    buf = [];
    if (!text) return;
    if (!cur) {
      cur = { heading: '', paragraphs: [] };
      out.sections.push(cur);
    }
    cur.paragraphs.push({ text, cites: [] });
  };

  for (const raw of lines) {
    const line = raw.trim();
    if (!line) {
      flush();
      continue;
    }
    if (line.startsWith('# ')) {
      out.title = line.slice(2).trim();
      continue;
    }
    if (line.startsWith('## ')) {
      flush();
      cur = { heading: line.slice(3).trim(), paragraphs: [] };
      out.sections.push(cur);
      continue;
    }
    if (line.split(/\s+/).length > 1 && line.split(/\s+/).every((x) => x.startsWith('#'))) {
      out.tags = line.split(/\s+/).filter((x) => x.startsWith('#'));
      continue;
    }
    buf.push(line);
  }
  flush();
  return out;
}

/** 成稿工具的结果（Agent step.result）→ 统一成 ComposeResult 的结构，复用写文章页的成稿渲染。 */
export function stepToComposeResult(r: Record<string, unknown>, isExport: boolean): ComposeResult {
  const raw = r as {
    kind?: string;
    title?: string;
    lead?: string;
    article?: Partial<ParsedArticle>;
    markdown?: string;
    plain?: string;
    content?: string;
    platform?: { id: string; name: string };
    style?: { id?: string; label?: string };
    tags?: string[];
    paragraphCount?: number;
    sourceCount?: number;
    mode?: string;
    markdownExport?: string;
  };
  const platformId: ComposePlatformId = raw.platform?.id === 'xhs' ? 'xhs' : 'wechat';
  const isXhs = platformId === 'xhs';
  const text = isExport
    ? (raw.content ?? raw.markdown ?? '')
    : isXhs
      ? (raw.plain ?? raw.markdown ?? '')
      : (raw.markdown ?? '');
  const parsed =
    raw.article && raw.article.title
      ? {
          title: raw.article.title,
          lead: raw.article.lead ?? '',
          sections: raw.article.sections ?? [],
          tags: raw.article.tags ?? raw.tags ?? [],
        }
      : parseMarkdown(text);
  const title = parsed.title || raw.title || '未命名草稿';
  const sections =
    parsed.sections.length > 0
      ? parsed.sections
      : [{ heading: '', paragraphs: [{ text: cleanText(text), cites: [] }] }];
  const tags = (raw.tags?.length ? raw.tags : parsed.tags).filter(Boolean);

  return {
    topic: title,
    article: { title, lead: parsed.lead, sections, imageSuggestions: [], tags },
    markdown: text,
    html: '',
    plain: isXhs ? text : '',
    platform: { id: platformId, name: raw.platform?.name ?? (isXhs ? '小红书' : '公众号') },
    sources: [],
    rules: [],
    meta: { terms: [], scanned: raw.sourceCount ?? 0 },
    citations: {
      cited: [],
      uncitedParagraphs: 0,
      invalidCites: [],
      paragraphCount: raw.paragraphCount ?? 0,
      grounded: raw.mode !== 'general',
      mode: raw.mode === 'general' ? 'general' : 'grounded',
    },
    review: { counts: { total: 0, error: 0, warn: 0, info: 0 }, findings: [] },
    style: {
      id: raw.style?.id ?? 'auto',
      name: raw.style?.label ?? '自动判断',
      auto: !raw.style?.id,
    },
    model: '',
  };
}
