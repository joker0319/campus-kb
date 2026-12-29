import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import AdminAudit from './AdminAudit';
import type { ApprovalItem, AuditEventItem } from '../lib/api';

function urlOf(input: RequestInfo | URL): string {
  if (typeof input === 'string') return input;
  return input instanceof URL ? input.href : input.url;
}

function jsonResponse(body: unknown, status = 200) {
  return Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    json: () => Promise.resolve(body),
  });
}

const EVENT_ONE: AuditEventItem = {
  id: 'ev-1',
  at: '2026-12-29T10:00:00Z',
  actor: 'claude',
  action: 'tool.call',
  targetType: 'tool',
  targetId: 'draft_article',
  risk: 'write',
  status: 'denied',
  detail: {
    role: 'viewer',
    durationMs: 12,
    code: 'forbidden',
    message: '角色 viewer 无权调用 write 级工具',
    argsSummary: { title: '迎新稿', api_key: '***' },
  },
};

const EVENT_TWO: AuditEventItem = {
  id: 'ev-2',
  at: '2026-12-29T10:01:00Z',
  actor: 'stdio',
  action: 'tool.call',
  targetType: 'tool',
  targetId: 'search_rules',
  risk: 'read',
  status: 'ok',
  detail: { role: 'admin', durationMs: 3, argsSummary: { keyword: '校名' } },
};

const PENDING: ApprovalItem = {
  id: 'ap-1',
  at: '2026-12-29T10:02:00Z',
  principal: 'stdio',
  role: 'admin',
  tool: 'wipe_drafts',
  risk: 'destructive',
  status: 'pending',
  argsDigest: 'd'.repeat(64),
  argsSummary: { scope: 'all' },
  requestedAt: '2026-12-29T10:02:00Z',
  expiresAt: '2026-12-29T10:32:00Z',
  decidedBy: null,
  decidedAt: null,
  reason: '',
  consumedAt: null,
};

