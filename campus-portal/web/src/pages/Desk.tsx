import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { RULES } from '../data/content';
import { buildIssueMap } from '../lib/review';
import { exportDocx } from '../lib/api';
import { sendBackToCompose } from '../lib/reviewHandoff';
import { useReview } from '../hooks/useReview';
import { useReviewRequest } from '../hooks/useReviewRequest';
import { useMediaQuery } from '../hooks/useMediaQuery';
import { MobileTabs, StatusBar } from '../components/Shell';
import { AppRail } from '../components/AppRail';
import {
  deleteDraftRemote,
  hydrateDrafts,
  loadDrafts,
  persistDrafts,
  type Draft,
} from '../lib/drafts';
import shell from '../styles/railShell.module.css';
import { SoftBackdrop } from '../components/SoftBackdrop';
import { SubmitDialog } from '../components/SubmitDialog';
import { DocumentPane } from '../components/DocumentPane';
import { IssueList } from '../components/IssueList';
import { EvidencePane } from '../components/EvidencePane';
import s from '../styles/desk.module.css';
import type { Issue } from '../types';

const NO_ISSUES: readonly Issue[] = [];

/** 把选中的校稿问题拼成一段改稿指令：逐条给出规则、行号、问题与修改建议。 */
function buildReviseInstruction(issues: readonly Issue[]): string {
  if (issues.length === 0) return '';
  const lines = issues
    .slice(0, 12)
    .map((it) => `- 第 ${it.line} 行 [${it.ruleId}] ${it.message}（建议：${it.fix}）`);
  const more = issues.length > 12 ? `\n- …另有 ${issues.length - 12} 条` : '';
  return `按校稿台发现的以下问题修改这篇稿子，保持原文结构，只改需要改的地方：\n${lines.join('\n')}${more}`;
}
const RULE_MAP = new Map(RULES.map((r) => [r.id, r]));

