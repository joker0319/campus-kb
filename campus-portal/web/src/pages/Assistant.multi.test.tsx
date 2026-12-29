import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import App from '../App';
import type { MultiAgentResult } from '../lib/api';

const frame = (event: unknown) => `data: ${JSON.stringify(event)}\n\n`;

const RESULT: MultiAgentResult = {
  answer: '按规则库检索到 1 条相关规范（关键词：标点）：\n- [PUNCT-001] 中文语境须使用全角标点',
  accepted: true,
  acceptance: {
    accepted: true,
    checks: [
      { name: '安全审查', ok: true, detail: '通过' },
      { name: '必要产物', ok: true, detail: 'evidence 已产出' },
      { name: '回复已生成', ok: true, detail: '42 字' },
      { name: '预算未耗尽', ok: true, detail: '已用 0/4' },
    ],
    reasons: [],
  },
  intent: {
    kind: 'rules',
    label: '规范查询',
    reason: '命中规范类问法',
    params: { keyword: '标点' },
  },
  runtime: 'event_driven_multi_agent',
  model: 'multi-agent',
  runId: 'ma-test-1',
  rounds: 5,
  budget: { used: 0, limit: 4 },
  agents: [],
  steps: [],
  board: {
    runId: 'ma-test-1',
    question: '标点规范？',
    rounds: 5,
    vetoed: false,
    budget: { used: 0, limit: 4 },
    counts: { total: 5, done: 5 },
    tasks: [
      {
        id: 't1',
        kind: 'understand',
        title: '理解用户请求',
        capability: 'understand',
        status: 'done',
        agent: 'interpreter',
        role: '理解',
        round: 1,
        cost: 0,
        summary: '意图：规范查询（命中规范类问法）',
      },
      {
        id: 't2',
        kind: 'safety.input',
        title: '输入安全审查',
        capability: 'safety',
        status: 'done',
        agent: 'guardian',
        role: '风险',
        round: 2,
        cost: 0,
        summary: '安全审查通过',
      },
      {
        id: 't3',
        kind: 'context.rules',
        title: '检索写作规范',
        capability: 'context',
        status: 'done',
        agent: 'researcher',
        role: '上下文',
        round: 3,
        cost: 0,
        summary: '规则库命中 1 条，列出前 1 条：',
      },
      {
        id: 't4',
        kind: 'respond',
        title: '组织回复',
        capability: 'respond',
        status: 'done',
        agent: 'responder',
        role: '回复',
        round: 4,
        cost: 0,
        summary: '已组织回复（42 字）',
      },
      {
        id: 't5',
        kind: 'safety.output',
        title: '输出安全审查',
        capability: 'safety',
        status: 'done',
        agent: 'guardian',
        role: '风险',
        round: 5,
        cost: 0,
        summary: '安全审查通过',
      },
    ],
    events: [],
    artifacts: ['evidence', 'intent', 'reply', 'safety.input', 'safety.output'],
  },
};

const framesFor = (result: MultiAgentResult = RESULT): string =>
  frame({ type: 'meta', runtime: 'event_driven_multi_agent', model: 'mock', agents: [] }) +
  frame({ type: 'run.started', message: '协调器启动：7 个 Agent 待命' }) +
  frame({ type: 'task.published', taskId: 't1', message: '理解用户请求', kind: 'understand' }) +
  frame({
    type: 'task.claimed',
    taskId: 't1',
    message: '理解｜interpreter 接手「理解用户请求」',
    role: '理解',
  }) +
  frame({
    type: 'task.completed',
    taskId: 't1',
    message: '意图：规范查询（命中规范类问法）',
    role: '理解',
  }) +
  frame({ type: 'acceptance', message: '最终采纳：通过' }) +
  frame({ type: 'done', result });

