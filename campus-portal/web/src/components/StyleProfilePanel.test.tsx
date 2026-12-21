import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { StyleProfilePanel } from './StyleProfilePanel';

const LIST = {
  updated: '2026-12-21',
  platforms: {
    wechat: {
      platform: 'wechat',
      exists: true,
      label: '公众号账号',
      status: 'pending',
      persona: '写法上多用短句分行、感叹号与引号制造节奏。',
      statsAt: '2026-12-21',
      stats: {
        sampleSize: 119,
        chars: { p25: 1054, median: 1508, p75: 2302 },
        title: { length: { p25: 21, median: 24, p75: 28 }, withExclamation: 0.39, withVerticalBar: 0.1, withNumber: 0.39 },
        sentences: { count: 2726, avgLength: 83.6, shortRatio: 0.09, longRatio: 0.66 },
        sourceLineRate: 0.86,
        ruleFindings: { total: 173, error: 75, warn: 82, info: 16, perArticle: 1.45 },
      },
    },
    xhs: {
      platform: 'xhs',
      exists: true,
      label: '小红书账号',
      status: 'active',
      persona: '校园小编带逛视角。',
      stats: { sampleSize: 21, chars: { p25: 267, median: 401, p75: 505 } },
    },
  },
};

describe('账号风格校准面板', () => {
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
        if (url.includes('/api/style-profile') && url.endsWith('/approve')) {
          return Promise.resolve(new Response('{"status":"active"}', { status: 200 }));
        }
        if (url.includes('/api/style-profile')) {
          return Promise.resolve(new Response(JSON.stringify(LIST), { status: 200 }));
        }
        return Promise.resolve(new Response('{}', { status: 200 }));
      }),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it('展示统计约定与待确认文风，确认后调 approve 并提示生效', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<StyleProfilePanel onClose={onClose} />);
    await waitFor(() => expect(screen.getByText('1508 字')).toBeTruthy());
    expect(screen.getByText('119 篇')).toBeTruthy();
    expect(screen.getByText('待确认')).toBeTruthy();
    expect(screen.getByTestId('persona-text').textContent).toContain('短句分行');

    await user.click(screen.getByRole('button', { name: '确认生效' }));
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('已确认生效'));
    const calls = (globalThis.fetch as unknown as { mock: { calls: unknown[][] } }).mock.calls;
    expect(calls.some(([u]) => String(u).includes('/api/style-profile/wechat/approve'))).toBe(true);
  });

  it('切换到小红书展示已生效状态，且无待确认操作按钮', async () => {
    const user = userEvent.setup();
    render(<StyleProfilePanel onClose={() => {}} />);
    await waitFor(() => expect(screen.getByText('1508 字')).toBeTruthy());
    await user.click(screen.getByRole('tab', { name: /小红书/ }));
    await waitFor(() => expect(screen.getByTestId('persona-text').textContent).toContain('校园小编'));
    expect(screen.getByText('已生效')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '确认生效' })).toBeNull();
  });

  it('驳回调用 reject 并清空文风提示', async () => {
    const user = userEvent.setup();
    render(<StyleProfilePanel onClose={() => {}} />);
    await waitFor(() => expect(screen.getByText('待确认')).toBeTruthy());
    await user.click(screen.getByRole('button', { name: '驳回并清空' }));
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('已驳回'));
    const calls = (globalThis.fetch as unknown as { mock: { calls: unknown[][] } }).mock.calls;
    expect(calls.some(([u]) => String(u).includes('/api/style-profile/wechat/reject'))).toBe(true);
  });
});
