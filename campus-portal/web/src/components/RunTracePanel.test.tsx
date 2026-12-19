import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { RunTracePanel } from './RunTracePanel';
import type { TraceRunDetail } from '../lib/api';

const BOARD = {
  tasks: [
    { id: 'risk', label: '输入风险检查', status: 'done', detail: '通过', by: 'gatekeeper' },
    { id: 'revise', label: '自动修订', status: 'skipped', detail: '没有需要修订的 error', by: '' },
  ],
  events: [
    { type: 'task_claimed', actor: 'gatekeeper', taskId: 'risk', message: '通过', at: 0 },
    { type: 'task_done', actor: 'gatekeeper', taskId: 'risk', message: '通过', at: 3 },
  ],
  artifactNames: ['ctx', 'article'],
};

describe('运行轨迹面板', () => {
  it('默认折叠，点开后展示黑板任务与状态', async () => {
    const user = userEvent.setup();
    render(
      <RunTracePanel
        board={BOARD}
        steps={[{ id: 'retrieve', label: '检索语料', detail: '命中 2 条' }]}
      />,
    );

    expect(screen.queryByRole('region', { name: '运行轨迹' })).toBeNull();
    await user.click(screen.getByRole('button', { name: /轨迹/ }));

    const region = screen.getByRole('region', { name: '运行轨迹' });
    expect(region).toBeTruthy();
    expect(screen.getByText('输入风险检查')).toBeTruthy();
    expect(screen.getAllByText('完成').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('跳过')).toBeTruthy();
    expect(screen.getByText('检索语料')).toBeTruthy();
  });

  it('有 runId 时点开按需拉完整 trace（含每步耗时）', async () => {
    const user = userEvent.setup();
    const detail: TraceRunDetail = {
      runId: 'tr-1',
      ok: true,
      steps: [
        { id: 'risk', label: '输入风险检查', detail: '通过', at: 0, ms: 4 },
        { id: 'retrieve', label: '检索语料', detail: '命中 2 条', at: 4, ms: 120 },
      ],
      board: { tasks: BOARD.tasks, events: [], artifactNames: [] },
    };
    const onLoadDetail = vi.fn(() => Promise.resolve(detail));
    render(<RunTracePanel runId="tr-1" onLoadDetail={onLoadDetail} />);

    await user.click(screen.getByRole('button', { name: /轨迹/ }));
    await waitFor(() => expect(onLoadDetail).toHaveBeenCalledWith('tr-1'));
    await waitFor(() => expect(screen.getByText('4ms')).toBeTruthy());
    expect(screen.getByText('120ms')).toBeTruthy();
  });

  it('加载失败时展示错误信息', async () => {
    const user = userEvent.setup();
    const onLoadDetail = vi.fn(() => Promise.reject(new Error('运行记录不存在')));
    render(<RunTracePanel runId="tr-x" onLoadDetail={onLoadDetail} />);

    await user.click(screen.getByRole('button', { name: /轨迹/ }));
    await waitFor(() => expect(screen.getByText('运行记录不存在')).toBeTruthy());
  });

  it('没有数据时展示空态', async () => {
    const user = userEvent.setup();
    render(<RunTracePanel />);
    await user.click(screen.getByRole('button', { name: /轨迹/ }));
    expect(screen.getByText('本次运行暂无轨迹记录')).toBeTruthy();
  });
});
