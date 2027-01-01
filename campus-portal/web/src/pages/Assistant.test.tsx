import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import App from '../App';
import type { AgentResult } from '../lib/api';
function urlOf(input: RequestInfo | URL): string {
  if (typeof input === 'string') return input;
  return input instanceof URL ? input.href : input.url;
}

const AGENT_ANSWER: AgentResult = {
  answer: '根据档案，奠基仪式于 2021 年 4 月 22 日举行。',
  steps: [
    {
      tool: 'search_archive',
      args: { query: '奠基' },
      result: {
        kind: 'archive',
        items: [{ file: '奠基通稿', line: 3, excerpt: '4月22日举行奠基仪式', hits: 1 }],
        total: 1,
        scanned: 26,
      },
      callId: 'call_1',
    },
    {
      tool: 'search_rules',
      args: { keyword: '校名' },
      result: {
        kind: 'rules',
        items: [{ id: 'NAME-001', desc: '首次出现用全称' }],
        total: 1,
      },
      callId: 'call_2',
    },
  ],
  model: 'deepseek-chat',
  usedTools: ['search_archive', 'search_rules'],
  truncated: false,
};

const frame = (event: unknown) => `data: ${JSON.stringify(event)}\n\n`;

/** 一次给齐所有帧的假后端，用于非流式的常规断言。 */
const agentFrames = (payload: AgentResult = AGENT_ANSWER): string => {
  const cut = Math.floor(payload.answer.length / 2);
  return (
    frame({ type: 'meta', model: payload.model }) +
    payload.steps.map((s) => frame({ type: 'step', step: s })).join('') +
    frame({ type: 'delta', text: payload.answer.slice(0, cut) }) +
    frame({ type: 'delta', text: payload.answer.slice(cut) }) +
    frame({ type: 'done', result: payload })
  );
};

/** 手动推帧的假后端，用来卡在"只写了半句"检查中间态。 */
function controlledStream() {
  const encoder = new TextEncoder();
  let push: (f: string) => void = () => {};
  let close: () => void = () => {};
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      push = (f) => controller.enqueue(encoder.encode(f));
      close = () => controller.close();
    },
  });
  vi.stubGlobal(
    'fetch',
    vi.fn((input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url.includes('/api/drafts')) {
        return Promise.resolve(new Response('{"total":0,"items":[]}', { status: 200 }));
      }
      if (url.includes('/api/style-profile')) {
        return Promise.resolve(new Response('{"platforms":{}}', { status: 200 }));
      }
      if (url.includes('/api/auth/me')) {
        return Promise.resolve(
          new Response('{"email":"test@campus.local","role":"editor"}', { status: 200 }),
        );
      }
      return Promise.resolve(new Response(body, { status: 200 }));
    }),
  );
  return { push, close };
}

