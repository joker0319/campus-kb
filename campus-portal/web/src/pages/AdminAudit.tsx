import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { SoftBackdrop } from '../components/SoftBackdrop';
import { AppRail } from '../components/AppRail';
import {
  ApiHttpError,
  approveApproval,
  getApprovals,
  getAuditEvents,
  rejectApproval,
  type ApprovalItem,
  type ApprovalStatus,
  type AuditEventItem,
  type AuditStatus,
  type ToolRisk,
} from '../lib/api';
import shell from '../styles/railShell.module.css';
import s from '../styles/adminAudit.module.css';

type Tab = 'audit' | 'approvals';

const PAGE_SIZE = 50;

const STATUS_LABEL: Record<string, string> = {
  ok: '成功',
  error: '出错',
  denied: '已拦截',
  pending: '待审批',
  approved: '已通过',
  rejected: '已驳回',
  consumed: '已执行',
  expired: '已过期',
};

const RISK_LABEL: Record<string, string> = {
  read: '只读',
  write: '写入',
  destructive: '破坏',
};

function initialTab(): Tab {
  const query = window.location.hash.split('?')[1] ?? '';
  return new URLSearchParams(query).get('tab') === 'approvals' ? 'approvals' : 'audit';
}

function fmtTime(raw: string): string {
  if (!raw) return '—';
  const d = new Date(raw);
  if (Number.isNaN(d.getTime())) return raw;
  return d.toLocaleString('zh-CN', { hour12: false });
}

function summaryText(args: Record<string, unknown> | undefined): string {
  if (!args || Object.keys(args).length === 0) return '—';
  const text = JSON.stringify(args);
  return text.length > 160 ? `${text.slice(0, 160)}…` : text;
}

function detailText(detail: Record<string, unknown>, key: string): string {
  const value = detail[key];
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  return '';
}

function statusClass(status: string): string {
  if (status === 'ok' || status === 'approved' || status === 'consumed') return s.tagOk ?? '';
  if (status === 'denied' || status === 'rejected' || status === 'error' || status === 'expired') {
    return s.tagErr ?? '';
  }
  return s.tagWarn ?? '';
}

function riskClass(risk: string): string {
  if (risk === 'destructive') return s.tagErr ?? '';
  if (risk === 'write') return s.tagWarn ?? '';
  return s.tagMuted ?? '';
}

function errorMessage(err: unknown, fallback: string): string {
  return err instanceof Error ? err.message : fallback;
}

