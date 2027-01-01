import { expect, test } from '@playwright/test';
import type { Page, Route } from '@playwright/test';

/**
 * 前端 E2E（T2.4）：在构建产物（vite preview）上用真实浏览器跑关键路径，
 * /api/* 通过 page.route 模拟，不依赖后端、模型密钥或语料。
 */

type Turn = { role: 'user' | 'assistant'; content: string };
type SessionRecord = {
  id: string;
  title: string;
  owner: string;
  turns: Turn[];
  brief: string;
  updatedAt: string;
};

function seedSessions(): SessionRecord[] {
  return [
    {
      id: 'sess-openday',
      title: '开放日安排咨询',
      owner: 'reviewer@campus.local',
      turns: [
        { role: 'user', content: '开放日几点开始？' },
        { role: 'assistant', content: '上午九点开始，有实验室参观。' },
      ],
      brief: '',
      updatedAt: '2027-01-01T08:00:00Z',
    },
    {
      id: 'sess-library',
      title: '图书馆借阅规则',
      owner: 'reviewer@campus.local',
      turns: [
        { role: 'user', content: '借书能借多久？' },
        { role: 'assistant', content: '本科生一次可借 30 天。' },
      ],
      brief: '',
      updatedAt: '2026-12-31T08:00:00Z',
    },
  ];
}

async function respond(route: Route, payload: unknown, status = 200): Promise<void> {
  await route.fulfill({
    status,
    contentType: 'application/json',
    body: JSON.stringify(payload),
  });
}

/** 在页面脚本执行前写入登录态（localStorage），跳过登录页。 */
async function loginAs(
  page: Page,
  role: 'editor' | 'viewer' | 'admin',
  email = 'reviewer@campus.local',
): Promise<void> {
  await page.addInitScript(
    (user) => {
      window.localStorage.setItem('campus.auth.v1', JSON.stringify(user));
    },
    { email, token: 'e2e-token', role },
  );
}

type MockState = {
  sessions: SessionRecord[];
  patchCount: number;
  deleteCount: number;
  meRole: string;
};

function sessionsState(): MockState {
  return {
    sessions: seedSessions(),
    patchCount: 0,
    deleteCount: 0,
    meRole: 'editor',
  };
}

/** 模拟会话管理相关接口（列表过滤、详情、改名、删除与登录态）。 */
function mockSessionsApi(state: MockState) {
  return async (route: Route, url: URL): Promise<void> => {
    const method = route.request().method();
    const path = url.pathname;
    if (path === '/api/auth/me') {
      await respond(route, { email: 'reviewer@campus.local', role: state.meRole });
      return;
    }
    if (path === '/api/drafts') {
      await respond(route, { total: 0, items: [] });
      return;
    }
    if (path === '/api/style-profile') {
      await respond(route, { platforms: {} });
      return;
    }
    if (path === '/api/agent/sessions' && method === 'GET') {
      const query = (url.searchParams.get('query') ?? '').trim().toLowerCase();
      const filtered = state.sessions.filter(
        (item) =>
          !query ||
          item.title.toLowerCase().includes(query) ||
          item.turns.some((turn) => turn.content.toLowerCase().includes(query)),
      );
      const offset = Number(url.searchParams.get('offset') ?? '0');
      const limit = Number(url.searchParams.get('limit') ?? '50');
      const items = filtered.slice(offset, offset + limit).map((item) => ({
        id: item.id,
        title: item.title,
        owner: item.owner,
        turns: item.turns.filter((turn) => turn.role === 'user').length,
        preview: item.turns[item.turns.length - 1]?.content ?? '',
        updatedAt: item.updatedAt,
      }));
      await respond(route, { total: filtered.length, items });
      return;
    }
    const match = /^\/api\/agent\/sessions\/([^/]+)$/.exec(path);
    if (match) {
      const id = decodeURIComponent(match[1] ?? '');
      const index = state.sessions.findIndex((item) => item.id === id);
      const current = state.sessions[index];
      if (index < 0 || !current) {
        await respond(route, { detail: '会话不存在' }, 404);
        return;
      }
      if (method === 'GET') {
        await respond(route, current);
        return;
      }
      if (method === 'PATCH') {
        const body = JSON.parse(route.request().postData() ?? '{}') as { title?: string };
        state.patchCount += 1;
        current.title = String(body.title ?? '').trim();
        await respond(route, current);
        return;
      }
      if (method === 'DELETE') {
        state.deleteCount += 1;
        state.sessions.splice(index, 1);
        await respond(route, { ok: true });
        return;
      }
    }
    await respond(route, { detail: `未模拟的接口：${method} ${path}` }, 404);
  };
}

