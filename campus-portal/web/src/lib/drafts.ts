/**
 * 草稿存储：优先存后端（按登录邮箱隔离，换设备 / 清缓存 / 换浏览器都能接着改），
 * 未登录或请求失败时降级到 localStorage，本地照常可用。
 *
 * 读：loadDrafts() 先读本地快照（同步、渲染即可用），再用 hydrateDrafts() 拉后端
 *     覆盖并刷新本地，成功后派发 drafts-changed 让页面重渲染。
 * 写：persistDrafts(list) 先写本地副本（同步），再整份 PUT 到后端。
 */

import { authToken } from './auth';
import type { ComposeResult } from './api';

const DRAFTS_KEY = 'campus.drafts.v1';
export const MAX_DRAFTS = 5;

export interface Draft {
  id: string;
  at: number;
  topic: string;
  result: ComposeResult;
}

/** 本地快照（同步读，作为首屏与离线回退）。 */
export function loadDrafts(): Draft[] {
  try {
    const raw = window.localStorage.getItem(DRAFTS_KEY);
    const parsed = raw ? (JSON.parse(raw) as unknown) : null;
    return Array.isArray(parsed) ? (parsed as Draft[]).filter((d) => d && d.result) : [];
  } catch {
    return [];
  }
}

function writeLocal(list: Draft[]): Draft[] {
  try {
    window.localStorage.setItem(DRAFTS_KEY, JSON.stringify(list));
  } catch {
    // 存满了也不影响出稿：降级为本次会话内可用
  }
  return list;
}

/**
 * 写草稿：同步写本地副本（保证当前会话/离线可用），同时尽力同步到后端。
 * 未登录时不发请求，只留在本地。
 */
export function persistDrafts(list: Draft[]): Draft[] {
  const local = writeLocal(list.slice(0, MAX_DRAFTS));
  void pushDrafts(local);
  return local;
}

/** 从后端拉取该用户的草稿并覆盖本地；失败或无登录时静默保留本地。 */
export async function hydrateDrafts(): Promise<void> {
  if (!authToken()) return;
  try {
    const r = await fetch('/api/drafts', {
      headers: { Authorization: `Bearer ${authToken()}` },
    });
    if (!r.ok) return;
    const data = (await r.json()) as { items?: Draft[] };
    const items = (data.items ?? []).filter((d) => d && d.result);
    writeLocal(items);
    // 通知界面用后端结果重渲染（不触发再次上传）
    window.dispatchEvent(new Event('campus:drafts-changed'));
  } catch {
    // 离线 / 后端不可用：本地副本照常可用
  }
}

async function pushDrafts(list: Draft[]): Promise<void> {
  if (!authToken()) return;
  try {
    await fetch('/api/drafts', {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${authToken()}`,
      },
      body: JSON.stringify({ drafts: list }),
    });
  } catch {
    // 失败不影响本地
  }
}

/** 后端删除一篇（幂等）；本地已在当前调用里删过了。 */
export async function deleteDraftRemote(id: string): Promise<void> {
  if (!authToken()) return;
  try {
    await fetch(`/api/drafts/${encodeURIComponent(id)}`, {
      method: 'DELETE',
      headers: { Authorization: `Bearer ${authToken()}` },
    });
  } catch {
    // 忽略，下次 hydrate 会对齐
  }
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
