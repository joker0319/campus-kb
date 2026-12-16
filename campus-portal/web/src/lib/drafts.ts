/** 本地草稿：只留最新一版（含素材），版本对比是会话内的能力。 */

import type { ComposeResult } from './api';

const DRAFTS_KEY = 'campus.drafts.v1';
export const MAX_DRAFTS = 5;

export interface Draft {
  id: string;
  at: number;
  topic: string;
  result: ComposeResult;
}

export function loadDrafts(): Draft[] {
  try {
    const raw = window.localStorage.getItem(DRAFTS_KEY);
    const parsed = raw ? (JSON.parse(raw) as unknown) : null;
    return Array.isArray(parsed) ? (parsed as Draft[]).filter((d) => d && d.result) : [];
  } catch {
    return [];
  }
}

export function persistDrafts(list: Draft[]): Draft[] {
  try {
    window.localStorage.setItem(DRAFTS_KEY, JSON.stringify(list));
  } catch {
    // 存满了也不影响出稿：降级为本次会话内可用
  }
  return list;
}

/** 时间戳只在事件回调里取；包一层，避免被当成渲染期调用。 */
export function now(): number {
  return Date.now();
}

export function newDraftId(): string {
  return `d${now()}`;
}

export function timeLabel(at: number): string {
  const d = new Date(at);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getMonth() + 1}/${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
