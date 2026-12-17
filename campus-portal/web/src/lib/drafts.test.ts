import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { deleteDraftRemote, hydrateDrafts, loadDrafts, persistDrafts, type Draft } from './drafts';

const RESULT = { topic: 't', article: { title: '标题' }, sources: [], rules: [] } as never;

const draft = (id: string, title: string): Draft => ({
  id,
  at: 1700000000000,
  topic: title,
  result: { ...(RESULT as object), article: { title } } as never,
});

describe('drafts 草稿存储（后端优先 + 本地回退）', () => {
  beforeEach(() => {
    localStorage.clear();
    localStorage.setItem(
      'campus.auth.v1',
      JSON.stringify({ email: 'test@campus.local', token: 'test-token' }),
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    localStorage.clear();
  });

  it('未登录时只写本地，不发请求', () => {
    localStorage.removeItem('campus.auth.v1');
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const saved = persistDrafts([draft('d1', '甲')]);
    expect(saved).toHaveLength(1);
    expect(loadDrafts()).toEqual(saved);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('已登录时写入会 PUT 到 /api/drafts 并带上 Authorization', () => {
    const fetchMock = vi.fn((_input: RequestInfo | URL, _init?: RequestInit) =>
      Promise.resolve(new Response('{}', { status: 200 })),
    );
    vi.stubGlobal('fetch', fetchMock);

    persistDrafts([draft('d1', '甲')]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe('/api/drafts');
    expect(init?.method).toBe('PUT');
    expect((init?.headers as Record<string, string>).Authorization).toBe('Bearer test-token');
    const body = JSON.parse(init?.body as string) as { drafts: Draft[] };
    expect(body.drafts[0]!.id).toBe('d1');
  });

  it('hydrate 用后端列表覆盖本地并通知界面刷新', async () => {
    localStorage.setItem('campus.drafts.v1', JSON.stringify([]));
    const remote = [draft('r1', '远端稿')];
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve(new Response(JSON.stringify({ total: 1, items: remote }), { status: 200 })),
      ),
    );
    const listener = vi.fn();
    window.addEventListener('campus:drafts-changed', listener);

    await hydrateDrafts();

    expect(loadDrafts().map((d) => d.id)).toEqual(['r1']);
    expect(listener).toHaveBeenCalledTimes(1);
    window.removeEventListener('campus:drafts-changed', listener);
  });

  it('hydrate 失败时保留本地草稿', async () => {
    localStorage.setItem('campus.drafts.v1', JSON.stringify([draft('local1', '本地稿')]));
    vi.stubGlobal(
      'fetch',
      vi.fn(() => Promise.reject(new Error('offline'))),
    );

    await hydrateDrafts();

    expect(loadDrafts().map((d) => d.id)).toEqual(['local1']);
  });

  it('deleteDraftRemote 已登录时才调用 DELETE', async () => {
    const fetchMock = vi.fn((_input: RequestInfo | URL, _init?: RequestInit) =>
      Promise.resolve(new Response('{}', { status: 200 })),
    );
    vi.stubGlobal('fetch', fetchMock);

    await deleteDraftRemote('d/1');
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe('/api/drafts/d%2F1');
    expect(init?.method).toBe('DELETE');

    localStorage.removeItem('campus.auth.v1');
    await deleteDraftRemote('d2');
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
