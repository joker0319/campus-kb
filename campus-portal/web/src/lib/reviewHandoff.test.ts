import { afterEach, describe, expect, it } from 'vitest';
import { handoffToDesk, sendBackToCompose, takeHandoff, takeReviewBack } from './reviewHandoff';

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

  it('导入校稿台时带上 draftId，没有就缺省', () => {
    handoffToDesk('正文', '标题', 'd42');
    expect(takeHandoff()).toEqual({ text: '正文', name: '标题', draftId: 'd42' });
    handoffToDesk('正文', '标题');
    expect(takeHandoff()).toEqual({ text: '正文', name: '标题', draftId: undefined });
  });

  it('校稿台回写：取走改稿指令并只取一次', () => {
    sendBackToCompose({
      text: '第一段。',
      instruction: '- 第 2 行 [SUB-001] …',
      draftId: 'd7',
      name: '科研进展',
    });
    expect(window.location.hash).toBe('#/compose');
    expect(takeReviewBack()).toEqual({
      text: '第一段。',
      instruction: '- 第 2 行 [SUB-001] …',
      draftId: 'd7',
      name: '科研进展',
    });
    expect(takeReviewBack()).toBeNull();
  });

  it('回写指令为空时不写入', () => {
    sendBackToCompose({ text: 'x', instruction: '   ', name: 'n' });
    expect(takeReviewBack()).toBeNull();
  });
});
