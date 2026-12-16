import { afterEach, describe, expect, it } from 'vitest';
import { handoffToDesk, takeHandoff } from './reviewHandoff';

describe('reviewHandoff 成稿 → 校稿台交接', () => {
  afterEach(() => {
    window.sessionStorage.clear();
    window.location.hash = '';
  });

  it('写入后能取走，且只取一次', () => {
    handoffToDesk('第一段。\n\n第二段。', '科研进展');
    expect(window.location.hash).toBe('#/desk');
    expect(takeHandoff()).toEqual({ text: '第一段。\n\n第二段。', name: '科研进展' });
    expect(takeHandoff()).toBeNull();
  });

  it('空内容不写入', () => {
    handoffToDesk('   ', 'x');
    expect(takeHandoff()).toBeNull();
  });
});
