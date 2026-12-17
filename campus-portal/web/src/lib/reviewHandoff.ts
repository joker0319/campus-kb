/**
 * 成稿 → 校稿台的交接，以及校稿台 → 写文章的回写。
 *
 * - handoffToDesk：把一篇稿子的纯文本与草稿 id 存进 sessionStorage，校稿台挂载时取走送审。
 * - sendBackToCompose：校稿台把选中的问题拼成改稿指令，带上当前文本与草稿 id 回写文章页，
 *   写文章页挂载后直接对该稿生成新版本（vN），形成「审 → 改 → 再审」闭环。
 */

const KEY = 'campus.review.handoff';
const BACK_KEY = 'campus.review.back';

export interface ReviewHandoff {
  readonly text: string;
  /** 校稿台顶部显示的名字 */
  readonly name: string;
  /** 对应草稿 id（有则审完可回写改稿；无则只做只读审校） */
  readonly draftId?: string;
}

export function handoffToDesk(text: string, name: string, draftId?: string): void {
  try {
    window.sessionStorage.setItem(
      KEY,
      JSON.stringify({ text, name, draftId } satisfies ReviewHandoff),
    );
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
    return {
      text: parsed.text,
      name: typeof parsed.name === 'string' ? parsed.name : '成稿',
      draftId: typeof parsed.draftId === 'string' && parsed.draftId ? parsed.draftId : undefined,
    };
  } catch {
    return null;
  }
}

// ---------- 校稿台 → 写文章页：回写改稿 ----------

export interface ReviewBack {
  /** 当前审校稿的文本（写回文章页后作为改稿的基准正文） */
  readonly text: string;
  /** 选中的问题拼成的改稿指令 */
  readonly instruction: string;
  /** 对应草稿 id：写文章页据此定位要改的那一篇 */
  readonly draftId?: string;
  /** 顶部显示的名字 */
  readonly name: string;
}

/** 把选中的校稿问题带回写文章页：跳到 #/compose 并让编辑器直接对这篇生成新版本。 */
export function sendBackToCompose(payload: ReviewBack): void {
  try {
    window.sessionStorage.setItem(BACK_KEY, JSON.stringify(payload));
  } catch {
    // 存不下仍跳转，文章页没有回写数据时会回落到正常输入
  }
  window.location.hash = '#/compose';
}

export function takeReviewBack(): ReviewBack | null {
  try {
    const raw = window.sessionStorage.getItem(BACK_KEY);
    if (!raw) return null;
    window.sessionStorage.removeItem(BACK_KEY);
    const parsed = JSON.parse(raw) as Partial<ReviewBack> | null;
    if (!parsed || typeof parsed.instruction !== 'string' || !parsed.instruction.trim()) {
      return null;
    }
    return {
      text: typeof parsed.text === 'string' ? parsed.text : '',
      instruction: parsed.instruction,
      draftId: typeof parsed.draftId === 'string' && parsed.draftId ? parsed.draftId : undefined,
      name: typeof parsed.name === 'string' ? parsed.name : '成稿',
    };
  } catch {
    return null;
  }
}
