import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createTypewriter } from './typewriter';

/** 强制走 setTimeout 分支：jsdom 下 rAF 行为不稳定，用假定时器更好控制 */
function withoutRaf() {
  Object.defineProperty(window, 'requestAnimationFrame', {
    value: undefined,
    configurable: true,
    writable: true,
  });
}

describe('createTypewriter 逐字回放', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    withoutRaf();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('按帧推进，一次只多出几个字', () => {
    const frames: string[] = [];
    const typer = createTypewriter((shown) => frames.push(shown));
    typer.feed('一二三四五六七八九十');

    vi.advanceTimersByTime(16);
    expect(frames).toHaveLength(1);
    // 积压 10 字时每帧 1 字，不会一次全吐出来
    expect(frames[0] ?? '').toBe('一');
  });

  it('推进到末尾后停止，不再重复推送', () => {
    const frames: string[] = [];
    const typer = createTypewriter((shown) => frames.push(shown));
    typer.feed('一二三');

    vi.advanceTimersByTime(500);
    const count = frames.length;
    expect(frames.at(-1)).toBe('一二三');

    vi.advanceTimersByTime(500);
    expect(frames.length).toBe(count); // 追平后不再空转
  });

  it('积压多时自动加速', () => {
    const frames: string[] = [];
    const typer = createTypewriter((shown) => frames.push(shown));
    typer.feed('甲'.repeat(200));

    vi.advanceTimersByTime(16);
    // 200 字积压 → 每帧 20 字起步，而不是一个字一个字爬
    expect(frames[0]?.length ?? 0).toBeGreaterThan(1);
    // 步长按积压的 10% 递减，越接近末尾越慢，追平需要约 1 秒
    vi.advanceTimersByTime(1200);
    expect(frames.at(-1)).toHaveLength(200);
  });

  it('分多次喂入也能接上', () => {
    const frames: string[] = [];
    const typer = createTypewriter((shown) => frames.push(shown));
    typer.feed('前');
    vi.advanceTimersByTime(16);
    typer.feed('后');
    vi.advanceTimersByTime(100);
    expect(frames.at(-1)).toBe('前后');
  });

  it('stop 之后不再推送', () => {
    const frames: string[] = [];
    const typer = createTypewriter((shown) => frames.push(shown));
    typer.feed('一二三四五');
    typer.stop();

    vi.advanceTimersByTime(500);
    expect(frames).toHaveLength(0);
  });
});
