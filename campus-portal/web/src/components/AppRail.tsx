import { useEffect, useRef, useState } from 'react';
import { fetchAuthMe, loadSession, saveSession } from '../lib/auth';
import { fetchStyleProfiles } from '../lib/api';
import { StyleProfilePanel } from './StyleProfilePanel';
import s from '../styles/appRail.module.css';

export type RailTab = 'assistant' | 'compose' | 'desk' | 'skills' | 'audit' | 'sessions';

export interface RailDraft {
  id: string;
  topic: string;
  at: number;
  platform?: string;
}

/**
 * 写文章页、资料库查询、校稿台、策划工具共用的左侧浅色栏：上方是功能导航，下方是草稿箱入口。
 * 点草稿箱时从侧栏右侧弹出一个小方块（popover）列出草稿，不再把列表挤在栏里。
 * 其他入口（模板、收藏……）后续往 NAV 里加即可。
 */
export function AppRail({
  active,
  drafts,
  activeDraftId,
  onOpenDraft,
  onRemoveDraft,
  onNew,
  onBatch,
}: {
  active: RailTab;
  drafts: readonly RailDraft[];
  activeDraftId?: string;
  onOpenDraft: (id: string) => void;
  onRemoveDraft: (id: string) => void;
  onNew?: () => void;
  /** 打开「批量成稿」弹层（写文章页才提供） */
  onBatch?: () => void;
}) {
  const [session, setSession] = useState(() => loadSession());
  const user = session?.email ?? null;
  const isAdminUser = session?.role === 'admin';
  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState<{ top: number; left: number } | null>(null);
  const btnRef = useRef<HTMLButtonElement | null>(null);
  const [profileOpen, setProfileOpen] = useState(false);
  const [pendingProfile, setPendingProfile] = useState(false);

  // 登录态变化（登录/退出）时刷新底部账号
  useEffect(() => {
    const sync = () => setSession(loadSession());
    window.addEventListener('hashchange', sync);
    return () => window.removeEventListener('hashchange', sync);
  }, []);

  // 旧会话里没有角色：向 /api/auth/me 取一次，决定是否显示管理入口
  useEffect(() => {
    if (!session || session.role) return;
    let alive = true;
    void fetchAuthMe().then((me) => {
      if (!alive || !me) return;
      const next = { ...session, role: me.role };
      saveSession(next);
      setSession(next);
    });
    return () => {
      alive = false;
    };
    // 只在进入页面或账号切换时补一次
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session?.email, session?.token, session?.role]);

  // 账号风格画像是否有待确认项：有则在校准入口亮一个小点
  useEffect(() => {
    if (!user) return;
    let alive = true;
    void fetchStyleProfiles()
      .then((res) => {
        if (!alive) return;
        setPendingProfile(Object.values(res.platforms).some((p) => p.status === 'pending'));
      })
      .catch(() => {
        if (alive) setPendingProfile(false);
      });
    return () => {
      alive = false;
    };
  }, [user]);

  // 点开时按按钮位置算出弹窗坐标（fixed 定位），窗口变化时跟着重算
  useEffect(() => {
    if (!open) return;
    const place = () => {
      const el = btnRef.current;
      if (!el) return;
      const r = el.getBoundingClientRect();
      setPos({ top: Math.max(12, Math.min(r.top, window.innerHeight - 120)), left: r.right + 10 });
    };
    place();
    window.addEventListener('resize', place);
    return () => window.removeEventListener('resize', place);
  }, [open]);

  // Esc 关闭小方块
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open]);

  const nav: readonly { id: RailTab; label: string; href: string }[] = [
    { id: 'compose', label: '写文章', href: '#/compose' },
    { id: 'assistant', label: '资料库查询', href: '#/assistant' },
    { id: 'sessions', label: '会话管理', href: '#/sessions' },
    { id: 'desk', label: '校稿台', href: '#/desk' },
    { id: 'skills', label: '策划工具', href: '#/skills' },
    ...(isAdminUser ? [{ id: 'audit' as const, label: '审计管理', href: '#/audit' }] : []),
  ];

  return (
    <aside className={s.rail} aria-label="功能导航">
      <div className={s.brandRow}>
        <span className={s.brandDot} />
        <span className={s.brandName}>
          {active === 'compose'
            ? '写文章'
            : active === 'desk'
              ? '校稿台'
              : active === 'skills'
                ? '策划工具'
                : active === 'audit'
                  ? '审计管理'
                  : active === 'sessions'
                    ? '会话管理'
                    : '资料库查询'}
        </span>
      </div>

      <nav className={s.nav} aria-label="功能">
        {nav.map((item) => (
          <a
            key={item.id}
            href={item.href}
            className={`${s.navItem} ${active === item.id ? s.navItemOn : ''}`}
            aria-current={active === item.id ? 'page' : undefined}
          >
            {item.label}
          </a>
        ))}
        {onBatch && (
          <button type="button" className={`${s.navItem} ${s.navItemAction}`} onClick={onBatch}>
            批量成稿
            <span className={s.badge}>批</span>
          </button>
        )}
      </nav>

      <div className={s.navSection} aria-label="账号工具">
        <button
          type="button"
          className={`${s.navItem} ${s.navItemAction}`}
          onClick={() => setProfileOpen(true)}
          aria-haspopup="dialog"
        >
          <span>账号风格</span>
          {pendingProfile && <span className={s.pendingDot} aria-label="有待确认的文风" />}
        </button>
      </div>

      {/* 草稿箱入口：点开后在侧栏右侧浮出小方块 */}
      <div className={s.draftAnchor}>
        <button
          ref={btnRef}
          type="button"
          className={`${s.navItem} ${open ? s.navItemOn : ''}`}
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          aria-haspopup="dialog"
        >
          <span>草稿箱</span>
          <span className={s.count}>{drafts.length}</span>
        </button>

        {open && (
          <>
            <div className={s.popBackdrop} onClick={() => setOpen(false)} aria-hidden="true" />
            <div
              className={s.popover}
              role="dialog"
              aria-label="草稿箱"
              style={pos ? { top: pos.top, left: pos.left } : undefined}
            >
              <div className={s.popHead}>
                <span className={s.popTitle}>草稿箱</span>
                <span className={s.count}>{drafts.length}</span>
                <button
                  type="button"
                  className={s.popClose}
                  onClick={() => setOpen(false)}
                  aria-label="关闭草稿箱"
                >
                  ✕
                </button>
              </div>
              {onNew && (
                <button
                  type="button"
                  className={s.newBtn}
                  onClick={() => {
                    onNew();
                    setOpen(false);
                  }}
                >
                  ＋ 新文章
                </button>
              )}
              {drafts.length === 0 ? (
                <p className={s.empty}>还没有草稿，先写一篇。</p>
              ) : (
                <ul className={s.popList}>
                  {drafts.map((d) => (
                    <li
                      key={d.id}
                      className={`${s.item} ${d.id === activeDraftId ? s.itemOn : ''}`}
                    >
                      <button
                        type="button"
                        className={s.open}
                        onClick={() => {
                          onOpenDraft(d.id);
                          setOpen(false);
                        }}
                        aria-current={d.id === activeDraftId ? 'true' : undefined}
                      >
                        <span className={s.topic}>{d.topic}</span>
                        <span className={s.meta}>
                          {new Date(d.at).getMonth() + 1}/
                          {String(new Date(d.at).getDate()).padStart(2, '0')}{' '}
                          {String(new Date(d.at).getHours()).padStart(2, '0')}:
                          {String(new Date(d.at).getMinutes()).padStart(2, '0')}
                          {d.platform && <span className={s.platform}>{d.platform}</span>}
                        </span>
                      </button>
                      <button
                        type="button"
                        className={s.del}
                        onClick={() => onRemoveDraft(d.id)}
                        aria-label={`删除草稿 ${d.topic}`}
                      >
                        删除
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </>
        )}
      </div>

      {profileOpen && <StyleProfilePanel onClose={() => setProfileOpen(false)} />}

      <div className={s.foot}>
        {user ? (
          <span className={s.account} aria-label="当前账号">
            {user}
          </span>
        ) : (
          <a className={s.loginLink} href="#/login">
            登录
          </a>
        )}
        <a className={s.back} href="#/">
          ← 首页
        </a>
      </div>
    </aside>
  );
}