describe('助手页 Agent 模式', () => {
  beforeEach(() => {
    window.location.hash = '#/assistant';
    // 会话与回合会落 localStorage，每个用例必须从空对话开始
    localStorage.clear();
    // 助手页需要登录：预置一个本地登录态
    localStorage.setItem(
      'campus.auth.v1',
      JSON.stringify({ email: 'test@campus.local', token: 'test-token' }),
    );
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url =
          typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
        if (url.includes('/api/agent/stream')) {
          return Promise.resolve(
            new Response(agentFrames(), {
              status: 200,
              headers: { 'Content-Type': 'text/event-stream' },
            }),
          );
        }
        if (url.includes('/api/agent/memory/')) {
          return Promise.resolve(new Response('{"ok":true}', { status: 200 }));
        }
        // 挂载时的草稿 hydrate：空列表
        if (url.includes('/api/drafts')) {
          return Promise.resolve(new Response('{"total":0,"items":[]}', { status: 200 }));
        }
        // 侧栏挂载时拉账号画像（判断是否有待确认文风）
        if (url.includes('/api/style-profile')) {
          return Promise.resolve(new Response('{"platforms":{}}', { status: 200 }));
        }
        if (url.includes('/api/auth/me')) {
          return Promise.resolve(
            new Response('{"email":"test@campus.local","role":"editor"}', { status: 200 }),
          );
        }
        throw new Error(`unexpected url ${url}`);
      }),
    );
  });

  afterEach(() => {
    window.location.hash = '';
    vi.unstubAllGlobals();
  });

  it('渲染单输入框，不再有手动工具切换', async () => {
    render(<App />);
    await waitFor(() => {
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy();
    });
    expect(screen.getByRole('link', { name: '← 返回首页' })).toBeTruthy();
    const input = screen.getByLabelText<HTMLInputElement>('助手输入框');
    expect(input.disabled).toBe(false);
    expect(screen.queryByRole('button', { name: '问规范' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'AI 问答' })).toBeNull();
  });

  it('提问后展示 Agent 回答、工具轨迹与依据', async () => {
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );

    await user.type(screen.getByLabelText('助手输入框'), '奠基仪式是什么时候？');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(screen.getByText(/2021 年 4 月 22 日举行/)).toBeTruthy();
    });
    expect(screen.getByText('执行轨迹')).toBeTruthy();
    expect(screen.getByText('查档案')).toBeTruthy();
    expect(screen.getByText('查规范')).toBeTruthy();
    expect(screen.getByText(/奠基通稿 · 第 3 行/)).toBeTruthy();
    expect(screen.getByText(/\[NAME-001\]/)).toBeTruthy();

    const fetchMock = vi.mocked(fetch);
    const agentCall = fetchMock.mock.calls.find(([input]) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      return url.includes('/api/agent/stream');
    });
    expect(agentCall).toBeTruthy();
    const body = JSON.parse((agentCall![1] as RequestInit).body as string) as {
      message: string;
      history: readonly unknown[];
      sessionId: string;
    };
    expect(body.message).toBe('奠基仪式是什么时候？');
    expect(body.history).toEqual([]);
    expect(body.sessionId).toMatch(/^s-[a-z0-9]+-[a-z0-9]+$/);
  });

  it('流式作答：轨迹先到，回答按增量逐字出现', async () => {
    const { push, close } = controlledStream();
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );

    await user.type(screen.getByLabelText('助手输入框'), '奠基仪式是什么时候？');
    await user.click(screen.getByRole('button', { name: '发送' }));
    expect(screen.getByText('正在判断该用哪个工具…')).toBeTruthy();

    await act(async () => {
      push(frame({ type: 'meta', model: 'deepseek-chat' }));
      push(frame({ type: 'step', step: AGENT_ANSWER.steps[0] }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await waitFor(() => expect(screen.getByText('查档案')).toBeTruthy());
    // 回答还没开始，不该提前出现成品文本
    expect(screen.queryByText(/2021 年 4 月 22 日举行/)).toBeNull();

    await act(async () => {
      push(frame({ type: 'delta', text: '根据档案，' }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await waitFor(() => expect(screen.getByText(/根据档案，/)).toBeTruthy());
    expect(screen.queryByText(/2021 年 4 月 22 日举行/)).toBeNull();

    await act(async () => {
      push(frame({ type: 'delta', text: '奠基仪式于 2021 年 4 月 22 日举行。' }));
      push(frame({ type: 'done', result: AGENT_ANSWER }));
      close();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await waitFor(() => {
      expect(screen.getByText(/2021 年 4 月 22 日举行/)).toBeTruthy();
    });
    // done 后流式光标撤掉，轨迹按完整结果重绘
    expect(document.querySelector('[class*="streamCursor"]')).toBeNull();
    expect(screen.getByText('查规范')).toBeTruthy();
  });

  it('流里的 error 事件转成页面报错', async () => {
    const { push, close } = controlledStream();
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );

    await user.type(screen.getByLabelText('助手输入框'), '校名规范');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await act(async () => {
      push(frame({ type: 'meta', model: 'deepseek-chat' }));
      push(frame({ type: 'error', message: '上游不可用' }));
      close();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await waitFor(() => {
      expect(screen.getByText(/查询失败：上游不可用/)).toBeTruthy();
    });
  });

  it('发出后滚到新回合顶部，而不是把视口拽到底部', async () => {
    // setup.ts 用 vi.fn() 覆盖了 Element.prototype.scrollIntoView；这里换成独立 spy
    // 以便断言调用参数，结束时还原回 setup 的 mock（它不需要 unbound-method 访问）
    const scrollSpy = vi.fn();
    Element.prototype.scrollIntoView = scrollSpy;
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );

    await user.type(screen.getByLabelText('助手输入框'), '奠基仪式是什么时候？');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => expect(scrollSpy).toHaveBeenCalled());
    // 必须从「用户消息所在的新回合」顶部开始往下读，不允许 block:'end' 置底
    expect(scrollSpy).toHaveBeenCalledWith({ block: 'start' });
    expect(scrollSpy).not.toHaveBeenCalledWith({ block: 'end' });
  });

  it('示例提问点击后填入输入框', async () => {
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );

    const suggest = screen.getByRole('button', {
      name: '帮我写一段介绍学校最新科研进展的推文',
    });
    await user.click(suggest);
    expect(screen.getByLabelText<HTMLInputElement>('助手输入框').value).toBe(
      '帮我写一段介绍学校最新科研进展的推文',
    );
  });

  it('接口失败时显示错误，不伪造回答', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          Promise.resolve({
            ok: false,
            status: 503,
            json: () => Promise.resolve({ detail: '未配置 DEEPSEEK_API_KEY' }),
          }) as Promise<Response>,
      ),
    );
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );

    await user.type(screen.getByLabelText('助手输入框'), '校名规范');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => {
      expect(screen.getByText(/查询失败：未配置 DEEPSEEK_API_KEY/)).toBeTruthy();
    });
  });

  it('成稿工具给出可展开的文章卡片，并可导入校稿台', async () => {
    const user = userEvent.setup();
    const markdown = '# 科研进展新突破\n\n正文第一行。';
    const payload = {
      answer: '已写好，请看成稿卡片。',
      steps: [
        {
          tool: 'draft_article',
          args: { topic: '写推文' },
          result: {
            kind: 'draft',
            title: '科研进展新突破',
            mode: 'grounded',
            style: { label: '新闻动态' },
            paragraphCount: 1,
            sourceCount: 2,
            review: { total: 0 },
            markdown,
            article: { title: '科研进展新突破' },
          },
          callId: 'call_draft',
        },
      ],
      model: 'deepseek-chat',
      usedTools: ['draft_article'],
      truncated: false,
    };
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve(
          new Response(agentFrames(payload), {
            status: 200,
            headers: { 'Content-Type': 'text/event-stream' },
          }),
        ),
      ),
    );

    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );
    await user.type(screen.getByLabelText('助手输入框'), '写一篇科研进展推文');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => expect(screen.getByText('生成文章')).toBeTruthy());
    expect(screen.getByText('科研进展新突破')).toBeTruthy();
    expect(screen.queryByText(/正文第一行/)).toBeNull(); // 默认收起

    await user.click(screen.getByRole('button', { name: /展开全文/ }));
    expect(screen.getByText(/正文第一行/)).toBeTruthy();
    expect(screen.getByRole('button', { name: /收起正文/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /导入校稿台/ })).toBeTruthy();
  });

  it('小红书成稿卡片展示纯文本与话题标签', async () => {
    const user = userEvent.setup();
    const plain = '开放日来啦🎉\n\n今天带你看校园。\n\n#校园开放日 #港城莞';
    const payload = {
      answer: '写好了，复制即可发。',
      steps: [
        {
          tool: 'draft_article',
          args: { topic: '写一篇开放日笔记', platform: 'xhs' },
          result: {
            kind: 'draft',
            title: '开放日来啦🎉',
            mode: 'grounded',
            platform: { id: 'xhs', name: '小红书' },
            style: { id: 'note', label: '校园笔记' },
            tags: ['#校园开放日', '#港城莞'],
            paragraphCount: 1,
            sourceCount: 1,
            review: { total: 0 },
            markdown: '开放日来啦🎉\n\n正文 [A1]\n\n#校园开放日 #港城莞',
            plain,
            article: { title: '开放日来啦🎉' },
          },
          callId: 'call_xhs',
        },
      ],
      model: 'deepseek-chat',
      usedTools: ['draft_article'],
      truncated: false,
    };
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve(
          new Response(agentFrames(payload), {
            status: 200,
            headers: { 'Content-Type': 'text/event-stream' },
          }),
        ),
      ),
    );

    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );
    await user.type(screen.getByLabelText('助手输入框'), '写一篇开放日小红书笔记');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => expect(screen.getByText('开放日来啦🎉')).toBeTruthy());
    // 平台徽标 + 标签（和写文章页一致：徽标显示「小红书笔记」）
    expect(screen.getByText('小红书笔记')).toBeTruthy();
    await user.click(screen.getByRole('button', { name: /展开全文/ }));
    expect(screen.getByText('#校园开放日')).toBeTruthy();
    expect(screen.getByRole('button', { name: /导入校稿台/ })).toBeTruthy();
  });

  it('工具开始执行时先显示正在执行什么', async () => {
    const { push, close } = controlledStream();
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );

    await user.type(screen.getByLabelText('助手输入框'), '写一篇科研进展推文');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await act(async () => {
      push(frame({ type: 'toolstart', tool: 'draft_article', args: { topic: '科研进展' } }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await waitFor(() => expect(screen.getByText(/正在执行「生成文章」/)).toBeTruthy());
    close();
  });

  it('刷新后从本地记忆恢复上一轮对话', async () => {
    localStorage.setItem('campus-agent-session', 's-restored-1');
    localStorage.setItem(
      'campus-agent-turns',
      JSON.stringify([{ id: 1, query: '奠基仪式是什么时候？', result: AGENT_ANSWER }]),
    );

    render(<App />);
    await waitFor(() => expect(screen.getByText(AGENT_ANSWER.answer)).toBeTruthy());
    expect(screen.queryByRole('heading', { name: '内容助手，我帮你' })).toBeNull();
    expect(screen.getByText('奠基仪式是什么时候？')).toBeTruthy();
  });

  it('新对话清空本地回合并清理服务端会话', async () => {
    localStorage.setItem(
      'campus-agent-turns',
      JSON.stringify([{ id: 1, query: '旧问题', result: AGENT_ANSWER }]),
    );
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() => expect(screen.getByText(AGENT_ANSWER.answer)).toBeTruthy());

    const button = screen.getByRole<HTMLButtonElement>('button', { name: '新对话' });
    expect(button.disabled).toBe(false);
    await user.click(button);

    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );
    // 清空后 effect 会重写空数组，关键是本地不再残留任何回合
    expect(JSON.parse(localStorage.getItem('campus-agent-turns') ?? '[]')).toEqual([]);
    const deleted = vi
      .mocked(fetch)
      .mock.calls.some(
        ([url, init]) => urlOf(url).includes('/api/agent/memory/') && init?.method === 'DELETE',
      );
    expect(deleted).toBe(true);
  });

  it('选题参谋步骤展示往期推文清单', async () => {
    const payload: AgentResult = {
      answer: '九月有 1 篇往期推文可作参考。',
      steps: [
        {
          tool: 'topic_ideas',
          args: { month: '9月' },
          result: {
            kind: 'ideas',
            scope: '*-09',
            total: 1,
            items: [
              {
                title: '九月科研进展',
                published: '2026-09-30',
                file: '九月科研_20260930_WX.txt',
              },
            ],
          },
          callId: 'call_ideas',
        },
      ],
      model: 'deepseek-chat',
      usedTools: ['topic_ideas'],
      truncated: false,
    };
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve(
          new Response(agentFrames(payload), {
            status: 200,
            headers: { 'Content-Type': 'text/event-stream' },
          }),
        ),
      ),
    );
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );
    await user.type(screen.getByLabelText('助手输入框'), '9月往年发了什么');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => expect(screen.getByText(/九月科研进展/)).toBeTruthy());
    expect(screen.getByText(/选题参谋/)).toBeTruthy();
  });

  it('成稿卡片可以导入校稿台：带上正文跳到 #/desk', async () => {
    const user = userEvent.setup();
    const payload: AgentResult = {
      answer: '已写好。',
      steps: [
        {
          tool: 'draft_article',
          args: { topic: '写推文' },
          result: {
            kind: 'draft',
            title: '科研进展新突破',
            mode: 'grounded',
            style: { label: '新闻动态' },
            paragraphCount: 1,
            sourceCount: 2,
            review: { total: 0 },
            markdown: '# 科研进展新突破',
            article: {
              title: '科研进展新突破',
              lead: '',
              sections: [{ heading: '进展', paragraphs: [{ text: '正文一段。', cites: [] }] }],
              imageSuggestions: [],
            },
          },
          callId: 'call_draft_fb',
        },
      ],
      model: 'deepseek-chat',
      usedTools: ['draft_article'],
      truncated: false,
    };
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = urlOf(input);
        if (url.includes('/api/agent/stream')) {
          return Promise.resolve(
            new Response(agentFrames(payload), {
              status: 200,
              headers: { 'Content-Type': 'text/event-stream' },
            }),
          );
        }
        return Promise.resolve(new Response('{}', { status: 200 }));
      }),
    );

    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );
    await user.type(screen.getByLabelText('助手输入框'), '写一篇科研进展推文');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => expect(screen.getByText('科研进展新突破')).toBeTruthy());
    // Desk 挂载会立刻消费交接（takeHandoff），所以用 spy 捕获写入的内容
    const setSpy = vi.spyOn(Storage.prototype, 'setItem');
    await user.click(screen.getByRole('button', { name: /导入校稿台/ }));

    expect(window.location.hash).toBe('#/desk');
    const call = setSpy.mock.calls.find(([k]) => k === 'campus.review.handoff');
    expect(call).toBeTruthy();
    const handoff = JSON.parse(call?.[1] ?? '{}') as { text?: string; name?: string };
    expect(handoff.text).toContain('正文一段。');
    expect(handoff.name).toBe('科研进展新突破');
    setSpy.mockRestore();
  });
});