/** 校稿台三栏工作台：沿用首页的柔和氛围层与圆角语汇，布局仍是满屏 grid */
export default function Desk() {
  const { phase, sourceKind, displayName, draft, content, draftId, submit, submitFile, retry } =
    useReviewRequest();
  const issues = phase.kind === 'ready' ? phase.result.issues : NO_ISSUES;
  const issueMap = useMemo(() => buildIssueMap(issues), [issues]);
  const { state, counts, visible, selected, dispatch, select, step } = useReview(issues);

  const wide = useMediaQuery('(min-width: 1181px)');
  const compact = useMediaQuery('(max-width: 900px)');

  const [tab, setTab] = useState<'doc' | 'issues' | 'evidence'>('doc');
  const [pasteOpen, setPasteOpen] = useState(false);
  const [exportLabel, setExportLabel] = useState('导出 docx');
  const [drafts, setDrafts] = useState<Draft[]>(loadDrafts);
  const exportTimer = useRef<number | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    const sync = () => setDrafts(loadDrafts());
    window.addEventListener('campus:drafts-changed', sync);
    void hydrateDrafts();
    return () => window.removeEventListener('campus:drafts-changed', sync);
  }, []);

  // 一次性入场：动画跑完就摘掉标记，元素回落到默认可见样式
  useEffect(() => {
    const t = window.setTimeout(() => document.documentElement.classList.remove('motion-run'), 900);
    return () => window.clearTimeout(t);
  }, []);

  useEffect(
    () => () => {
      if (exportTimer.current !== null) window.clearTimeout(exportTimer.current);
    },
    [],
  );

  // 勾选的问题：勾上后「回写改稿」把它们拼成改稿指令带回调文章页
  const [picked, setPicked] = useState<ReadonlySet<string>>(new Set());
  const togglePick = useCallback((key: string) => {
    setPicked((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);

  /** 回写改稿：把选中的问题拼成指令，连同当前稿子带回调文章页，让它直接生成新版本。
   *  没有选中问题时，默认取当前「待处理」的问题（排除已忽略的）。 */
  const backToCompose = () => {
    const pickedIssues = issues.filter((it) => picked.has(it.key));
    const source = pickedIssues.length > 0 ? pickedIssues : visible.length > 0 ? visible : issues;
    const instruction = buildReviseInstruction(source);
    if (!instruction) return;
    sendBackToCompose({
      text: content,
      instruction,
      draftId,
      name: displayName,
    });
  };

  const goStep = useCallback(
    (dir: 1 | -1) => {
      step(dir);
      if (compact) setTab('issues');
    },
    [step, compact],
  );

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement | null;
      if (el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.isContentEditable))
        return;

      if (e.key === 'Escape') {
        select(null);
        return;
      }
      const down = e.key === 'j' || e.key === 'ArrowDown';
      const up = e.key === 'k' || e.key === 'ArrowUp';
      if (!down && !up) return;
      e.preventDefault();
      goStep(down ? 1 : -1);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [goStep, select]);

  /** 导出 docx：把当前稿件文本交给后端生成 Word 文件并下载（不再导出批注报告）。 */
  const onExport = async () => {
    setExportLabel('导出中…');
    try {
      const blob = await exportDocx(content, displayName.replace(/\.[^.]+$/, '') || '稿件');
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${displayName.replace(/\.[^.]+$/, '') || '稿件'}.docx`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      setExportLabel('已导出 docx');
    } catch {
      setExportLabel('导出失败');
    }
    if (exportTimer.current !== null) window.clearTimeout(exportTimer.current);
    exportTimer.current = window.setTimeout(() => setExportLabel('导出 docx'), 1800);
  };

  const onPickFile = () => fileRef.current?.click();

  const onRerun = () => {
    dispatch({ type: 'reset' });
    setExportLabel('导出 docx');
    retry();
  };

  const rule = selected ? (RULE_MAP.get(selected.ruleId) ?? null) : null;
  const focusLine = selected?.line ?? null;

  // 基类始终带上：display:grid / gap / padding / min-height 都写在 .workspace，
  // 两个断点类只覆盖列数。早先三元选一会让中等宽度与窄屏丢掉 grid。
  const wsClass = `${s.workspace} ${
    compact ? s.workspaceCompact : wide ? '' : s.workspaceNoEvidence
  }`;

  const docPane = (
    <DocumentPane
      draft={draft}
      issueMap={issueMap}
      showMarks={state.showMarks}
      selectedKey={state.selectedKey}
      focusLine={focusLine}
      scrollToken={state.scrollToken}
      onPickMark={(key) => select(key, true)}
      onToggleMarks={(on) => dispatch({ type: 'marks', on })}
    />
  );

  const issuePane = (
    <IssueList
      issues={visible}
      counts={counts}
      filter={state.filter}
      selectedKey={state.selectedKey}
      onFilter={(f) => dispatch({ type: 'filter', filter: f })}
      onSelect={(key) => {
        select(key, true);
        if (compact) setTab('doc');
      }}
      onDismiss={(key) => dispatch({ type: 'toggle', key })}
      picked={picked}
      onTogglePick={togglePick}
    />
  );

  const evidencePane = <EvidencePane issue={selected} rule={rule} />;

  return (
    <div className={shell.shell}>
      <AppRail
        active="desk"
        drafts={drafts.map((d) => ({
          id: d.id,
          topic: d.topic,
          at: d.at,
          platform: d.result.platform?.id === 'xhs' ? '小红书' : '公众号',
        }))}
        onOpenDraft={(id) => {
          window.location.hash = `#/compose?draft=${encodeURIComponent(id)}`;
        }}
        onRemoveDraft={(id) => {
          setDrafts(persistDrafts(loadDrafts().filter((d) => d.id !== id)));
          void deleteDraftRemote(id);
        }}
      />
      <div className={shell.editor}>
        <div className={`${s.app} ${compact ? s.appCompact : ''}`}>
          <SoftBackdrop />
          <input
            ref={fileRef}
            type="file"
            className={s.fileInput}
            accept=".docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            aria-label="上传 docx 文件"
            onChange={(e) => {
              const file = e.target.files?.[0];
              if (file) {
                dispatch({ type: 'reset' });
                setExportLabel('导出 docx');
                submitFile(file);
              }
              // 允许再次选同一份文件
              e.target.value = '';
            }}
          />

          {phase.kind === 'loading' ? (
            <div className={s.notice} role="status">
              {sourceKind === 'file' ? '正在提取 docx 正文并校验…' : '正在调用校验接口…'}
            </div>
          ) : null}
          {phase.kind === 'error' ? (
            <div className={`${s.notice} ${s.noticeErr}`} role="alert">
              校验接口不可用：{phase.message}
              <button type="button" onClick={retry}>
                重试
              </button>
            </div>
          ) : null}

          {/* 校稿台工具条：原顶栏的操作按钮收进来，去掉返回首页/账号（这些在侧栏） */}
          <div className={s.toolbar}>
            <div className={s.docChip}>
              <span className={s.ftype}>DOC</span>
              <b>{displayName}</b>
              <span>待审</span>
            </div>
            <div className={s.toolbarSpacer} />
            <button className={s.btn} onClick={() => setPasteOpen(true)} type="button">
              粘贴稿件
            </button>
            <button className={s.btn} onClick={onPickFile} type="button">
              上传 docx
            </button>
            <button className={s.btn} onClick={onRerun} type="button">
              重新校验
            </button>
            <button
              className={s.btn}
              onClick={backToCompose}
              type="button"
              title="把选中的问题带回写文章页，让模型按这些问题改一版"
            >
              回写改稿{picked.size > 0 ? ` · ${picked.size}` : ''}
            </button>
            <button
              className={`${s.btn} ${s.btnPrimary}`}
              onClick={() => void onExport()}
              type="button"
            >
              {exportLabel}
            </button>
          </div>

          <div className={wsClass}>
            {compact ? (
              <>
                {tab === 'doc' && docPane}
                {tab === 'issues' && issuePane}
                {tab === 'evidence' && evidencePane}
              </>
            ) : (
              <>
                {docPane}
                {issuePane}
                {wide ? evidencePane : null}
              </>
            )}
          </div>

          {compact ? (
            <MobileTabs tab={tab} onChange={setTab} counts={counts} />
          ) : (
            <StatusBar
              counts={counts}
              rulesInEffect={phase.kind === 'ready' ? phase.result.ruleCount : 0}
              durationMs={phase.kind === 'ready' ? phase.result.durationMs : 0}
            />
          )}

          {/* 中等宽度：依据收成底部抽屉，选中问题即展开 */}
          {!wide && !compact ? (
            <div
              className={`${s.sheetWrap} ${selected ? s.sheetWrapOpen : ''}`}
              aria-hidden={!selected}
            >
              <div className={s.sheetHandle}>
                <span className={s.grab} />
                <span>判定依据</span>
                {rule ? (
                  <span style={{ color: 'var(--ink-2)' }}>
                    · {rule.id} {rule.name}
                  </span>
                ) : null}
                <button type="button" onClick={() => select(null)}>
                  收起
                </button>
              </div>
              <EvidencePane issue={selected} rule={rule} headless />
            </div>
          ) : null}

          {pasteOpen ? (
            <SubmitDialog
              onClose={() => setPasteOpen(false)}
              onSubmit={(text) => {
                dispatch({ type: 'reset' });
                submit(text);
                setPasteOpen(false);
              }}
            />
          ) : null}
        </div>
      </div>
    </div>
  );
}
