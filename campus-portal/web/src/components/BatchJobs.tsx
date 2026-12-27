import { useCallback, useEffect, useState } from 'react';
import s from '../styles/batchJobs.module.css';
import { createJob, getJob, listJobs, type JobDetail, type JobSummary } from '../lib/api';

/**
 * 批量成稿：一行一个选题，提交后后台排队逐条成稿。
 * 轮询 /api/jobs/{id} 展示每条状态（待办/进行中/完成/失败）；完成后可单条查看。
 */
export function BatchJobs({ onClose }: { onClose: () => void }) {
  const [text, setText] = useState('');
  const [job, setJob] = useState<JobDetail | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [history, setHistory] = useState<readonly JobSummary[] | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);

  const topics = text
    .split('\n')
    .map((l) => l.trim())
    .filter(Boolean);

  const submit = async () => {
    if (topics.length === 0 || topics.length > 10) return;
    setSubmitting(true);
    setError('');
    try {
      const created = await createJob(topics);
      setJob(created);
    } catch (e) {
      setError(e instanceof Error ? e.message : '提交失败');
    } finally {
      setSubmitting(false);
    }
  };

  const loadHistory = async () => {
    setHistoryOpen(true);
    if (history) return;
    try {
      const res = await listJobs(20);
      setHistory(res.items);
    } catch {
      setHistory([]);
    }
  };

  const poll = useCallback(async (id: string) => {
    try {
      const next = await getJob(id);
      setJob(next);
      return next;
    } catch {
      return null;
    }
  }, []);

  // 有进行中的任务时每 2s 轮询一次
  useEffect(() => {
    if (!job || job.status === 'done') return;
    const timer = window.setInterval(() => {
      void poll(job.id);
    }, 2000);
    return () => window.clearInterval(timer);
  }, [job, poll]);

  const running = job && job.status !== 'done';
  const doneCount = job?.items.filter((i) => i.status === 'done').length ?? 0;
  const failedCount = job?.items.filter((i) => i.status === 'failed' || i.status === 'dead').length ?? 0;

  return (
    <div className={s.backdrop} onClick={onClose} role="presentation">
      <div
        className={s.dialog}
        role="dialog"
        aria-label="批量成稿"
        onClick={(e) => e.stopPropagation()}
      >
        <div className={s.head}>
          <span className={s.title}>批量成稿</span>
          <button
            type="button"
            className={s.historyBtn}
            onClick={() => void loadHistory()}
            aria-expanded={historyOpen}
          >
            {historyOpen ? '返回提交' : '历史任务'}
          </button>
          <button type="button" className={s.close} onClick={onClose} aria-label="关闭批量成稿">
            ✕
          </button>
        </div>

        {historyOpen ? (
          <>
            <p className={s.hint}>最近的批量任务（点开查看每条状态）。</p>
            {!history ? (
              <p className={s.hint}>加载中…</p>
            ) : history.length === 0 ? (
              <p className={s.hint}>暂无历史任务</p>
            ) : (
              <ul className={s.list}>
                {history.map((j) => (
                  <li key={j.id} className={s.item}>
                    <span className={s.historyId}>{j.id}</span>
                    <span className={s.topic}>
                      {j.topics} 条 · {j.counts.done ?? 0} 完成
                      {(j.counts.failed ?? 0) + (j.counts.dead ?? 0) ? ` / ${(j.counts.failed ?? 0) + (j.counts.dead ?? 0)} 失败` : ''}
                    </span>
                    <button
                      type="button"
                      className={s.linkBtn}
                      onClick={() => {
                        setHistoryOpen(false);
                        void getJob(j.id)
                          .then(setJob)
                          .catch(() => setError('任务已过期或不存在'));
                      }}
                    >
                      查看
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </>
        ) : !job ? (
          <>
            <p className={s.hint}>一行一个选题（最多 10 条），后台逐条排队成稿。</p>
            <textarea
              className={s.input}
              value={text}
              onChange={(e) => setText(e.target.value)}
              placeholder={'写一篇科研进展推文\n写一篇校园开放日的小红书笔记\n写一篇新生报到指引'}
              aria-label="批量选题输入框"
              rows={6}
            />
            <div className={s.foot}>
              <span className={s.count}>{topics.length} 条选题</span>
              <span className={s.spacer} />
              <button
                type="button"
                className={s.primary}
                onClick={() => void submit()}
                disabled={submitting || topics.length === 0 || topics.length > 10}
              >
                {submitting ? '提交中…' : '开始批量成稿'}
              </button>
            </div>
            {error && (
              <p className={s.error} role="alert">
                {error}
              </p>
            )}
          </>
        ) : (
          <>
            <p className={s.hint}>
              {running
                ? `处理中… 已完成 ${doneCount}/${job.items.length}${failedCount ? `（失败 ${failedCount}）` : ''}`
                : `全部完成：成功 ${doneCount} 条${failedCount ? `，失败 ${failedCount} 条` : ''}`}
            </p>
            <ul className={s.list}>
              {job.items.map((it, i) => (
                <li key={i} className={s.item}>
                  <span className={`${s.badge} ${s[it.status] ?? (it.status === 'dead' ? s.failed : '')}`}>
                    {it.status === 'done'
                      ? '完成'
                      : it.status === 'dead'
                        ? '死信'
                      : it.status === 'failed'
                        ? '失败'
                        : it.status === 'running'
                          ? '进行中'
                          : '待办'}
                  </span>
                  <span className={s.topic}>{it.title || it.topic}</span>
                  {it.status === 'done' && it.draftId && (
                    <a
                      className={s.openDraft}
                      href={`#/compose?draft=${encodeURIComponent(it.draftId)}`}
                    >
                      打开草稿 →
                    </a>
                  )}
                  {it.error && <span className={s.itemError}>{it.error}</span>}
                </li>
              ))}
            </ul>
            <div className={s.foot}>
              <span className={s.spacer} />
              <button
                type="button"
                className={s.secondary}
                onClick={() => {
                  setJob(null);
                  setText('');
                  setError('');
                }}
              >
                再提交一批
              </button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
