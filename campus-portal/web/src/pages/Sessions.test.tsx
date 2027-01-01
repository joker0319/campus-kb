import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import Sessions from './Sessions';
import type { SessionDetail, SessionSummaryItem } from '../lib/api';

function urlOf(input: RequestInfo | URL): string {
  if (typeof input === 'string') return input;
  return input instanceof URL ? input.href : input.url;
}

function bodyString(init?: RequestInit): string {
  return typeof init?.body === 'string' ? init.body : '';
}

function jsonResponse(body: unknown, status = 200) {
  return Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    json: () => Promise.resolve(body),
  });
}

const S1: SessionSummaryItem = {
  id: 'sess-alpha',
  title: '开放日安排',
  owner: 'alice@example.com',
  turns: 1,
  preview: '上午九点开始，有实验室参观。',
  updatedAt: '2027-01-01T08:00:00+08:00',
};

const S2: SessionSummaryItem = {
  id: 'sess-beta',
  title: '迎新推文思路',
  owner: 'bob@example.com',
  turns: 2,
  preview: '可以从新生报到切入。',
  updatedAt: '2027-01-01T07:00:00+08:00',
};

const D1: SessionDetail = {
  id: 'sess-alpha',
  title: '开放日安排',
  owner: 'alice@example.com',
  turns: [
    { role: 'user', content: '开放日安排是什么？' },
    { role: 'assistant', content: '上午九点开始，有实验室参观。' },
  ],
  brief: '更早的对话摘要',
  updatedAt: '2027-01-01T08:00:00+08:00',
};

const D2: SessionDetail = {
  id: 'sess-beta',
  title: '迎新推文思路',
  owner: 'bob@example.com',
  turns: [
    { role: 'user', content: '帮我写一篇迎新推文' },
    { role: 'assistant', content: '可以从新生报到切入。' },
  ],
  brief: '',
  updatedAt: '2027-01-01T07:00:00+08:00',
};

interface MockStore {
  items: SessionSummaryItem[];
  details: Record<string, SessionDetail>;
}

