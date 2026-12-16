/** 成稿 → 校稿台的交接：把一篇稿子的纯文本存进 sessionStorage，校稿台挂载时取走送审。 */

const KEY = 'campus.review.handoff';

export interface ReviewHandoff {
  readonly text: string;
  /** 校稿台顶部显示的名字 */
  readonly name: string;
}

export function handoffToDesk(text: string, name: string): void {
  try {
    window.sessionStorage.setItem(KEY, JSON.stringify({ text, name } satisfies ReviewHandoff));
  } catch {
    // 存不下也不影响跳转：校稿台会用默认示例稿
  }
  window.location.hash = '#/desk';
}

export function takeHandoff(): ReviewHandoff | null {
  try {
    const raw = window.sessionStorage.getItem(KEY);
    if (!raw) return null;
    window.sessionStorage.removeItem(KEY);
    const parsed = JSON.parse(raw) as Partial<ReviewHandoff> | null;
    if (!parsed || typeof parsed.text !== 'string' || !parsed.text.trim()) return null;
    return { text: parsed.text, name: typeof parsed.name === 'string' ? parsed.name : '成稿' };
  } catch {
    return null;
  }
}