test('首页渲染并可导航到校稿台', async ({ page }) => {
  await page.route('**/api/**', async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === '/api/review') {
      await respond(route, {
        findings: [],
        counts: { total: 0, error: 0, warn: 0, info: 0 },
        ruleCount: 0,
      });
      return;
    }
    if (url.pathname === '/api/rules') {
      await respond(route, { total: 0, rules: [] });
      return;
    }
    if (url.pathname === '/api/drafts') {
      await respond(route, { total: 0, items: [] });
      return;
    }
    await respond(route, {});
  });
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1 })).toContainText('写出能发的');
  await page.getByRole('link', { name: '校稿台' }).click();
  await expect(page).toHaveURL(/#\/desk/);
  await expect(page.getByRole('button', { name: '粘贴稿件' })).toBeVisible();
});

test('未登录访问会话页被引导登录并在登录后回跳', async ({ page }) => {
  const state = sessionsState();
  const handler = mockSessionsApi(state);
  await page.route('**/api/**', async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === '/api/auth/code') {
      await respond(route, { sent: true, cooldown: 60, dev_code: '123456' });
      return;
    }
    if (url.pathname === '/api/auth/verify') {
      await respond(route, {
        email: 'reviewer@campus.local',
        role: 'editor',
        token: 'e2e-token',
        expiresAt: '2099-01-01T00:00:00Z',
        dev: true,
      });
      return;
    }
    await handler(route, url);
  });

  await page.goto('/#/sessions');
  await expect(page).toHaveURL(/#\/login\?from=/);
  await page.locator('#login-email').fill('reviewer@campus.local');
  await page.getByRole('button', { name: '获取验证码' }).click();
  await expect(page.getByText('开发环境验证码')).toContainText('123456');
  await page.locator('#login-code').fill('123456');
  await page.getByRole('button', { name: '登录并继续' }).click();

  await expect(page).toHaveURL(/#\/sessions$/);
  await expect(page.getByRole('heading', { level: 1, name: '会话管理' })).toBeVisible();
  await expect(
    page.getByRole('region', { name: '会话列表' }).getByRole('button', { name: /开放日安排咨询/ }),
  ).toBeVisible();
  const saved = await page.evaluate(() => window.localStorage.getItem('campus.auth.v1'));
  expect(saved).toContain('reviewer@campus.local');
});

