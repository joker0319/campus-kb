import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { AppRail } from '../components/AppRail';
import { SoftBackdrop } from '../components/SoftBackdrop';
import { fetchAuthMe, loadSession } from '../lib/auth';
import {
  deleteSession,
  getSession,
  listSessions,
  renameSession,
  type SessionDetail,
  type SessionSummaryItem,
} from '../lib/api';
import shell from '../styles/railShell.module.css';
import s from '../styles/sessions.module.css';

const PAGE_SIZE = 20;

function fmtTime(raw: string): string {
  if (!raw) return '—';
  const d = new Date(raw);
  if (Number.isNaN(d.getTime())) return raw;
  return d.toLocaleString('zh-CN', { hour12: false });
}

function errorText(err: unknown, fallback: string): string {
  return err instanceof Error ? err.message : fallback;
}

function rangeText(offset: number, count: number, total: number): string {
  if (total === 0 || count === 0) return '共 0 条';
  return `第 ${offset + 1}–${offset + count} 条 / 共 ${total} 条`;
}

/** 会话管理（T2.3）：列表 / 搜索分页 / 详情 / 改标题 / 删除；归属与只读由后端按 T0.5 校验。 */
export default function Sessions() {
  const [me] = useState(() => loadSession());
  const [role, setRole] = useState(() => loadSession()?.role ?? '');
  const readOnly = role === 'viewer';

  const [items, setItems] = useState<readonly SessionSummaryItem[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const [queryDraft, setQueryDraft] = useState('');
  const [queryApplied, setQueryApplied] = useState('');

  const [selectedId, setSelectedId] = useState('');
  const [detail, setDetail] = useState<SessionDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState('');
  const [titleDraft, setTitleDraft] = useState('');
  const [saving, setSaving] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [deleting, setDeleting] = useState(false);

  // 旧登录态可能没有 role：向 /api/auth/me 补一次，决定是否按只读处理
  useEffect(() => {
    if (role) return;
    let alive = true;
    void fetchAuthMe().then((info) => {
      if (alive && info) setRole(info.role);
    });
    return () => {
      alive = false;
    };
  }, [role]);

  const loadList = useCallback(async (query: string, nextOffset: number) => {
    setLoading(true);
    setError('');
    try {
      const res = await listSessions(query, PAGE_SIZE, nextOffset);
      setItems(res.items);
      setTotal(res.total);
      setOffset(nextOffset);
      setSelectedId((prev) => {
        if (prev && res.items.some((item) => item.id === prev)) return prev;
        return res.items[0]?.id ?? '';
      });
    } catch (err) {
      setError(errorText(err, '会话列表加载失败'));
    } finally {
      setLoading(false);
    }
  }, []);

  // 首次进入与查询条件变化时回到第一页
  useEffect(() => {
    let alive = true;
    void Promise.resolve().then(() => {
      if (alive) void loadList(queryApplied, 0);
    });
    return () => {
      alive = false;
    };
  }, [queryApplied, loadList]);

  // 选中项变化时加载详情
  useEffect(() => {
    let alive = true;
    void Promise.resolve().then(() => {
      if (!alive) return;
      if (!selectedId) {
        setDetail(null);
        setDetailError('');
        setDetailLoading(false);
        return;
      }
      setDetailLoading(true);
      setDetailError('');
      setConfirming(false);
      void getSession(selectedId)
        .then((res) => {
          if (!alive) return;
          setDetail(res);
          setTitleDraft(res.title);
        })
        .catch((err: unknown) => {
          if (!alive) return;
          setDetail(null);
          setDetailError(errorText(err, '会话详情加载失败'));
        })
        .finally(() => {
          if (alive) setDetailLoading(false);
        });
    });
    return () => {
      alive = false;
    };
  }, [selectedId]);

  const applySearch = (e: FormEvent) => {
    e.preventDefault();
    setQueryApplied(queryDraft.trim());
  };

  const resetSearch = () => {
    setQueryDraft('');
    setQueryApplied('');
  };

  const goPage = (nextOffset: number) => {
    void loadList(queryApplied, Math.max(0, nextOffset));
  };

  const saveTitle = async (e: FormEvent) => {
    e.preventDefault();
    if (!detail || saving || readOnly) return;
    const next = titleDraft.trim();
    if (!next) {
      setDetailError('会话标题不能为空');
      return;
    }
    setSaving(true);
    setDetailError('');
    try {
      const updated = await renameSession(detail.id, next);
      setDetail(updated);
      setTitleDraft(updated.title);
      setItems((prev) =>
        prev.map((item) => (item.id === updated.id ? { ...item, title: updated.title } : item)),
      );
    } catch (err) {
      setDetailError(errorText(err, '标题保存失败'));
    } finally {
      setSaving(false);
    }
  };

  const removeDetail = async () => {
    if (!detail || deleting || readOnly) return;
    setDeleting(true);
    setDetailError('');
    try {
      await deleteSession(detail.id);
      setConfirming(false);
      setDetail(null);
      setSelectedId('');
      await loadList(queryApplied, offset);
    } catch (err) {
      setDetailError(errorText(err, '删除会话失败'));
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className={shell.shell}>
      <AppRail
        active="sessions"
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
            <span className={s.barName}>会话管理</span>
            <span className={s.barTag}>仅显示本人与无主历史会话 · 管理员可见全部</span>
          </header>

          <div className={s.body}>
            <div className={s.inner}>
              <section className={s.intro}>
                <p className={s.kicker}>CONVERSATIONS</p>
                <h1 className={s.title}>会话管理</h1>
                <p className={s.sub}>
                  查看资料库查询的历史会话，支持搜索、改标题、删除，或继续在助手里对话。
                  {readOnly ? ' 当前账号为只读角色，仅可查看与继续对话。' : ''}
                </p>
              </section>

              <form className={s.toolbar} onSubmit={applySearch} role="search">
                <label className={s.srOnly} htmlFor="session-search">
                  搜索会话
                </label>
                <input
                  id="session-search"
                  className={s.searchInput}
                  value={queryDraft}
                  onChange={(e) => setQueryDraft(e.target.value)}
                  placeholder="按标题、问题或回答内容搜索"
                  maxLength={200}
                />
                <button type="submit" className={s.primaryBtn}>
                  搜索
                </button>
                {queryApplied ? (
                  <button type="button" className={s.ghostBtn} onClick={resetSearch}>
                    重置
                  </button>
                ) : null}
                <span className={s.count} aria-live="polite">
                  {rangeText(offset, items.length, total)}
                </span>
              </form>

              {error ? (
                <div className={s.notice} role="alert">
                  <strong>加载失败</strong>
                  <p>{error}</p>
                </div>
              ) : null}

              <div className={s.layout}>
                <section className={s.listPane} aria-label="会话列表">
                  {loading && items.length === 0 ? (
                    <p className={s.hint}>正在加载会话…</p>
                  ) : items.length === 0 ? (
                    <p className={s.hint}>还没有会话记录，去资料库查询问一句吧。</p>
                  ) : (
                    <ul className={s.list}>
                      {items.map((item) => (
                        <li key={item.id}>
                          <button
                            type="button"
                            className={`${s.item} ${item.id === selectedId ? s.itemOn : ''}`}
                            onClick={() => setSelectedId(item.id)}
                            aria-current={item.id === selectedId ? 'true' : undefined}
                          >
                            <span className={s.itemTitle}>{item.title}</span>
                            <span className={s.itemMeta}>
                              {item.turns} 轮 · {fmtTime(item.updatedAt)}
                              {item.owner && item.owner !== me?.email ? (
                                <span className={s.ownerBadge}>{item.owner}</span>
                              ) : null}
                            </span>
                            {item.preview ? (
                              <span className={s.itemPreview}>{item.preview}</span>
                            ) : null}
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}

                  <div className={s.pager}>
                    <button
                      type="button"
                      className={s.ghostBtn}
                      onClick={() => goPage(offset - PAGE_SIZE)}
                      disabled={loading || offset <= 0}
                    >
                      上一页
                    </button>
                    <button
                      type="button"
                      className={s.ghostBtn}
                      onClick={() => goPage(offset + PAGE_SIZE)}
                      disabled={loading || offset + PAGE_SIZE >= total}
                    >
                      下一页
                    </button>
                  </div>
                </section>

                <section className={s.detailPane} aria-label="会话详情">
                  {!selectedId ? (
                    <p className={s.hint}>从左侧选择一个会话查看详情。</p>
                  ) : detailLoading ? (
                    <p className={s.hint}>正在加载会话详情…</p>
                  ) : !detail ? (
                    detailError ? (
                      <div className={s.notice} role="alert">
                        <strong>详情加载失败</strong>
                        <p>{detailError}</p>
                      </div>
                    ) : (
                      <p className={s.hint}>从左侧选择一个会话查看详情。</p>
                    )
                  ) : (
                    <>
                      <div className={s.detailHead}>
                        <form className={s.titleForm} onSubmit={(e) => void saveTitle(e)}>
                          <label className={s.srOnly} htmlFor="session-title">
                            会话标题
                          </label>
                          <input
                            id="session-title"
                            className={s.titleInput}
                            value={titleDraft}
                            onChange={(e) => setTitleDraft(e.target.value)}
                            maxLength={80}
                            disabled={readOnly || saving}
                          />
                          {!readOnly ? (
                            <button
                              type="submit"
                              className={s.primaryBtn}
                              disabled={
                                saving || !titleDraft.trim() || titleDraft.trim() === detail.title
                              }
                            >
                              {saving ? '保存中…' : '保存标题'}
                            </button>
                          ) : null}
                        </form>
                        <p className={s.meta}>
                          {detail.id} · {fmtTime(detail.updatedAt)} · {detail.owner ?? '无主历史'}
                        </p>
                        {detailError ? (
                          <p className={s.inlineError} role="alert">
                            {detailError}
                          </p>
                        ) : null}
                        <div className={s.actions}>
                          <a
                            className={s.linkBtn}
                            href={`#/assistant?session=${encodeURIComponent(detail.id)}`}
                          >
                            继续对话 →
                          </a>
                          {!readOnly ? (
                            confirming ? (
                              <span className={s.confirmRow}>
                                <span>确认删除这个会话？删除后不可恢复。</span>
                                <button
                                  type="button"
                                  className={s.dangerBtn}
                                  onClick={() => void removeDetail()}
                                  disabled={deleting}
                                >
                                  {deleting ? '删除中…' : '确认删除'}
                                </button>
                                <button
                                  type="button"
                                  className={s.ghostBtn}
                                  onClick={() => setConfirming(false)}
                                  disabled={deleting}
                                >
                                  取消
                                </button>
                              </span>
                            ) : (
                              <button
                                type="button"
                                className={s.dangerBtn}
                                onClick={() => setConfirming(true)}
                              >
                                删除会话
                              </button>
                            )
                          ) : null}
                        </div>
                      </div>

                      <ol className={s.turns}>
                        {detail.turns.map((turn, idx) => (
                          <li
                            key={`${idx}-${turn.role}`}
                            className={`${s.turn} ${turn.role === 'user' ? s.turnUser : s.turnAssistant}`}
                          >
                            <span className={s.turnRole}>
                              {turn.role === 'user' ? '用户' : '助手'}
                            </span>
                            <p className={s.turnText}>{turn.content}</p>
                          </li>
                        ))}
                      </ol>

                      {detail.brief ? (
                        <details className={s.brief}>
                          <summary>较早对话摘要</summary>
                          <pre>{detail.brief}</pre>
                        </details>
                      ) : null}
                    </>
                  )}
                </section>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