function authAndFetch(frames: string | (() => Response)) {
  localStorage.setItem(
    'campus.auth.v1',
    JSON.stringify({ email: 'test@campus.local', token: 'test-token' }),
  );
  vi.stubGlobal(
    'fetch',
    vi.fn((input: RequestInfo | URL) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url.includes('/api/agent/multi/stream')) {
        if (typeof frames === 'function') return Promise.resolve(frames());
        return Promise.resolve(
          new Response(frames, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }),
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
      if (url.includes('/api/agent/memory/')) {
        return Promise.resolve(new Response('{"ok":true}', { status: 200 }));
      }
      throw new Error(`unexpected url ${url}`);
    }),
  );
}

describe('助手页多 Agent 协作模式', () => {
  beforeEach(() => {
    window.location.hash = '#/assistant';
    localStorage.clear();
    authAndFetch(framesFor());
  });

  afterEach(() => {
    window.location.hash = '';
    vi.unstubAllGlobals();
  });

  it('默认仍是单 Agent；切到多 Agent 后走 /api/agent/multi/stream 并展示任务板与验收', async () => {
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );

    const single = screen.getByRole('button', { name: '单 Agent' });
    const multi = screen.getByRole('button', { name: '多 Agent 协作' });
    expect(single.getAttribute('aria-pressed')).toBe('true');
    expect(multi.getAttribute('aria-pressed')).toBe('false');

    await user.click(multi);
    expect(multi.getAttribute('aria-pressed')).toBe('true');

    await user.type(screen.getByLabelText('助手输入框'), '标点规范？');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => expect(screen.getByText('多 Agent 协作任务板')).toBeTruthy());
    expect(screen.getByText(/最终采纳：通过/)).toBeTruthy();
    expect(screen.getByText('意图：规范查询（命中规范类问法）')).toBeTruthy();
    expect(screen.getByText('检索写作规范')).toBeTruthy();
    expect(screen.getByText(/中文语境须使用全角标点/)).toBeTruthy();
    expect(screen.getByText(/多 Agent 协作由协调器调度/)).toBeTruthy();

    const fetchMock = vi.mocked(fetch);
    const multiCall = fetchMock.mock.calls.find(([input]) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      return url.includes('/api/agent/multi/stream');
    });
    expect(multiCall).toBeTruthy();
    const body = JSON.parse((multiCall![1] as RequestInit).body as string) as {
      message: string;
      sessionId: string;
    };
    expect(body.message).toBe('标点规范？');
    expect(body.sessionId).toMatch(/^s-/);
    const singleCall = fetchMock.mock.calls.find(([input]) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      return url.includes('/api/agent/stream');
    });
    expect(singleCall).toBeUndefined();
  });

  it('运行中实时展示共享任务板事件', async () => {
    const encoder = new TextEncoder();
    let push: (f: string) => void = () => {};
    let close: () => void = () => {};
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        push = (f) => controller.enqueue(encoder.encode(f));
        close = () => controller.close();
      },
    });
    authAndFetch(() => new Response(body, { status: 200 }));

    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );
    await user.click(screen.getByRole('button', { name: '多 Agent 协作' }));
    await user.type(screen.getByLabelText('助手输入框'), '标点规范？');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => expect(screen.getByText('共享任务板')).toBeTruthy());
    expect(screen.getByText('协调器正在发布任务…')).toBeTruthy();

    await act(async () => {
      push(frame({ type: 'meta', model: 'mock', agents: [] }));
      push(frame({ type: 'run.started', message: '协调器启动：7 个 Agent 待命' }));
      push(
        frame({
          type: 'task.claimed',
          taskId: 't1',
          message: '理解｜interpreter 接手「理解用户请求」',
          role: '理解',
        }),
      );
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await waitFor(() =>
      expect(screen.getByText('理解｜interpreter 接手「理解用户请求」')).toBeTruthy(),
    );

    await act(async () => {
      push(frame({ type: 'done', result: RESULT }));
      close();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await waitFor(() => expect(screen.getByText('多 Agent 协作任务板')).toBeTruthy());
    expect(screen.getByText(/最终采纳：通过/)).toBeTruthy();
  });

  it('未通过验收时展示未通过原因', async () => {
    const rejected: MultiAgentResult = {
      ...RESULT,
      accepted: false,
      acceptance: {
        accepted: false,
        checks: [
          { name: '安全审查', ok: true, detail: '通过' },
          { name: '发前检查零错误', ok: false, detail: '仍有 1 项 error，需人工复核' },
        ],
        reasons: ['发前检查零错误：仍有 1 项 error，需人工复核'],
      },
      board: { ...RESULT.board, vetoed: false },
    };
    authAndFetch(framesFor(rejected));
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );
    await user.click(screen.getByRole('button', { name: '多 Agent 协作' }));
    await user.type(screen.getByLabelText('助手输入框'), '写一篇推文');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => expect(screen.getByText(/最终采纳：未通过/)).toBeTruthy());
    expect(screen.getByText(/仍有 1 项 error，需人工复核/)).toBeTruthy();
  });

  it('多 Agent 返回草稿时渲染成稿卡片', async () => {
    const withDraft: MultiAgentResult = {
      ...RESULT,
      answer: '已生成草稿《测试稿》。',
      intent: { kind: 'write', label: '文章成稿' },
      draft: {
        topic: '测试选题',
        article: {
          title: '测试稿',
          lead: '',
          sections: [{ heading: '活动亮点', paragraphs: [{ text: '正文内容。', cites: [] }] }],
          imageSuggestions: [],
        },
        markdown: '# 测试稿\n\n## 活动亮点\n\n正文内容。',
        platform: { id: 'wechat', name: '微信公众号' },
        style: { id: 'news', label: '新闻动态' },
        sources: [{ ref: 'A1' }],
        citations: { paragraphCount: 1, mode: 'grounded' },
      },
    };
    authAndFetch(framesFor(withDraft));
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );
    await user.click(screen.getByRole('button', { name: '多 Agent 协作' }));
    await user.type(screen.getByLabelText('助手输入框'), '写一篇推文');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => expect(screen.getAllByText(/测试稿/).length).toBeGreaterThan(0));
    expect(screen.getByText(/已生成草稿《测试稿》/)).toBeTruthy();
    expect(screen.getByRole('button', { name: /展开全文/ })).toBeTruthy();
  });

  it('流式 error 事件展示失败信息', async () => {
    authAndFetch(
      frame({ type: 'meta', model: 'mock', agents: [] }) +
        frame({ type: 'error', message: '多 Agent 调用失败，请重试' }),
    );
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );
    await user.click(screen.getByRole('button', { name: '多 Agent 协作' }));
    await user.type(screen.getByLabelText('助手输入框'), '标点规范？');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => expect(screen.getByText(/多 Agent 调用失败，请重试/)).toBeTruthy());
  });

  it('闲聊回复逐 token 推送时实时展示，done 后由完整结果接管', async () => {
    const encoder = new TextEncoder();
    let push: (f: string) => void = () => {};
    let close: () => void = () => {};
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        push = (f) => controller.enqueue(encoder.encode(f));
        close = () => controller.close();
      },
    });
    authAndFetch(() => new Response(body, { status: 200 }));
    const chatResult: MultiAgentResult = {
      ...RESULT,
      answer: '校训是博学笃行。',
      intent: { kind: 'chat', label: '自由问答' },
    };

    const user = userEvent.setup();
    render(<App />);
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: /今天想查点什么/ })).toBeTruthy(),
    );
    await user.click(screen.getByRole('button', { name: '多 Agent 协作' }));
    await user.type(screen.getByLabelText('助手输入框'), '学校的校训是什么');
    await user.click(screen.getByRole('button', { name: '发送' }));

    await waitFor(() => expect(screen.getByText('共享任务板')).toBeTruthy());
    await act(async () => {
      push(frame({ type: 'meta', model: 'mock', agents: [] }));
      push(frame({ type: 'token', text: '校训是' }));
      push(frame({ type: 'token', text: '博学笃行。' }));
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await waitFor(() => expect(screen.getByText('校训是博学笃行。')).toBeTruthy());

    await act(async () => {
      push(frame({ type: 'done', result: chatResult }));
      close();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    await waitFor(() => expect(screen.getByText('多 Agent 协作任务板')).toBeTruthy());
    expect(screen.getAllByText(/自由问答/).length).toBeGreaterThan(0);
  });
});