/** 管理后台：MCP 工具调用审计（T1.2）与 destructive 工具人工审批（T1.3）。仅 admin 可查。 */
export default function AdminAudit() {
  const [tab, setTab] = useState<Tab>(initialTab);
  const [forbidden, setForbidden] = useState(false);

  // 审计列表
  const [events, setEvents] = useState<readonly AuditEventItem[]>([]);
  const [eventTotal, setEventTotal] = useState(0);
  const [eventOffset, setEventOffset] = useState(0);
  const [eventLoading, setEventLoading] = useState(false);
  const [eventError, setEventError] = useState('');
  const [draft, setDraft] = useState<{ status: AuditStatus | ''; risk: ToolRisk | ''; actor: string; tool: string }>({
    status: '',
    risk: '',
    actor: '',
    tool: '',
  });
  const [applied, setApplied] = useState(draft);

  // 审批列表
  const [approvals, setApprovals] = useState<readonly ApprovalItem[]>([]);
  const [approvalTotal, setApprovalTotal] = useState(0);
  const [approvalStatus, setApprovalStatus] = useState<ApprovalStatus | ''>('pending');
  const [approvalLoading, setApprovalLoading] = useState(false);
  const [approvalError, setApprovalError] = useState('');
  const [reasons, setReasons] = useState<Record<string, string>>({});
  const [busyId, setBusyId] = useState('');

  const onApiError = useCallback((err: unknown, fallback: string, setError: (v: string) => void) => {
    if (err instanceof ApiHttpError && err.status === 403) {
      setForbidden(true);
      return;
    }
    setError(errorMessage(err, fallback));
  }, []);

  const loadEvents = useCallback(
    async (query: typeof applied, offset: number) => {
      setEventLoading(true);
      setEventError('');
      try {
        const res = await getAuditEvents({
          action: 'tool.call',
          status: query.status,
          risk: query.risk,
          actor: query.actor,
          tool: query.tool,
          limit: PAGE_SIZE,
          offset,
        });
        setEvents(res.items);
        setEventTotal(res.total);
        setEventOffset(offset);
      } catch (err) {
        onApiError(err, '审计记录加载失败', setEventError);
      } finally {
        setEventLoading(false);
      }
    },
    [onApiError],
  );

  const loadApprovals = useCallback(
    async (status: ApprovalStatus | '') => {
      setApprovalLoading(true);
      setApprovalError('');
      try {
        const res = await getApprovals(status, PAGE_SIZE);
        setApprovals(res.items);
        setApprovalTotal(res.total);
      } catch (err) {
        onApiError(err, '审批列表加载失败', setApprovalError);
      } finally {
        setApprovalLoading(false);
      }
    },
    [onApiError],
  );

  useEffect(() => {
    if (forbidden) return;
    let alive = true;
    // 微任务里再发起加载：避免在 effect 同步阶段 setState 触发级联渲染
    void Promise.resolve().then(() => {
      if (!alive) return;
      if (tab === 'audit') return loadEvents(applied, 0);
      return loadApprovals(approvalStatus);
    });
    return () => {
      alive = false;
    };
  }, [tab, applied, approvalStatus, forbidden, loadEvents, loadApprovals]);

  const applyFilters = (e: FormEvent) => {
    e.preventDefault();
    // 新对象引用触发 effect 重新拉取（同条件点查询也会刷新）
    setApplied({ ...draft });
  };

  const resetFilters = () => {
    const empty = { status: '' as const, risk: '' as const, actor: '', tool: '' };
    setDraft(empty);
    setApplied({ ...empty });
  };

  const decide = async (id: string, decision: 'approve' | 'reject') => {
    if (busyId) return;
    setBusyId(id);
    setApprovalError('');
    try {
      const reason = (reasons[id] ?? '').trim();
      if (decision === 'approve') await approveApproval(id, reason);
      else await rejectApproval(id, reason);
      setReasons((prev) => ({ ...prev, [id]: '' }));
      await loadApprovals(approvalStatus);
    } catch (err) {
      onApiError(err, decision === 'approve' ? '审批通过失败' : '驳回失败', setApprovalError);
    } finally {
      setBusyId('');
    }
  };

  const switchTab = (next: Tab) => {
    setTab(next);
    window.history.replaceState(null, '', next === 'approvals' ? '#/audit?tab=approvals' : '#/audit');
  };

  return (
    <div className={shell.shell}>
      <AppRail
        active="audit"
        drafts={[]}
        onOpenDraft={() => undefined}
        onRemoveDraft={() => undefined}
      />
      <div className={shell.editor}>
        <div className={s.page}>
          <SoftBackdrop />
          <header className={s.bar}>
            <a className={s.back} href="#/">
              ← 返回首页
            </a>
            <span className={s.barName}>审计管理</span>
            <span className={s.barTag}>仅管理员可见 · MCP 工具调用审计与人工审批</span>
          </header>

          <div className={s.body}>
            <div className={s.inner}>
              <section className={s.intro}>
                <p className={s.kicker}>AUDIT & APPROVALS</p>
                <h1 className={s.title}>工具调用审计</h1>
                <p className={s.sub}>
                  每次 MCP 工具调用（成功、报错、被限流/权限/确认/审批拦截）都落库一条记录，参数已脱敏；
                  destructive 级工具需要管理员在此审批后才可执行一次。
                </p>
              </section>

              {forbidden ? (
                <div className={s.notice} role="alert">
                  <strong>需要管理员权限</strong>
                  <p>当前登录账号无权查看审计与审批记录，请联系管理员调整角色。</p>
                </div>
              ) : (
                <>
                  <div className={s.tabs} role="tablist" aria-label="管理视图">
                    <button
                      type="button"
                      role="tab"
                      aria-selected={tab === 'audit'}
                      className={`${s.tab} ${tab === 'audit' ? s.tabOn : ''}`}
                      onClick={() => switchTab('audit')}
                    >
                      <span className={s.tabLabel}>调用审计</span>
                      <span className={s.tabSub}>{eventTotal} 条</span>
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={tab === 'approvals'}
                      className={`${s.tab} ${tab === 'approvals' ? s.tabOn : ''}`}
                      onClick={() => switchTab('approvals')}
                    >
                      <span className={s.tabLabel}>人工审批</span>
                      <span className={s.tabSub}>{approvalTotal} 条</span>
                    </button>
                  </div>

                  {tab === 'audit' ? (
                    <section aria-label="调用审计">
                      <form className={s.filters} onSubmit={applyFilters}>
                        <label className={s.field}>
                          <span>结果</span>
                          <select
                            aria-label="结果过滤"
                            value={draft.status}
                            onChange={(e) =>
                              setDraft((prev) => ({ ...prev, status: e.target.value as AuditStatus | '' }))
                            }
                          >
                            <option value="">全部</option>
                            <option value="ok">成功</option>
                            <option value="error">出错</option>
                            <option value="denied">已拦截</option>
                          </select>
                        </label>
                        <label className={s.field}>
                          <span>风险级</span>
                          <select
                            aria-label="风险级过滤"
                            value={draft.risk}
                            onChange={(e) =>
                              setDraft((prev) => ({ ...prev, risk: e.target.value as ToolRisk | '' }))
                            }
                          >
                            <option value="">全部</option>
                            <option value="read">只读</option>
                            <option value="write">写入</option>
                            <option value="destructive">破坏</option>
                          </select>
                        </label>
                        <label className={s.field}>
                          <span>调用主体</span>
                          <input
                            aria-label="调用主体"
                            value={draft.actor}
                            placeholder="如 claude / stdio"
                            onChange={(e) => setDraft((prev) => ({ ...prev, actor: e.target.value }))}
                          />
                        </label>
                        <label className={s.field}>
                          <span>工具名</span>
                          <input
                            aria-label="工具名"
                            value={draft.tool}
                            placeholder="如 draft_article"
                            onChange={(e) => setDraft((prev) => ({ ...prev, tool: e.target.value }))}
                          />
                        </label>
                        <div className={s.actions}>
                          <button type="submit" className={s.primary} disabled={eventLoading}>
                            查询
                          </button>
                          <button type="button" className={s.ghost} onClick={resetFilters}>
                            重置
                          </button>
                        </div>
                      </form>

                      {eventError ? (
                        <p className={s.error} role="alert">
                          {eventError}
                        </p>
                      ) : null}

                      {eventLoading && events.length === 0 ? (
                        <p className={s.empty}>加载中…</p>
                      ) : events.length === 0 ? (
                        <p className={s.empty}>暂无审计记录</p>
                      ) : (
                        <div className={s.tableWrap}>
                          <table className={s.table}>
                            <thead>
                              <tr>
                                <th>时间</th>
                                <th>调用主体</th>
                                <th>工具 / 风险</th>
                                <th>结果</th>
                                <th>耗时</th>
                                <th>参数摘要（已脱敏）</th>
                              </tr>
                            </thead>
                            <tbody>
                              {events.map((ev) => {
                                const role = detailText(ev.detail, 'role');
                                const duration = detailText(ev.detail, 'durationMs');
                                const code = detailText(ev.detail, 'code');
                                const message = detailText(ev.detail, 'message');
                                const summary = ev.detail.argsSummary as Record<string, unknown> | undefined;
                                return (
                                  <tr key={ev.id}>
                                    <td className={s.time}>{fmtTime(ev.at)}</td>
                                    <td>
                                      <span className={s.mono}>{ev.actor || '—'}</span>
                                      {role ? <span className={s.subtext}>{role}</span> : null}
                                    </td>
                                    <td>
                                      <span className={s.mono}>{ev.targetId || '—'}</span>
                                      <span className={`${s.tag} ${riskClass(ev.risk)}`}>
                                        {RISK_LABEL[ev.risk] ?? ev.risk}
                                      </span>
                                    </td>
                                    <td>
                                      <span className={`${s.tag} ${statusClass(ev.status)}`}>
                                        {STATUS_LABEL[ev.status] ?? ev.status}
                                      </span>
                                      {code ? <span className={s.subtext}>{code}</span> : null}
                                      {message ? (
                                        <span className={s.subtext} title={message}>
                                          {message.length > 40 ? `${message.slice(0, 40)}…` : message}
                                        </span>
                                      ) : null}
                                    </td>
                                    <td className={s.time}>{duration ? `${duration} ms` : '—'}</td>
                                    <td>
                                      <code className={s.code}>{summaryText(summary)}</code>
                                    </td>
                                  </tr>
                                );
                              })}
                            </tbody>
                          </table>
                        </div>
                      )}

                      <div className={s.pager}>
                        <span className={s.pagerInfo}>
                          {eventTotal === 0
                            ? '共 0 条'
                            : `第 ${eventOffset + 1}–${Math.min(eventOffset + events.length, eventTotal)} 条 / 共 ${eventTotal} 条`}
                        </span>
                        <button
                          type="button"
                          className={s.ghost}
                          disabled={eventLoading || eventOffset === 0}
                          onClick={() => void loadEvents(applied, Math.max(0, eventOffset - PAGE_SIZE))}
                        >
                          上一页
                        </button>
                        <button
                          type="button"
                          className={s.ghost}
                          disabled={eventLoading || eventOffset + PAGE_SIZE >= eventTotal}
                          onClick={() => void loadEvents(applied, eventOffset + PAGE_SIZE)}
                        >
                          下一页
                        </button>
                      </div>
                    </section>
                  ) : (
                    <section aria-label="人工审批">
                      <div className={s.toolbar}>
                        <label className={s.field}>
                          <span>状态</span>
                          <select
                            aria-label="审批状态过滤"
                            value={approvalStatus}
                            onChange={(e) => setApprovalStatus(e.target.value as ApprovalStatus | '')}
                          >
                            <option value="">全部</option>
                            <option value="pending">待审批</option>
                            <option value="approved">已通过</option>
                            <option value="consumed">已执行</option>
                            <option value="rejected">已驳回</option>
                            <option value="expired">已过期</option>
                          </select>
                        </label>
                        <button
                          type="button"
                          className={s.ghost}
                          disabled={approvalLoading}
                          onClick={() => void loadApprovals(approvalStatus)}
                        >
                          刷新
                        </button>
                      </div>

                      {approvalError ? (
                        <p className={s.error} role="alert">
                          {approvalError}
                        </p>
                      ) : null}

                      {approvalLoading && approvals.length === 0 ? (
                        <p className={s.empty}>加载中…</p>
                      ) : approvals.length === 0 ? (
                        <p className={s.empty}>暂无审批单</p>
                      ) : (
                        <ul className={s.cards}>
                          {approvals.map((item) => (
                            <li key={item.id} className={s.card}>
                              <div className={s.cardHead}>
                                <span className={`${s.tag} ${statusClass(item.status)}`}>
                                  {STATUS_LABEL[item.status] ?? item.status}
                                </span>
                                <span className={s.mono}>{item.tool}</span>
                                <span className={`${s.tag} ${riskClass(item.risk)}`}>
                                  {RISK_LABEL[item.risk] ?? item.risk}
                                </span>
                                <span className={s.cardId}>{item.id}</span>
                              </div>
                              <p className={s.cardMeta}>
                                调用主体 {item.principal}（{item.role || '未知角色'}）· 发起 {fmtTime(item.requestedAt || item.at)}
                                {item.expiresAt ? ` · 到期 ${fmtTime(item.expiresAt)}` : ''}
                              </p>
                              <code className={s.code}>{summaryText(item.argsSummary)}</code>
                              {item.status !== 'pending' ? (
                                <p className={s.cardMeta}>
                                  {item.decidedBy ? `处理人 ${item.decidedBy}` : ''}
                                  {item.decidedAt ? ` · ${fmtTime(item.decidedAt)}` : ''}
                                  {item.reason ? ` · 意见：${item.reason}` : ''}
                                  {item.consumedAt ? ` · 执行于 ${fmtTime(item.consumedAt)}` : ''}
                                </p>
                              ) : (
                                <div className={s.decideRow}>
                                  <input
                                    aria-label={`审批意见 ${item.id}`}
                                    value={reasons[item.id] ?? ''}
                                    placeholder="审批意见 / 驳回原因（可选）"
                                    onChange={(e) =>
                                      setReasons((prev) => ({ ...prev, [item.id]: e.target.value }))
                                    }
                                  />
                                  <button
                                    type="button"
                                    className={s.primary}
                                    disabled={busyId === item.id}
                                    onClick={() => void decide(item.id, 'approve')}
                                  >
                                    通过
                                  </button>
                                  <button
                                    type="button"
                                    className={s.danger}
                                    disabled={busyId === item.id}
                                    onClick={() => void decide(item.id, 'reject')}
                                  >
                                    驳回
                                  </button>
                                </div>
                              )}
                            </li>
                          ))}
                        </ul>
                      )}
                      <p className={s.pagerInfo}>共 {approvalTotal} 条审批单</p>
                    </section>
                  )}
                </>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
