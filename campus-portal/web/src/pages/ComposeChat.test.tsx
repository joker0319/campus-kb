import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import App from '../App';

const RESULT = {
  topic: '写一篇科研进展推文',
  article: {
    title: '港城莞科研新进展',
    lead: '一句话导语',
    sections: [
      { heading: '科研', paragraphs: [{ text: '据档案记载，学校取得进展。', cites: ['A1'] }] },
    ],
    imageSuggestions: [],
  },
  markdown: '# 港城莞科研新进展\n\n一句话导语',
  html: '<h1>港城莞科研新进展</h1>',
  sources: [],
  rules: [],
  meta: { terms: [], scanned: 1 },
  citations: {
    cited: [],
    uncitedParagraphs: 0,
    invalidCites: [],
    paragraphCount: 1,
    grounded: true,
    mode: 'grounded' as const,
  },
  review: { counts: { total: 0, error: 0, warn: 0, info: 0 }, findings: [] },
  style: { id: 'news', name: '新闻动态', auto: true },
  model: 'deepseek-chat',
  pipeline: {
    autoRevise: true,
    revisions: [],
    finalCounts: { total: 0, error: 0, warn: 0, info: 0 },
  },
};

const frames =
  `data: ${JSON.stringify({ type: 'meta', style: RESULT.style, steps: [{ id: 'retrieve', label: '检索语料' }], sourceCount: 1 })}\n\n` +
  `data: ${JSON.stringify({ type: 'step', step: { id: 'retrieve', label: '检索语料', detail: '查' } })}\n\n` +
  `data: ${JSON.stringify({ type: 'done', result: RESULT })}\n\n`;

const REVISED = {
  ...RESULT,
  article: { ...RESULT.article, title: '科研新突破' },
};

describe('写文章页（对话版）', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.location.hash = '#/compose';
    // 只拦写文章/助手，需要登录：预置登录态
    localStorage.setItem(
      'campus.auth.v1',
      JSON.stringify({ email: 'test@campus.local', token: 'test-token' }),
    );
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url =
          typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
        if (url.includes('/pipeline/stream')) {
          return Promise.resolve(
            new Response(frames, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }),
          );
        }
        if (url.includes('/api/compose/revise')) {
          const revised = {
            ...REVISED,
            topic: '写一篇科研进展推文',
            platform: { id: 'wechat', name: '公众号' },
          };
          return Promise.resolve(new Response(JSON.stringify(revised), { status: 200 }));
        }
        return Promise.resolve(new Response(JSON.stringify(RESULT), { status: 200 }));
      }),
    );
  });

  afterEach(() => {
    window.location.hash = '';
    window.localStorage.clear();
    vi.unstubAllGlobals();
  });

  it('首屏是消息流入口：大字 + 平台 + 示例', async () => {
    render(<App />);
    await waitFor(() => {
      expect(screen.getByRole('heading', { name: '今天想写点什么？' })).toBeTruthy();
    });
    expect(screen.getByRole('button', { name: '公众号' })).toBeTruthy();
    expect(screen.getByRole('button', { name: /写一篇介绍学校最新科研进展的推文/ })).toBeTruthy();
    // 左侧草稿栏常驻
    expect(screen.getByRole('complementary', { name: '功能导航' })).toBeTruthy();
  });

  it('输入一句话后出现提问气泡与成稿回复', async () => {
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() => {
      expect(screen.getByLabelText('文章选题输入框')).toBeTruthy();
    });
    await user.type(screen.getByLabelText('文章选题输入框'), '写一篇科研进展推文');
    await user.keyboard('{Enter}');

    await waitFor(() => {
      expect(screen.getByText('港城莞科研新进展')).toBeTruthy();
    });
    // 提问同时出现在气泡与左侧草稿栏，用 getAllByText
    expect(screen.getAllByText('写一篇科研进展推文').length).toBeGreaterThanOrEqual(1);
    // 成稿后出现操作条；气泡内不再有单独的改稿输入框
    expect(screen.getByRole('button', { name: /导入校稿台/ })).toBeTruthy();
    expect(screen.queryByLabelText('修改要求输入框')).toBeNull();
    // 底部输入框切换为改稿态：直接说要求即可在原稿上改
    const box = screen.getByLabelText<HTMLTextAreaElement>('文章选题输入框');
    expect(box.placeholder).toContain('不满意就直说怎么改');

    // 正文默认折叠：只留标题与导语，正文段落不可见
    expect(screen.getByText('港城莞科研新进展')).toBeTruthy();
    expect(screen.getByText('一句话导语')).toBeTruthy();
    expect(screen.queryByText('据档案记载，学校取得进展。')).toBeNull();
    expect(screen.getByRole('button', { name: /展开全文/ })).toBeTruthy();

    // 展开后出现正文与收起条
    await user.click(screen.getByRole('button', { name: /展开全文/ }));
    expect(screen.getByText('据档案记载，学校取得进展。')).toBeTruthy();
    expect(screen.getByRole('button', { name: /收起正文/ })).toBeTruthy();

    await user.click(screen.getByRole('button', { name: /收起正文/ }));
    expect(screen.queryByText('据档案记载，学校取得进展。')).toBeNull();
  });

  it('改稿要求保留在下方成为新气泡，并在其下生成新版本', async () => {
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() => expect(screen.getByLabelText('文章选题输入框')).toBeTruthy());
    await user.type(screen.getByLabelText('文章选题输入框'), '写一篇科研进展推文');
    await user.keyboard('{Enter}');
    await waitFor(() => expect(screen.getByText('港城莞科研新进展')).toBeTruthy());

    // 底部输入框此刻是改稿态
    const box = screen.getByLabelText<HTMLTextAreaElement>('文章选题输入框');
    expect(box.placeholder).toContain('不满意就直说怎么改');
    await user.type(box, '标题再短一点');
    await user.keyboard('{Enter}');

    await waitFor(() => expect(screen.getByText('科研新突破')).toBeTruthy());
    // 原回合保留；改稿要求作为新气泡出现，带「修改」标签；回复标修改版 v2
    expect(screen.getByText('港城莞科研新进展')).toBeTruthy();
    const reviseTag = screen.getByText('修改');
    expect(reviseTag.parentElement?.textContent).toContain('标题再短一点');
    expect(screen.getByText('修改版 · v2')).toBeTruthy();
  });
});