describe('助手页会话深链（#/assistant?session=）', () => {
  beforeEach(() => {
    window.location.hash = '#/assistant?session=hist-1';
    localStorage.clear();
    localStorage.setItem(
      'campus.auth.v1',
      JSON.stringify({ email: 'test@campus.local', token: 'test-token', role: 'editor' }),
    );
  });

  afterEach(() => {
    window.location.hash = '';
    vi.unstubAllGlobals();
  });

  it('从会话管理跳转后恢复服务端历史问答并可继续提问', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url =
          typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
        if (url.includes('/api/agent/sessions/hist-1')) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: 'hist-1',
                title: '历史会话',
                owner: 'test@campus.local',
                turns: [
                  { role: 'user', content: '上次问的：奠基仪式是什么时候？' },
                  { role: 'assistant', content: '上次答的：2021 年 4 月 22 日。' },
                ],
                brief: '',
                updatedAt: '2027-01-01T08:00:00Z',
              }),
              { status: 200, headers: { 'Content-Type': 'application/json' } },
            ),
          );
        }
        if (url.includes('/api/drafts')) {
          return Promise.resolve(new Response('{"total":0,"items":[]}', { status: 200 }));
        }
        if (url.includes('/api/style-profile')) {
          return Promise.resolve(new Response('{"platforms":{}}', { status: 200 }));
        }
        if (url.includes('/api/auth/me')) {
          return Promise.resolve(
            new Response('{"email":"test@campus.local","role":"editor"}', { status: 200 }),
          );
        }
        return Promise.resolve(new Response('{}', { status: 200 }));
      }),
    );

    render(<App />);
    await waitFor(() => {
      expect(screen.getByText('上次问的：奠基仪式是什么时候？')).toBeTruthy();
      expect(screen.getByText('上次答的：2021 年 4 月 22 日。')).toBeTruthy();
    });
    await waitFor(() => expect(localStorage.getItem('campus-agent-session')).toBe('hist-1'));
    // 深链加载的历史回合不展示「本轮未调用工具」这类实时轨迹文案
    expect(screen.queryByText('本轮未调用工具。')).toBeNull();
    expect(screen.queryByText('本轮未调用工具，直接作答。')).toBeNull();
    expect(screen.getByLabelText('助手输入框')).toBeTruthy();
  });

  it('深链会话不存在时给出加载失败提示', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url =
          typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
        if (url.includes('/api/agent/sessions/hist-1')) {
          return Promise.resolve(
            new Response(JSON.stringify({ detail: '会话不存在' }), {
              status: 404,
              headers: { 'Content-Type': 'application/json' },
            }),
          );
        }
        if (url.includes('/api/drafts')) {
          return Promise.resolve(new Response('{"total":0,"items":[]}', { status: 200 }));
        }
        if (url.includes('/api/style-profile')) {
          return Promise.resolve(new Response('{"platforms":{}}', { status: 200 }));
        }
        if (url.includes('/api/auth/me')) {
          return Promise.resolve(
            new Response('{"email":"test@campus.local","role":"editor"}', { status: 200 }),
          );
        }
        return Promise.resolve(new Response('{}', { status: 200 }));
      }),
    );

    render(<App />);
    await waitFor(() => expect(screen.getByText(/历史会话加载失败：会话不存在/)).toBeTruthy());
  });
});