function mockApi(store: MockStore) {
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = urlOf(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    if (url.includes('/api/style-profile')) return jsonResponse({ platforms: {} });
    if (url.includes('/api/auth/me')) {
      return jsonResponse({ email: 'alice@example.com', role: 'editor' });
    }
    if (url.startsWith('/api/agent/sessions?')) {
      const parsed = new URL(url, 'http://localhost');
      const q = (parsed.searchParams.get('query') ?? '').trim();
      const limit = Number(parsed.searchParams.get('limit') ?? '20');
      const offset = Number(parsed.searchParams.get('offset') ?? '0');
      const filtered = q
        ? store.items.filter(
            (x) => x.title.includes(q) || x.preview.includes(q) || x.id.includes(q),
          )
        : store.items;
      return jsonResponse({
        total: filtered.length,
        items: filtered.slice(offset, offset + limit),
      });
    }
    const m = /^\/api\/agent\/sessions\/([^?]+)/.exec(url);
    if (m) {
      const id = decodeURIComponent(m[1]!);
      if (method === 'PATCH') {
        const body = JSON.parse(bodyString(init)) as { title?: string };
        const title = (body.title ?? '').trim();
        const detail = store.details[id];
        if (!detail) return jsonResponse({ detail: '会话不存在' }, 404);
        const updated: SessionDetail = { ...detail, title };
        store.details[id] = updated;
        store.items = store.items.map((x) => (x.id === id ? { ...x, title } : x));
        return jsonResponse(updated);
      }
      if (method === 'DELETE') {
        store.details = Object.fromEntries(Object.entries(store.details).filter(([k]) => k !== id));
        store.items = store.items.filter((x) => x.id !== id);
        return jsonResponse({ ok: true });
      }
      const detail = store.details[id];
      if (!detail) return jsonResponse({ detail: '会话不存在' }, 404);
      return jsonResponse(detail);
    }
    throw new Error(`unexpected url ${method} ${url}`);
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

describe('会话管理页', () => {
  beforeEach(() => {
    window.location.hash = '#/sessions';
    localStorage.clear();
    localStorage.setItem(
      'campus.auth.v1',
      JSON.stringify({ email: 'alice@example.com', token: 'test-token', role: 'editor' }),
    );
  });

  afterEach(() => {
    window.location.hash = '';
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('渲染会话列表并自动加载首条详情', async () => {
    mockApi({ items: [S1, S2], details: { [S1.id]: D1, [S2.id]: D2 } });
    render(<Sessions />);

    const list = screen.getByRole('region', { name: '会话列表' });
    await waitFor(() => expect(within(list).getByText('开放日安排')).toBeTruthy());
    expect(within(list).getByText('迎新推文思路')).toBeTruthy();
    expect(within(list).getByText(/1 轮/)).toBeTruthy();

    // 自动选中首条并展示详情（标题、轮次、摘要）
    await waitFor(() => expect(screen.getByText('开放日安排是什么？')).toBeTruthy());
    const detailPane = screen.getByRole('region', { name: '会话详情' });
    expect(within(detailPane).getByText('上午九点开始，有实验室参观。')).toBeTruthy();
    expect(screen.getByText(/更早的对话摘要/)).toBeTruthy();
    const titleInput = screen.getByLabelText<HTMLInputElement>('会话标题');
    expect(titleInput.value).toBe('开放日安排');
    expect(screen.getByText('第 1–2 条 / 共 2 条')).toBeTruthy();
    expect(screen.getByRole('link', { name: '继续对话 →' }).getAttribute('href')).toBe(
      '#/assistant?session=sess-alpha',
    );

    // 切换到第二条
    fireEvent.click(within(list).getByText('迎新推文思路'));
    await waitFor(() => expect(screen.getByText('帮我写一篇迎新推文')).toBeTruthy());
    expect(screen.getByLabelText<HTMLInputElement>('会话标题').value).toBe('迎新推文思路');
  });

  it('搜索与重置按关键字筛选', async () => {
    const fetchMock = mockApi({ items: [S1, S2], details: { [S1.id]: D1, [S2.id]: D2 } });
    render(<Sessions />);
    const list = screen.getByRole('region', { name: '会话列表' });
    await waitFor(() => expect(within(list).getByText('开放日安排')).toBeTruthy());

    fireEvent.change(screen.getByLabelText('搜索会话'), { target: { value: '迎新' } });
    fireEvent.click(screen.getByRole('button', { name: '搜索' }));

    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([input]) => {
          const url = urlOf(input);
          return url.startsWith('/api/agent/sessions?') && url.includes('query=');
        }),
      ).toBe(true),
    );
    await waitFor(() => expect(within(list).getByText('迎新推文思路')).toBeTruthy());
    expect(within(list).queryByText('开放日安排')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '重置' }));
    await waitFor(() => expect(within(list).getByText('开放日安排')).toBeTruthy());
  });

  it('翻页加载下一页与上一页', async () => {
    const many: SessionSummaryItem[] = Array.from({ length: 25 }, (_, i) => ({
      id: `sess-${i}`,
      title: `会话 ${i + 1}`,
      owner: 'alice@example.com',
      turns: 1,
      preview: '预览',
      updatedAt: '2027-01-01T08:00:00+08:00',
    }));
    mockApi({
      items: many,
      details: Object.fromEntries(
        many.map((x) => [
          x.id,
          { ...x, turns: [{ role: 'user', content: `问题 ${x.id}` }], brief: '' },
        ]),
      ),
    });
    render(<Sessions />);
    await waitFor(() => expect(screen.getByText('第 1–20 条 / 共 25 条')).toBeTruthy());
    const prev = screen.getByRole<HTMLButtonElement>('button', { name: '上一页' });
    expect(prev.disabled).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: '下一页' }));
    await waitFor(() => expect(screen.getByText('第 21–25 条 / 共 25 条')).toBeTruthy());
    expect(screen.getByRole<HTMLButtonElement>('button', { name: '下一页' }).disabled).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: '上一页' }));
    await waitFor(() => expect(screen.getByText('第 1–20 条 / 共 25 条')).toBeTruthy());
  });

  it('修改会话标题并同步列表明细', async () => {
    const fetchMock = mockApi({ items: [S1, S2], details: { [S1.id]: D1, [S2.id]: D2 } });
    render(<Sessions />);
    await waitFor(() => expect(screen.getByText('开放日安排是什么？')).toBeTruthy());

    const input = screen.getByLabelText<HTMLInputElement>('会话标题');
    const save = screen.getByRole<HTMLButtonElement>('button', { name: '保存标题' });
    expect(save.disabled).toBe(true);
    fireEvent.change(input, { target: { value: '  开放日新标题  ' } });
    expect(save.disabled).toBe(false);
    fireEvent.click(save);

    await waitFor(() => {
      const call = fetchMock.mock.calls.find(
        ([, init]) => (init?.method ?? '').toUpperCase() === 'PATCH',
      );
      expect(call).toBeTruthy();
      expect(JSON.parse(bodyString(call?.[1]))).toEqual({
        title: '开放日新标题',
      });
    });
    await waitFor(() =>
      expect(screen.getByLabelText<HTMLInputElement>('会话标题').value).toBe('开放日新标题'),
    );
    const list = screen.getByRole('region', { name: '会话列表' });
    expect(within(list).getByText('开放日新标题')).toBeTruthy();

    // 空标题不发请求并提示
    fireEvent.change(input, { target: { value: '   ' } });
    fireEvent.submit(input.closest('form')!);
    await waitFor(() => expect(screen.getByText('会话标题不能为空')).toBeTruthy());
  });

  it('删除会话需要二次确认，删除后列表刷新', async () => {
    const fetchMock = mockApi({ items: [S1, S2], details: { [S1.id]: D1, [S2.id]: D2 } });
    render(<Sessions />);
    await waitFor(() => expect(screen.getByText('开放日安排是什么？')).toBeTruthy());

    fireEvent.click(screen.getByRole('button', { name: '删除会话' }));
    expect(screen.getByText('确认删除这个会话？删除后不可恢复。')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    expect(screen.queryByText('确认删除这个会话？删除后不可恢复。')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '删除会话' }));
    fireEvent.click(screen.getByRole('button', { name: '确认删除' }));
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(
          ([input, init]) =>
            urlOf(input) === '/api/agent/sessions/sess-alpha' &&
            (init?.method ?? '').toUpperCase() === 'DELETE',
        ),
      ).toBe(true),
    );
    // 刷新后首条变成第二条
    await waitFor(() => expect(screen.getByText('帮我写一篇迎新推文')).toBeTruthy());
    const list = screen.getByRole('region', { name: '会话列表' });
    expect(within(list).queryByText('开放日安排')).toBeNull();
  });

  it('viewer 只读：隐藏保存标题与删除入口', async () => {
    localStorage.setItem(
      'campus.auth.v1',
      JSON.stringify({ email: 'viewer@example.com', token: 'test-token', role: 'viewer' }),
    );
    mockApi({ items: [S1], details: { [S1.id]: D1 } });
    render(<Sessions />);
    await waitFor(() => expect(screen.getByText('开放日安排是什么？')).toBeTruthy());

    expect(screen.queryByRole('button', { name: '保存标题' })).toBeNull();
    expect(screen.queryByRole('button', { name: '删除会话' })).toBeNull();
    expect(screen.getByText(/当前账号为只读角色/)).toBeTruthy();
    expect(screen.getByRole('link', { name: '继续对话 →' })).toBeTruthy();
  });

  it('空列表与加载失败给出明确提示', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = urlOf(input);
        if (url.includes('/api/style-profile')) return jsonResponse({ platforms: {} });
        if (url.startsWith('/api/agent/sessions')) return jsonResponse({ detail: '服务异常' }, 500);
        return jsonResponse({});
      }),
    );
    render(<Sessions />);
    await waitFor(() => expect(screen.getByText('加载失败')).toBeTruthy());
    expect(screen.getByText('服务异常')).toBeTruthy();
  });
});
