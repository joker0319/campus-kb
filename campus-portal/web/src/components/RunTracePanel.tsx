import { useState } from 'react';
import styles from '../styles/runTrace.module.css';
import type { PipelineBoard, TraceRunDetail, TraceStep } from '../lib/api';

/**
 * 运行轨迹面板：展开显示一次成稿的步骤（耗时/摘要）与黑板任务状态。
 * 数据来源：成稿 done 的 pipeline.board（即时快照），或按 runId 调 /api/traces/{runId} 拉完整记录。
 */
export function RunTracePanel({
  runId,
  board,
  steps,
  onLoadDetail,
  variant = 'head',
}: {
  runId?: string;
  /** 来自 done.pipeline.board 的黑板快照（可能没有） */
  board?: PipelineBoard | null;
  /** 来自 SSE 的步骤事件（兜底，不含耗时） */
  steps?: readonly TraceStep[];
  /** 有 runId 时按需拉完整 trace（含每步耗时） */
  onLoadDetail?: (runId: string) => Promise<TraceRunDetail>;
  /** head：放在 replyHead 右侧的小入口；默认即是 */
  variant?: 'head' | 'block';
}) {
  const [open, setOpen] = useState(false);
  const [detail, setDetail] = useState<TraceRunDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const toggle = async () => {
    const next = !open;
    setOpen(next);
    if (!next || detail || !runId || !onLoadDetail) return;
    setLoading(true);
    setError('');
    try {
      setDetail(await onLoadDetail(runId));
    } catch (e) {
      setError(e instanceof Error ? e.message : '加载运行轨迹失败');
    } finally {
      setLoading(false);
    }
  };

  const tasks = board?.tasks ?? detail?.board?.tasks ?? [];
  const events = board?.events ?? detail?.board?.events ?? [];
  const stepsShown: readonly TraceStep[] = detail?.steps?.length ? detail.steps : (steps ?? []);

  return (
    <div className={`${styles.wrap} ${variant === 'head' ? styles.wrapHead : ''}`}>
      <button
        type="button"
        className={styles.toggle}
        onClick={() => void toggle()}
        aria-expanded={open}
        title="查看这次成稿的运行轨迹"
      >
        轨迹
        <span className={styles.chevron} aria-hidden="true">
          {open ? '▴' : '▾'}
        </span>
      </button>

      {open && (
        <div className={styles.panel} role="region" aria-label="运行轨迹">
          {loading && <p className={styles.muted}>正在加载运行轨迹…</p>}
          {error && (
            <p className={styles.error} role="alert">
              {error}
            </p>
          )}

          {stepsShown.length > 0 && (
            <section className={styles.block}>
              <h4 className={styles.heading}>步骤</h4>
              <ol className={styles.steps}>
                {stepsShown.map((s, i) => (
                  <li key={`${s.id}-${i}`} className={styles.step}>
                    <span className={styles.stepLabel}>{s.label || s.id}</span>
                    {typeof s.ms === 'number' && (
                      <span className={styles.ms}>
                        {s.ms >= 1000 ? `${(s.ms / 1000).toFixed(1)}s` : `${s.ms}ms`}
                      </span>
                    )}
                    {s.detail && <span className={styles.stepDetail}>{s.detail}</span>}
                  </li>
                ))}
              </ol>
            </section>
          )}

          {tasks.length > 0 && (
            <section className={styles.block}>
              <h4 className={styles.heading}>黑板任务</h4>
              <ul className={styles.tasks}>
                {tasks.map((t) => (
                  <li key={t.id} className={styles.task}>
                    <span className={`${styles.badge} ${statusClass(t.status, styles)}`}>
                      {statusLabel(t.status)}
                    </span>
                    <span className={styles.taskLabel}>{t.label || t.id}</span>
                    {t.by && <span className={styles.by}>{t.by}</span>}
                    {t.detail && <span className={styles.taskDetail}>{t.detail}</span>}
                  </li>
                ))}
              </ul>
            </section>
          )}

          {events.length > 0 && (
            <section className={styles.block}>
              <h4 className={styles.heading}>黑板事件</h4>
              <ul className={styles.events}>
                {events.map((e, i) => (
                  <li key={i} className={styles.event}>
                    <span className={styles.eventType}>{eventLabel(e.type)}</span>
                    {e.taskId && <span className={styles.eventTask}>#{e.taskId}</span>}
                    <span className={styles.eventActor}>{e.actor}</span>
                    <span className={styles.eventAt}>+{e.at}ms</span>
                    {e.message && <span className={styles.eventMsg}>{e.message}</span>}
                  </li>
                ))}
              </ul>
            </section>
          )}

          {stepsShown.length === 0 && tasks.length === 0 && !loading && !error && (
            <p className={styles.muted}>本次运行暂无轨迹记录</p>
          )}
        </div>
      )}
    </div>
  );
}

function statusLabel(status: string): string {
  switch (status) {
    case 'done':
      return '完成';
    case 'running':
      return '进行中';
    case 'skipped':
      return '跳过';
    case 'failed':
      return '失败';
    default:
      return status || '待办';
  }
}

function statusClass(status: string, s: Record<string, string>): string {
  if (status === 'done') return s.done ?? '';
  if (status === 'skipped') return s.skipped ?? '';
  if (status === 'failed') return s.failed ?? '';
  if (status === 'running') return s.running ?? '';
  return s.pending ?? '';
}

function eventLabel(type: string): string {
  switch (type) {
    case 'task_claimed':
      return '认领';
    case 'task_done':
      return '完成';
    case 'task_failed':
      return '失败';
    case 'artifact_written':
      return '产物';
    case 'turn_started':
      return '开始';
    default:
      return type;
  }
}
