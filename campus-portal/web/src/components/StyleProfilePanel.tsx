import { useCallback, useEffect, useState } from 'react';
import {
  approveStyleProfile,
  fetchStyleProfiles,
  rejectStyleProfile,
  type StyleProfileList,
  type StyleProfilePlatform,
  type StyleProfilePlatformId,
  type StyleProfileStats,
} from '../lib/api';
import s from '../styles/styleProfile.module.css';

const PLATFORMS: readonly { id: StyleProfilePlatformId; name: string }[] = [
  { id: 'wechat', name: '公众号' },
  { id: 'xhs', name: '小红书' },
];

const pct = (n: number | undefined) => `${Math.round((n ?? 0) * 100)}%`;

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className={s.stat}>
      <span className={s.statLabel}>{label}</span>
      <span className={s.statValue}>{value}</span>
    </div>
  );
}

function Stats({ stats }: { stats: StyleProfileStats | undefined }) {
  if (!stats) return null;
  const chars = stats.chars;
  const title = stats.title;
  const sentences = stats.sentences;
  const findings = stats.ruleFindings;
  return (
    <div className={s.stats}>
      {chars && (
        <>
          <Stat label="正文汉字中位" value={`${chars.median} 字`} />
          <Stat label="P25 – P75" value={`${chars.p25} – ${chars.p75}`} />
        </>
      )}
      {title?.length && <Stat label="标题中位" value={`${title.length.median} 字`} />}
      {title && <Stat label="标题带「！」" value={pct(title.withExclamation)} />}
      {title && <Stat label="标题带数字" value={pct(title.withNumber)} />}
      {sentences && <Stat label="平均句长" value={`${sentences.avgLength} 字`} />}
      {sentences && <Stat label="长句（>40 字）" value={pct(sentences.longRatio)} />}
      {stats.sourceLineRate !== undefined && <Stat label="文末「来源：」" value={pct(stats.sourceLineRate)} />}
      {findings && <Stat label="规范命中/篇" value={`${findings.perArticle} 条`} />}
      {stats.sampleSize !== undefined && <Stat label="统计样本" value={`${stats.sampleSize} 篇`} />}
    </div>
  );
}

/**
 * 账号风格校准面板：展示从往期推文统计出的账号约定，以及模型总结的文风（persona）。
 * pending 的文风必须由人确认（确认后才会注入提示词），也可以驳回。
 */
export function StyleProfilePanel({ onClose }: { onClose: () => void }) {
  const [platform, setPlatform] = useState<StyleProfilePlatformId>('wechat');
  const [data, setData] = useState<StyleProfileList | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');

  const load = useCallback(async () => {
    try {
      const res = await fetchStyleProfiles();
      setData(res);
      setError('');
    } catch (e) {
      setError(e instanceof Error ? e.message : '画像读取失败');
    }
  }, []);

  // 首屏加载：用 setTimeout 0 发起，避免在 effect 同步阶段直接 setState（lint 规则）
  useEffect(() => {
    const t = window.setTimeout(() => {
      void load();
    }, 0);
    return () => window.clearTimeout(t);
  }, [load]);

  // Esc 关闭
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  const profile: StyleProfilePlatform | undefined = data?.platforms?.[platform];

  const act = async (kind: 'approve' | 'reject') => {
    setBusy(true);
    setNotice('');
    setError('');
    try {
      if (kind === 'approve') await approveStyleProfile(platform);
      else await rejectStyleProfile(platform);
      await load();
      setNotice(kind === 'approve' ? '已确认生效，文风已注入提示词。' : '已驳回并清空文风。');
    } catch (e) {
      setError(e instanceof Error ? e.message : '操作失败');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className={s.backdrop} onClick={onClose} role="presentation">
      <div
        className={s.dialog}
        role="dialog"
        aria-label="账号风格校准"
        onClick={(e) => e.stopPropagation()}
      >
        <div className={s.head}>
          <span className={s.title}>账号风格校准</span>
          <span className={s.sub}>来自往期推文的统计约定</span>
          <button type="button" className={s.close} onClick={onClose} aria-label="关闭账号风格校准">
            ✕
          </button>
        </div>

        <div className={s.tabs} role="tablist" aria-label="平台">
          {PLATFORMS.map((p) => (
            <button
              key={p.id}
              type="button"
              role="tab"
              aria-selected={platform === p.id}
              className={`${s.tab} ${platform === p.id ? s.tabOn : ''}`}
              onClick={() => {
                setPlatform(p.id);
                setNotice('');
                setError('');
              }}
            >
              {p.name}
              {data?.platforms?.[p.id]?.status === 'pending' && <span className={s.dot} aria-label="待确认" />}
            </button>
          ))}
        </div>

        {error && <p className={s.error}>{error}</p>}
        {!data && !error && <p className={s.hint}>加载中…</p>}

        {profile && (
          <>
            {profile.label && (
              <div className={s.metaRow}>
                <span className={s.label}>{profile.label}</span>
                {profile.statsAt && <span className={s.hint}>统计于 {profile.statsAt}</span>}
              </div>
            )}

            <h4 className={s.sectionTitle}>统计约定</h4>
            <Stats stats={profile.stats} />

            <h4 className={s.sectionTitle}>
              文风（persona）
              <span
                className={`${s.badge} ${
                  profile.status === 'pending' ? s.badgePending : s.badgeActive
                }`}
              >
                {profile.status === 'pending' ? '待确认' : profile.status === 'active' ? '已生效' : '未设置'}
              </span>
            </h4>
            {profile.persona ? (
              <p className={s.persona} data-testid="persona-text">
                {profile.persona}
              </p>
            ) : (
              <p className={s.hint}>
                还没有文风。运行 <code>python -m tools.derive_style_profile --ai</code> 生成候选（待确认）。
              </p>
            )}

            {profile.status === 'pending' && (
              <div className={s.actions}>
                <button
                  type="button"
                  className={s.primary}
                  disabled={busy}
                  onClick={() => void act('approve')}
                >
                  确认生效
                </button>
                <button
                  type="button"
                  className={s.secondary}
                  disabled={busy}
                  onClick={() => void act('reject')}
                >
                  驳回并清空
                </button>
              </div>
            )}
            {notice && (
              <p className={s.notice} role="status">
                {notice}
              </p>
            )}
          </>
        )}

        <p className={s.footnote}>
          统计约定直接注入成稿/改稿提示词；文风（persona）只有「已生效」才会注入。
        </p>
      </div>
    </div>
  );
}
