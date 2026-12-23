import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import App from '../App';
import { clearSession, loadSession, needsLogin, saveSession, authFetch } from '../lib/auth';

function urlOf(input: RequestInfo | URL): string {
  if (typeof input === 'string') return input;
  return input instanceof URL ? input.href : input.url;
}

function stubAuthFetch() {
  return vi.stubGlobal(
    'fetch',
    vi.fn((input: RequestInfo | URL) => {
      const url = urlOf(input);
      if (url.includes('/api/auth/code')) {
        return Promise.resolve(
          new Response(JSON.stringify({ sent: true, cooldown: 60, dev_code: '123456' }), {
            status: 200,
          }),
        );
      }
      if (url.includes('/api/auth/verify')) {
        return Promise.resolve(
          new Response(JSON.stringify({ email: 'a@b.com', token: 'tok-1', expiresAt: 1 }), {
            status: 200,
          }),
        );
      }
      if (url.includes('/api/auth/logout')) {
        return Promise.resolve(new Response(JSON.stringify({ ok: true }), { status: 200 }));
      }
      throw new Error(`unexpected url ${url}`);
    }),
  );
}

describe('登录页与路由守卫', () => {
  beforeEach(() => {
    localStorage.clear();
    window.location.hash = '';
  });
  afterEach(() => {
    window.location.hash = '';
    localStorage.clear();
    vi.unstubAllGlobals();
  });

  it('needsLogin 只拦需要登录的页面', () => {
    expect(needsLogin('#/compose', null)).toBe(true);
    expect(needsLogin('#/assistant', null)).toBe(true);
    expect(needsLogin('#/skills', null)).toBe(true);
    expect(needsLogin('#/desk', null)).toBe(false);
    expect(needsLogin('#/archive', null)).toBe(false);
    expect(needsLogin('#/', null)).toBe(false);
    expect(needsLogin('#/compose', { email: 'a@b.com', token: 't' })).toBe(false);
  });

  it('未登录访问写文章会被带到登录页，并记下来路', async () => {
    stubAuthFetch();
    window.location.hash = '#/compose';
    render(<App />);
    await waitFor(() => {
      expect(window.location.hash).toContain('#/login');
    });
    expect(window.location.hash).toContain(encodeURIComponent('#/compose'));
    expect(screen.getByRole('heading', { name: '登录' })).toBeTruthy();
  });

  it('未登录访问首页不跳登录', () => {
    stubAuthFetch();
    render(<App />);
    expect(screen.getByRole('navigation', { name: '主导航' })).toBeTruthy();
    expect(window.location.hash).toBe('');
  });

  it('邮箱 + 验证码登录成功，回到来路并保存登录态', async () => {
    stubAuthFetch();
    const user = userEvent.setup();
    window.location.hash = '#/login?from=%23%2Fassistant';
    render(<App />);

    await user.type(screen.getByLabelText('邮箱'), 'a@b.com');
    await user.click(screen.getByRole('button', { name: '获取验证码' }));
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('123456'));
    await user.type(screen.getByLabelText('验证码'), '123456');
    await user.click(screen.getByRole('button', { name: '登录并继续' }));

    await waitFor(() => expect(loadSession()?.email).toBe('a@b.com'));
    expect(window.location.hash).toBe('#/assistant');
  });

  it('验证码错误时展示后端提示', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve(new Response(JSON.stringify({ detail: '验证码不正确' }), { status: 400 })),
      ),
    );
    const user = userEvent.setup();
    window.location.hash = '#/login';
    render(<App />);
    await user.type(screen.getByLabelText('邮箱'), 'a@b.com');
    await user.type(screen.getByLabelText('验证码'), '000000');
    await user.click(screen.getByRole('button', { name: '登录并继续' }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toBe('验证码不正确'));
  });

  it('首页已登录时显示账号与退出，退出后回到登录入口', async () => {
    stubAuthFetch();
    saveSession({ email: 'a@b.com', token: 'tok' });
    const user = userEvent.setup();
    render(<App />);
    expect(screen.getByLabelText('当前账号').textContent).toContain('a@b.com');
    await user.click(screen.getByRole('button', { name: '退出' }));
    await waitFor(() => expect(screen.queryByLabelText('当前账号')).toBeNull());
    expect(screen.getByRole('link', { name: '登录' })).toBeTruthy();
    expect(loadSession()).toBeNull();
  });

  it('authFetch 收到 401 时清掉失效 token 并跳回登录页', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() => Promise.resolve(new Response('{}', { status: 401 }))),
    );
    saveSession({ email: 'a@b.com', token: 'stale-token' });
    window.location.hash = '#/compose';

    const res = await authFetch('/api/pipeline/stream');

    expect(res.status).toBe(401);
    expect(loadSession()).toBeNull();
    expect(window.location.hash).toContain('#/login');
    expect(window.location.hash).toContain(encodeURIComponent('#/compose'));
  });

  it('authFetch 在已登录时带上 Authorization 头', async () => {
    const fetchMock = vi.fn(() => Promise.resolve(new Response('{}', { status: 200 })));
    vi.stubGlobal('fetch', fetchMock);
    saveSession({ email: 'a@b.com', token: 'tok-9' });
    await authFetch('/api/x');
    const init = (fetchMock.mock.calls[0] as unknown as [RequestInfo, RequestInit])[1];
    expect(new Headers(init.headers).get('Authorization')).toBe('Bearer tok-9');
    clearSession();
  });
});