test('会话管理：列表、详情、改名、搜索与二次确认删除', async ({ page }) => {
  const state = sessionsState();
  const handler = mockSessionsApi(state);
  await loginAs(page, 'editor');
  await page.route('**/api/**', async (route) => {
    await handler(route, new URL(route.request().url()));
  });

  await page.goto('/#/sessions');
  const list = page.getByRole('region', { name: '会话列表' });
  const detail = page.getByRole('region', { name: '会话详情' });

  await expect(page.getByRole('heading', { level: 1, name: '会话管理' })).toBeVisible();
  await expect(list.getByRole('button', { name: /开放日安排咨询/ })).toBeVisible();
  await expect(detail.getByText('上午九点开始，有实验室参观。')).toBeVisible();

  // 切换会话查看详情
  await list.getByRole('button', { name: /图书馆借阅规则/ }).click();
  await expect(detail.getByText('本科生一次可借 30 天。')).toBeVisible();

  // 修改标题后列表同步
  await page.locator('#session-title').fill('借阅规则（已更新）');
  await detail.getByRole('button', { name: '保存标题' }).click();
  await expect(list.getByRole('button', { name: /借阅规则（已更新）/ })).toBeVisible();
  expect(state.patchCount).toBe(1);

  // 搜索与重置
  await page.locator('#session-search').fill('开放日');
  await page.getByRole('button', { name: '搜索' }).click();
  await expect(list.getByRole('button', { name: /开放日安排咨询/ })).toBeVisible();
  await expect(list.getByRole('button', { name: /借阅规则/ })).toHaveCount(0);
  await expect(page.getByText(/共 1 条/)).toBeVisible();
  await page.getByRole('button', { name: '重置' }).click();
  await expect(list.getByRole('button', { name: /借阅规则（已更新）/ })).toBeVisible();

  // 二次确认删除当前会话
  await list.getByRole('button', { name: /开放日安排咨询/ }).click();
  await expect(detail.getByText('上午九点开始，有实验室参观。')).toBeVisible();
  await detail.getByRole('button', { name: '删除会话' }).click();
  await expect(detail.getByText('确认删除这个会话？删除后不可恢复。')).toBeVisible();
  await detail.getByRole('button', { name: '确认删除' }).click();
  await expect(list.getByRole('button', { name: /开放日安排咨询/ })).toHaveCount(0);
  await expect(list.getByRole('button', { name: /借阅规则（已更新）/ })).toBeVisible();
  expect(state.deleteCount).toBe(1);
});

test('助手深链 #/assistant?session= 恢复服务端历史问答', async ({ page }) => {
  await loginAs(page, 'editor');
  await page.route('**/api/**', async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === '/api/agent/sessions/hist-1') {
      await respond(route, {
        id: 'hist-1',
        title: '历史会话',
        owner: 'reviewer@campus.local',
        turns: [
          { role: 'user', content: '上次问的：奠基仪式是什么时候？' },
          { role: 'assistant', content: '上次答的：2021 年 4 月 22 日。' },
        ],
        brief: '',
        updatedAt: '2027-01-01T08:00:00Z',
      });
      return;
    }
    if (url.pathname === '/api/drafts') {
      await respond(route, { total: 0, items: [] });
      return;
    }
    if (url.pathname === '/api/style-profile') {
      await respond(route, { platforms: {} });
      return;
    }
    await respond(route, {});
  });

  await page.goto('/#/assistant?session=hist-1');
  await expect(page.getByText('上次问的：奠基仪式是什么时候？')).toBeVisible();
  await expect(page.getByText('上次答的：2021 年 4 月 22 日。')).toBeVisible();
  await expect(
    page.getByPlaceholder('今天帮你查点什么？问规范、翻档案、找选题，一句话就行'),
  ).toBeVisible();
  await expect
    .poll(() => page.evaluate(() => localStorage.getItem('campus-agent-session')))
    .toBe('hist-1');
  // 历史回合不渲染实时轨迹文案
  await expect(page.getByText('本轮未调用工具。')).toHaveCount(0);
});

test('只读角色（viewer）在会话页隐藏保存与删除入口', async ({ page }) => {
  const state = sessionsState();
  state.meRole = 'viewer';
  const handler = mockSessionsApi(state);
  await loginAs(page, 'viewer');
  await page.route('**/api/**', async (route) => {
    await handler(route, new URL(route.request().url()));
  });

  await page.goto('/#/sessions');
  const detail = page.getByRole('region', { name: '会话详情' });
  await expect(page.getByText('当前账号为只读角色，仅可查看与继续对话。')).toBeVisible();
  await expect(detail.getByText('上午九点开始，有实验室参观。')).toBeVisible();
  await expect(detail.getByRole('button', { name: '保存标题' })).toHaveCount(0);
  await expect(detail.getByRole('button', { name: '删除会话' })).toHaveCount(0);
  await expect(detail.getByRole('link', { name: /继续对话/ })).toBeVisible();
  await expect(page.locator('#session-title')).toBeDisabled();
});
