import { ComposeReply } from './ComposeReply';
import { stepToComposeResult } from '../lib/composeReply';
import type { CollabEvent, MultiAgentResult } from '../lib/api';
import s from '../styles/assistant.module.css';

const STATUS_LABEL: Record<string, string> = {
  pending: '待接单',
  running: '执行中',
  done: '完成',
  failed: '失败',
  skipped: '跳过',
  cancelled: '取消',
};

function draftToCompose(draft: Record<string, unknown>): Record<string, unknown> {
  const citations = (draft.citations ?? {}) as { paragraphCount?: number; mode?: string };
  const sources = Array.isArray(draft.sources) ? draft.sources : [];
  return {
    ...draft,
    kind: 'draft',
    sourceCount: sources.length,
    paragraphCount: citations.paragraphCount ?? 0,
    mode: citations.mode,
  };
}

/** 多 Agent 协作面板：实时事件流（运行中）或共享任务板 + 验收结论（完成后）。 */
export function CollabPanel({
  events = [],
  result,
  pending = false,
}: {
  readonly events?: readonly CollabEvent[];
  readonly result?: MultiAgentResult;
  readonly pending?: boolean;
}) {
  if (pending) {
    const recent = events.slice(-6);
    return (
      <div className={s.collab}>
        <div className={s.collabHead}>
          <span className={s.collabTitle}>共享任务板</span>
          <span className={s.collabMeta}>事件驱动 · 协调器调度中</span>
        </div>
        {recent.length === 0 ? (
          <p className={s.collabEmpty}>协调器正在发布任务…</p>
        ) : (
          <ul className={s.collabFeed}>
            {recent.map((event, i) => (
              <li key={`${event.seq ?? i}`} className={s.collabFeedItem}>
                <span className={s.collabActor}>{event.role || event.actor || '协调器'}</span>
                <span className={s.collabMsg}>{event.message || event.type}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
    );
  }
  if (!result) return null;

  const tasks = result.board?.tasks ?? [];
  const acceptance = result.acceptance;
  const draft = result.draft;
  return (
    <div className={s.collab}>
      <div className={s.collabHead}>
        <span className={s.collabTitle}>多 Agent 协作任务板</span>
        <span className={s.collabMeta}>
          {result.rounds ?? result.board?.rounds ?? 0} 轮 · 预算 {result.budget?.used ?? 0}/
          {result.budget?.limit ?? 0} · 意图 {result.intent?.label ?? result.intent?.kind ?? '—'}
        </span>
      </div>

      <div className={acceptance?.accepted ? s.collabAccepted : s.collabRejected}>
        <strong>{acceptance?.accepted ? '最终采纳：通过' : '最终采纳：未通过'}</strong>
        {acceptance?.reasons && acceptance.reasons.length > 0 ? (
          <span className={s.collabReasons}>{acceptance.reasons.join('；')}</span>
        ) : null}
        {acceptance?.checks && acceptance.checks.length > 0 ? (
          <span className={s.collabChecks}>
            {acceptance.checks.map((c) => `${c.name}${c.ok ? ' ✓' : ' ✗'}`).join(' · ')}
          </span>
        ) : null}
      </div>

      <ol className={s.collabTasks}>
        {tasks.map((task) => (
          <li key={task.id} className={s.collabTask} data-status={task.status}>
            <div className={s.collabTaskHead}>
              <span className={s.collabRole}>{task.role || '协调器'}</span>
              <span className={s.collabTaskTitle}>{task.title}</span>
              <span className={s.collabStatus}>{STATUS_LABEL[task.status] ?? task.status}</span>
            </div>
            {task.summary || task.error || task.detail ? (
              <p className={s.collabTaskSummary}>{task.summary || task.error || task.detail}</p>
            ) : null}
          </li>
        ))}
      </ol>

      {draft ? (
        <div className={s.collabDraft}>
          <ComposeReply
            result={stepToComposeResult(draftToCompose(draft), false)}
            platformId={(draft.platform as { id?: string } | undefined)?.id}
          />
        </div>
      ) : null}
    </div>
  );
}
