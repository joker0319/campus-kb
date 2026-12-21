import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { BatchJobs } from './BatchJobs';

describe('批量成稿弹层', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('输入多行选题提交，展示各条状态', async () => {
    const user = userEvent.setup();
    const created = {
      id: 'job-1',
      platform: 'wechat',
      style: 'auto',
      status: 'running',
      createdAt: '',
      items: [
        { topic: '写一篇科研进展推文', status: 'running' },
        { topic: '写一篇校园开放日笔记', status: 'pending' },
      ],
    };
    const done = {
      ...created,
      status: 'done',
      items: [
        { topic: '写一篇科研进展推文', status: 'done', title: '科研新进展', draftId: 'd-job-1' },
        { topic: '写一篇校园开放日笔记', status: 'failed', error: '输入风险拦截：…' },
      ],
    };
    let getCount = 0;
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      if (url === '/api/jobs' && init?.method === 'POST') {
        return Promise.resolve(new Response(JSON.stringify(created), { status: 200 }));
      }
      if (url.startsWith('/api/jobs/')) {
        getCount += 1;
        return Promise.resolve(new Response(JSON.stringify(done), { status: 200 }));
      }
      return Promise.resolve(new Response('{}', { status: 200 }));
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<BatchJobs onClose={() => {}} />);
    const box = screen.getByLabelText('批量选题输入框');
    await user.type(box, '写一篇科研进展推文{Enter}写一篇校园开放日笔记');
    expect(screen.getByText('2 条选题')).toBeTruthy();
    await user.click(screen.getByRole('button', { name: '开始批量成稿' }));

    // 提交后显示处理中列表
    await waitFor(() => expect(screen.getByText('写一篇科研进展推文')).toBeTruthy());
    expect(screen.getByText('进行中')).toBeTruthy();

    // 轮询后变成完成状态
    await waitFor(() => expect(screen.getByText('科研新进展')).toBeTruthy(), { timeout: 5000 });
    expect(screen.getByText(/输入风险拦截/)).toBeTruthy();
    // 完成的条目可以直接打开草稿（带 draftId 跳到写文章页）
    const link = screen.getByRole('link', { name: /打开草稿/ });
    expect(link.getAttribute('href')).toBe('#/compose?draft=d-job-1');
    expect(getCount).toBeGreaterThanOrEqual(1);
  });

  it('空输入不允许提交', () => {
    render(<BatchJobs onClose={() => {}} />);
    const btn = screen.getByRole<HTMLButtonElement>('button', { name: '开始批量成稿' });
    expect(btn.disabled).toBe(true);
    expect(screen.getByText('0 条选题')).toBeTruthy();
  });
});
