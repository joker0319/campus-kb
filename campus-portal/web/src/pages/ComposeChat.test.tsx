import { render, screen, waitFor } from '@testing-library/react';
import { sendBackToCompose } from '../lib/reviewHandoff';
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
        if (url.includes('/api/drafts')) {
          return Promise.resolve(new Response('{"total":0,"items":[]}', { status: 200 }));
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

  it('校稿台回写：带着问题跳回来，自动对那篇稿生成新版本（v2）', async () => {
    // 预置一条草稿，模拟「从写文章页生成 → 导入校稿台 → 回写」的中间状态
    const draft = {
      id: 'draft-review-1',
      at: 1700000000000,
      topic: '写一篇科研进展推文',
      result: { ...RESULT, platform: { id: 'wechat', name: '公众号' } },
    };
    window.localStorage.setItem('campus.drafts.v1', JSON.stringify([draft]));
    // 后端也存着这篇（hydrate 会从后端拉回）：mock 返回同一篇
    const serverItems = [draft];
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url =
          typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
        if (url.includes('/api/drafts')) {
          return Promise.resolve(
            new Response(JSON.stringify({ total: serverItems.length, items: serverItems }), {
              status: 200,
            }),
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
        if (url.includes('/pipeline/stream')) {
          return Promise.resolve(
            new Response(frames, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }),
          );
        }
        return Promise.resolve(new Response(JSON.stringify(RESULT), { status: 200 }));
      }),
    );
    // 校稿台把选中的问题带回写文章页
    sendBackToCompose({
      text: '据档案记载，学校取得进展。',
      instruction: '- 第 2 行 [NAME-001] 首次出现未用全称（建议：补全称）',
      draftId: 'draft-review-1',
      name: '港城莞科研新进展',
    });

    render(<App />);

    // 原回合被载入；随后自动发出改稿请求并生成修改版
    await waitFor(() => expect(screen.getByText('修改版 · v2')).toBeTruthy());
    expect(screen.getByText('科研新突破')).toBeTruthy();
    // 修改要求气泡带着校稿问题
    expect(screen.getByText(/NAME-001/)).toBeTruthy();
    // 草稿被更新为最新版
    await waitFor(() => {
      const saved = JSON.parse(window.localStorage.getItem('campus.drafts.v1') ?? '[]') as {
        id: string;
        result: { article: { title: string } };
      }[];
      expect(saved[0]?.id).toBe('draft-review-1');
      expect(saved[0]?.result.article.title).toBe('科研新突破');
    });
  });

  it('校稿台回写：本地草稿被清空时，先从后端拉回草稿再改稿', async () => {
    const draft = {
      id: 'draft-review-2',
      at: 1700000000000,
      topic: '写一篇科研进展推文',
      result: { ...RESULT, platform: { id: 'wechat', name: '公众号' } },
    };
    // 本地被清空（模拟换设备/清缓存），只有后端存着这篇
    window.localStorage.removeItem('campus.drafts.v1');
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url =
          typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
        if (url.includes('/api/drafts')) {
          return Promise.resolve(
            new Response(JSON.stringify({ total: 1, items: [draft] }), { status: 200 }),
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
    sendBackToCompose({
      text: '据档案记载，学校取得进展。',
      instruction: '- 第 2 行 [NAME-001] 首次出现未用全称（建议：补全称）',
      draftId: 'draft-review-2',
      name: '港城莞科研新进展',
    });

    render(<App />);

    await waitFor(() => expect(screen.getByText('修改版 · v2')).toBeTruthy());
    expect(screen.getByText('科研新突破')).toBeTruthy();
    expect(screen.getByText(/NAME-001/)).toBeTruthy();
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


  it('勾选大纲规划：先生成大纲并停在待确认，确认后才成稿', async () => {
    const outline = {
      title: '科研新进展',
      lead: '一句话导语',
      sections: [{ heading: '科研', points: ['学校取得进展'], src: ['A1'] }],
    };
    const outlineFrames =
      `data: ${JSON.stringify({ type: 'meta', style: RESULT.style, steps: [{ id: 'retrieve', label: '检索语料' }, { id: 'plan', label: '大纲规划' }], sourceCount: 1 })}\n\n` +
      `data: ${JSON.stringify({ type: 'step', id: 'plan', label: '大纲规划', detail: '已确认大纲 1 节：科研新进展', outline })}\n\n` +
      `data: ${JSON.stringify({ type: 'done', result: RESULT })}\n\n`;
    const fetchMock = vi.fn((input: RequestInfo | URL, _init?: RequestInit) => {
      const url =
        typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url.includes('/api/pipeline/outline/revise')) {
        const body = JSON.parse((_init?.body as string) ?? '{}') as { outline: typeof outline };
        const next = {
          ...body.outline,
          sections: [{ ...body.outline.sections[0], heading: '科研进展' }],
        };
        return Promise.resolve(new Response(JSON.stringify({ outline: next }), { status: 200 }));
      }
      if (url.endsWith('/api/pipeline/outline')) {
        return Promise.resolve(new Response(JSON.stringify({ outline }), { status: 200 }));
      }
      if (url.includes('/pipeline/stream')) {
        return Promise.resolve(
          new Response(outlineFrames, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }),
        );
      }
      if (url.includes('/api/drafts')) {
        return Promise.resolve(new Response('{"total":0,"items":[]}', { status: 200 }));
      }
      return Promise.resolve(new Response(JSON.stringify(RESULT), { status: 200 }));
    });
    vi.stubGlobal('fetch', fetchMock);
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() => expect(screen.getByLabelText('文章选题输入框')).toBeTruthy());
    await user.click(screen.getByRole('checkbox', { name: /先列大纲再成稿/ }));
    await user.type(screen.getByLabelText('文章选题输入框'), '写一篇科研进展推文');
    await user.keyboard('{Enter}');

    // 先看到大纲、停在待确认：此时还没有调用成稿流水线
    await waitFor(() => expect(screen.getByLabelText('文章大纲')).toBeTruthy());
    expect(screen.getByText('确认成稿')).toBeTruthy();
    // 卡片只显示骨架：不显示每节要点小字
    expect(screen.queryByText(/学校取得进展/)).toBeNull();

    // 改标题：确认时带的是改后的标题
    const titleInput = screen.getByLabelText<HTMLInputElement>('大纲标题');
    await user.clear(titleInput);
    await user.type(titleInput, '学生生源新突破');
    const streamBefore = fetchMock.mock.calls.filter(([i]) =>
      typeof i === 'string' && i.includes('/pipeline/stream'),
    );
    expect(streamBefore.length).toBe(0);

    // 底部输入框改大纲：重生成后仍停在待确认，标题改为新小节名
    await user.type(screen.getByLabelText('文章选题输入框'), '第一节改成科研进展');
    await user.keyboard('{Enter}');
    await waitFor(() => expect(screen.getByLabelText('第 1 节小标题')).toBeTruthy());
    const headingInput = screen.getByLabelText<HTMLInputElement>('第 1 节小标题');
    expect(headingInput.value).toBe('科研进展');

    // 确认后才成稿，并把（改过的）大纲带给流水线
    await user.click(screen.getByRole('button', { name: '确认成稿' }));
    await waitFor(() => expect(screen.getByText('港城莞科研新进展')).toBeTruthy());
    const streamCall = fetchMock.mock.calls.find(([i]) => {
      const u = typeof i === 'string' ? i : i instanceof URL ? i.href : i.url;
      return u.includes('/pipeline/stream');
    });
    const body = String(streamCall?.[1]?.body as string);
    expect(body).toContain('"confirmedOutline"');
    expect(body).toContain('科研进展');
    expect(body).toContain('学生生源新突破');
  });

  it('卡片里只改某一节小标题，确认后原样带上大纲（不整份重写）', async () => {
    const outline = {
      title: '科研新进展',
      lead: '',
      sections: [
        { heading: '战略领航', points: [], src: [] },
        { heading: '科研平台', points: [], src: [] },
        { heading: '平台与资源', points: [], src: [] },
        { heading: '育人成效', points: [], src: [] },
        { heading: '未来展望', points: [], src: [] },
      ],
    };
    const outlineFrames =
      `data: ${JSON.stringify({ type: 'meta', style: RESULT.style, steps: [{ id: 'retrieve', label: '检索语料' }, { id: 'plan', label: '大纲规划' }], sourceCount: 1 })}\n\n` +
      `data: ${JSON.stringify({ type: 'step', id: 'plan', label: '大纲规划', detail: '已确认大纲 5 节：科研新进展', outline })}\n\n` +
      `data: ${JSON.stringify({ type: 'done', result: RESULT })}\n\n`;
    let reviseCalls = 0;
    let streamBody = '';
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url =
        typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url.includes('/api/pipeline/outline/revise')) {
        reviseCalls += 1;
        return Promise.resolve(new Response(JSON.stringify({ outline }), { status: 200 }));
      }
      if (url.endsWith('/api/pipeline/outline')) {
        return Promise.resolve(new Response(JSON.stringify({ outline }), { status: 200 }));
      }
      if (url.includes('/pipeline/stream')) {
        streamBody = typeof init?.body === 'string' ? init.body : '';
        return Promise.resolve(
          new Response(outlineFrames, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }),
        );
      }
      if (url.includes('/api/drafts')) {
        return Promise.resolve(new Response('{"total":0,"items":[]}', { status: 200 }));
      }
      return Promise.resolve(new Response(JSON.stringify(RESULT), { status: 200 }));
    });
    vi.stubGlobal('fetch', fetchMock);
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() => expect(screen.getByLabelText('文章选题输入框')).toBeTruthy());
    await user.click(screen.getByRole('checkbox', { name: /先列大纲再成稿/ }));
    await user.type(screen.getByLabelText('文章选题输入框'), '写一篇科研进展推文');
    await user.keyboard('{Enter}');

    await waitFor(() => expect(screen.getByLabelText('第 3 节小标题')).toBeTruthy());
    const third = screen.getByLabelText<HTMLInputElement>('第 3 节小标题');
    await user.clear(third);
    await user.type(third, '学生生源');
    // 只改这一节的小标题：不触发整份重写大纲
    expect(reviseCalls).toBe(0);

    await user.click(screen.getByRole('button', { name: '确认成稿' }));
    await waitFor(() => expect(streamBody).toContain('"confirmedOutline"'));
    expect(streamBody).toContain('学生生源');
    // 其余小节保持原样
    expect(streamBody).toContain('战略领航');
    expect(streamBody).toContain('育人成效');
    expect(streamBody).toContain('未来展望');
    expect(reviseCalls).toBe(0);
  });

  it('成稿后只重写某一节：请求带 sectionIndex，仅替换该节、其他节不变', async () => {
    const base = {
      ...RESULT,
      article: {
        ...RESULT.article,
        sections: [
          { heading: '战略领航', paragraphs: [{ text: '原来的战略内容。', cites: ['A1'] }] },
          { heading: '科研平台', paragraphs: [{ text: '原来的平台内容。', cites: ['A1'] }] },
          { heading: '未来展望', paragraphs: [{ text: '原来的展望内容。', cites: ['A1'] }] },
        ],
      },
    };
    const after = {
      ...base,
      article: {
        ...base.article,
        sections: [
          base.article.sections[0],
          { heading: '科研平台', paragraphs: [{ text: '重写后的平台内容，补充了平台数据。', cites: ['A2'] }] },
          base.article.sections[2],
        ],
      },
    };
    const streamFrames =
      `data: ${JSON.stringify({ type: 'meta', style: base.style, steps: [{ id: 'retrieve', label: '检索语料' }], sourceCount: 1 })}\n\n` +
      `data: ${JSON.stringify({ type: 'done', result: base })}\n\n`;
    let reviseBody = '';
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url.includes('/api/compose/revise')) {
        reviseBody = typeof init?.body === 'string' ? init.body : '';
        return Promise.resolve(new Response(JSON.stringify(after), { status: 200 }));
      }
      if (url.includes('/pipeline/stream')) {
        return Promise.resolve(
          new Response(streamFrames, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }),
        );
      }
      if (url.includes('/api/drafts')) {
        return Promise.resolve(new Response('{"total":0,"items":[]}', { status: 200 }));
      }
      return Promise.resolve(new Response(JSON.stringify(base), { status: 200 }));
    });
    vi.stubGlobal('fetch', fetchMock);
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() => expect(screen.getByLabelText('文章选题输入框')).toBeTruthy());
    await user.type(screen.getByLabelText('文章选题输入框'), '写一篇科研进展推文');
    await user.keyboard('{Enter}');
    await waitFor(() => expect(screen.getByText('港城莞科研新进展')).toBeTruthy());
    await user.click(screen.getByRole('button', { name: /展开全文/ }));
    expect(screen.getByText('原来的平台内容。')).toBeTruthy();

    await user.click(screen.getByRole('button', { name: '重写第 2 节' }));
    await user.type(screen.getByLabelText('第 2 节重写要求'), '多写平台数据');
    await user.click(screen.getByRole('button', { name: '开始重写第 2 节' }));

    await waitFor(() => expect(reviseBody).toContain('"sectionIndex":1'));
    expect(reviseBody).toContain('"instruction":"多写平台数据"');
    // 只替换了第 2 节：其他小节原样保留
    await waitFor(() => expect(screen.getByText('重写后的平台内容，补充了平台数据。')).toBeTruthy());
    expect(screen.getByText('原来的战略内容。')).toBeTruthy();
    expect(screen.getByText('原来的展望内容。')).toBeTruthy();
    expect(screen.queryByText('原来的平台内容。')).toBeNull();
    // 原地更新当前版本，不新增改稿回合
    expect(screen.getAllByText('港城莞科研新进展').length).toBeGreaterThanOrEqual(1);
  });
});
