/** 登录态：token + 邮箱存 localStorage，随成稿/Agent 请求走 Authorization 头。 */

export interface SessionUser {
  readonly email: string;
  readonly token: string;
  /** 当前角色（admin / editor / viewer），旧会话可能没有，由 /api/auth/me 补齐 */
  readonly role?: string;
}

const STORAGE_KEY = 'campus.auth.v1';

/** 需要登录才能访问的路由（首页、往期推文、校稿台保持公开）。 */
export const AUTH_ROUTES = [
  'compose',
  'assistant',
  'style',
  'skills',
  'audit',
  'sessions',
] as const;

export function loadSession(): SessionUser | null {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<SessionUser> | null;
    if (!parsed || typeof parsed.email !== 'string' || typeof parsed.token !== 'string') {
      return null;
    }
    return typeof parsed.role === 'string'
      ? { email: parsed.email, token: parsed.token, role: parsed.role }
      : { email: parsed.email, token: parsed.token };
  } catch {
    return null;
  }
}

export function saveSession(user: SessionUser): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(user));
  } catch {
    // 存不下就降级为本次会话内可用
  }
}

export function clearSession(): void {
  try {
    window.localStorage.removeItem(STORAGE_KEY);
  } catch {
    // 忽略
  }
}

/** 是否管理员（角色来自登录响应或 /api/auth/me）。 */
export function isAdmin(session: SessionUser | null): boolean {
  return session?.role === 'admin';
}

/** 取当前 token（没有就是空串）。 */
export function authToken(): string {
  return loadSession()?.token ?? '';
}

/** 带登录头的 fetch：未登录时不加头，由后端 401 兜底。
 *
 * 401 时清掉失效的本地 token 并跳回登录页（带回跳地址）：
 * 后端重启/密钥变化后旧 token 会失效，不该把「请先登录后再使用」当成普通报错丢给用户。
 */
export async function authFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const token = authToken();
  const headers = new Headers(init?.headers);
  if (token) headers.set('Authorization', `Bearer ${token}`);
  const res = await fetch(input, { ...init, headers });
  if (res.status === 401) expireSession();
  return res;
}

/** 登录态已失效（401）：丢弃本地 token，跳登录页并记住当前页面。 */
export function expireSession(): void {
  clearSession();
  const here = window.location.hash;
  if (!here.startsWith('#/login')) {
    window.location.hash = `#/login?from=${encodeURIComponent(here || '#/')}`;
  }
}

/** 是否需要登录：未登录且访问受保护页面时返回 true。 */
export function needsLogin(hash: string, session: SessionUser | null): boolean {
  if (session) return false;
  return AUTH_ROUTES.some(
    (r) => hash === `#/${r}` || hash.startsWith(`#/${r}?`) || hash.startsWith(`#/${r}/`),
  );
}

// ---------- 登录接口（与后端 /api/auth/* 对应） ----------

export interface AuthCodeResult {
  readonly sent: boolean;
  readonly cooldown: number;
  /** 仅开发环境返回，直接显示在页面上方便本地联调 */
  readonly devCode?: string | null;
}

export async function requestAuthCode(email: string): Promise<AuthCodeResult> {
  const r = await fetch('/api/auth/code', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email }),
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `验证码发送失败（${r.status}）`);
  }
  const data = (await r.json()) as { sent: boolean; cooldown: number; dev_code?: string | null };
  return { sent: data.sent, cooldown: data.cooldown, devCode: data.dev_code ?? null };
}

export async function verifyAuthCode(email: string, code: string): Promise<SessionUser> {
  const r = await fetch('/api/auth/verify', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, code }),
  });
  if (!r.ok) {
    const detail = (await r.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(detail?.detail || `登录失败（${r.status}）`);
  }
  const data = (await r.json()) as { email: string; token: string; role?: string };
  return typeof data.role === 'string'
    ? { email: data.email, token: data.token, role: data.role }
    : { email: data.email, token: data.token };
}

/** 查当前登录态与角色（/api/auth/me）；未登录或失效返回 null。 */
export async function fetchAuthMe(): Promise<{ email: string; role: string } | null> {
  try {
    const r = await authFetch('/api/auth/me');
    if (!r.ok) return null;
    const data = (await r.json()) as { email?: string; role?: string };
    if (typeof data.email !== 'string' || typeof data.role !== 'string') return null;
    return { email: data.email, role: data.role };
  } catch {
    return null;
  }
}

/** 退出登录：后端无状态 token，这里只清本地并尽力通知服务端。 */
export async function logout(): Promise<void> {
  clearSession();
  try {
    await fetch('/api/auth/logout', { method: 'POST' });
  } catch {
    // 离线也不影响退出
  }
}