describe('审计管理页', () => {
  beforeEach(() => {
    window.location.hash = '#/audit';
    window.localStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    window.location.hash = '';
  });

  it('渲染工具调用审计列表与脱敏参数摘要', async () => {
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = urlOf(input);
      if (url.startsWith('/api/admin/audit')) {
        return jsonResponse({ total: 2, items: [EVENT_ONE, EVENT_TWO] });
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<AdminAudit />);

    await waitFor(() => expect(screen.getByRole('table')).toBeTruthy());
    const table = screen.getByRole('table');
    expect(within(table).getByText('draft_article')).toBeTruthy();
    expect(within(table).getByText('search_rules')).toBeTruthy();
    expect(within(table).getByText('已拦截')).toBeTruthy();
    expect(within(table).getByText('forbidden')).toBeTruthy();
    expect(within(table).getByText('12 ms')).toBeTruthy();
    expect(within(table).getByText(/"api_key":"\*\*\*"/)).toBeTruthy();
    expect(screen.getByText('第 1–2 条 / 共 2 条')).toBeTruthy();

    const auditUrl = fetchMock.mock.calls.map((c) => urlOf(c[0])).find((u) => u.startsWith('/api/admin/audit'))!;
    expect(auditUrl).toContain('action=tool.call');
    expect(auditUrl).toContain('limit=50');
    expect(auditUrl).toContain('offset=0');
  });

  it('按条件筛选并翻页', async () => {
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = urlOf(input);
      if (url.startsWith('/api/admin/audit')) {
        return jsonResponse({ total: 120, items: [EVENT_ONE] });
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<AdminAudit />);
    await waitFor(() => expect(screen.getByText('draft_article')).toBeTruthy());

    fireEvent.change(screen.getByLabelText('调用主体'), { target: { value: 'claude' } });
    fireEvent.click(screen.getByRole('button', { name: '查询' }));
    await waitFor(() =>
      expect(fetchMock.mock.calls.some((c) => urlOf(c[0]).includes('actor=claude'))).toBe(true),
    );

    fireEvent.click(screen.getByRole('button', { name: '下一页' }));
    await waitFor(() =>
      expect(fetchMock.mock.calls.some((c) => urlOf(c[0]).includes('offset=50'))).toBe(true),
    );
    expect(screen.getByText('第 51–51 条 / 共 120 条')).toBeTruthy();
  });

  it('非管理员（403）显示无权限提示且不再请求列表', async () => {
    const fetchMock = vi.fn(() => jsonResponse({ detail: '需要管理员角色' }, 403));
    vi.stubGlobal('fetch', fetchMock);
    render(<AdminAudit />);

    await waitFor(() => expect(screen.getByText('需要管理员权限')).toBeTruthy());
    expect(screen.getByText(/当前登录账号无权查看/)).toBeTruthy();
    expect(screen.queryByText('draft_article')).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('人工审批 tab：展示待审批单并可通过 / 驳回', async () => {
    let approvals: ApprovalItem[] = [PENDING];
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = urlOf(input);
      if (url.startsWith('/api/admin/audit')) return jsonResponse({ total: 0, items: [] });
      if (url.startsWith('/api/admin/approvals') && (!init?.method || init.method === 'GET')) {
        return jsonResponse({ total: approvals.length, items: approvals });
      }
      if (url.includes('/api/admin/approvals/ap-1/approve') && init?.method === 'POST') {
        approvals = [{ ...PENDING, status: 'approved', decidedBy: 'admin@campus.local', reason: '确认清理' }];
        return jsonResponse(approvals[0]);
      }
      if (url.includes('/api/admin/approvals/ap-2/reject') && init?.method === 'POST') {
        approvals = [
          {
            ...PENDING,
            id: 'ap-2',
            status: 'rejected',
            decidedBy: 'admin@campus.local',
            reason: '范围太大',
          },
        ];
        return jsonResponse(approvals[0]);
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<AdminAudit />);
    await waitFor(() => expect(screen.getByText('暂无审计记录')).toBeTruthy());

    fireEvent.click(screen.getByRole('tab', { name: /人工审批/ }));
    const card = () => within(screen.getByRole('list'));
    await waitFor(() => expect(card().getByText('wipe_drafts')).toBeTruthy());
    expect(card().getByText('待审批')).toBeTruthy();
    expect(card().getByText(/"scope":"all"/)).toBeTruthy();

    fireEvent.change(screen.getByLabelText('审批意见 ap-1'), { target: { value: '确认清理' } });
    fireEvent.click(screen.getByRole('button', { name: '通过' }));
    await waitFor(() =>
      expect(fetchMock.mock.calls.some((c) => urlOf(c[0]).includes('/approve'))).toBe(true),
    );
    const postCall = fetchMock.mock.calls.find((c) => urlOf(c[0]).includes('/approve'))!;
    expect(postCall[1]?.method).toBe('POST');
    const sentBody = postCall[1]?.body;
    expect(typeof sentBody === 'string' ? sentBody : '').toContain('确认清理');
    await waitFor(() => expect(card().getByText('已通过')).toBeTruthy());
    expect(card().getByText(/处理人 admin@campus.local/)).toBeTruthy();
    expect(card().getByText(/意见：确认清理/)).toBeTruthy();

    // 驳回路径：换一张待审批单
    approvals = [{ ...PENDING, id: 'ap-2' }];
    fireEvent.click(screen.getByRole('button', { name: '刷新' }));
    await waitFor(() => expect(screen.getByLabelText('审批意见 ap-2')).toBeTruthy());
    fireEvent.change(screen.getByLabelText('审批意见 ap-2'), { target: { value: '范围太大' } });
    fireEvent.click(screen.getByRole('button', { name: '驳回' }));
    await waitFor(() =>
      expect(fetchMock.mock.calls.some((c) => urlOf(c[0]).includes('/reject'))).toBe(true),
    );
    await waitFor(() => expect(card().getByText('已驳回')).toBeTruthy());
    expect(card().getByText(/意见：范围太大/)).toBeTruthy();
  });
});
