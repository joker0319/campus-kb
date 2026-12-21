import { useEffect, useRef, useState } from 'react';
import ComposeChat from './ComposeChat';
import { AppRail } from '../components/AppRail';
import { BatchJobs } from '../components/BatchJobs';
import {
  deleteDraftRemote,
  hydrateDrafts,
  loadDrafts,
  persistDrafts,
  type Draft,
} from '../lib/drafts';
import s from '../styles/railShell.module.css';

/** 编辑器写盘后派发，侧栏监听刷新列表，不依赖轮询。 */
export const DRAFTS_CHANGED = 'campus:drafts-changed';
/** 侧栏点击草稿后派发，编辑器监听载入。 */
export const DRAFT_OPEN = 'campus:open-draft';

/**
 * 写文章页外壳：右侧常驻浅色草稿栏，把草稿列表从编辑器里拆出来。
 * 编辑器每次写/删草稿都派发 DRAFTS_CHANGED，侧栏随之刷新。
 */
export default function ComposeWrapped() {
  const [drafts, setDrafts] = useState<Draft[]>(loadDrafts);
  const [activeId, setActiveId] = useState<string | undefined>(undefined);
  const [batchOpen, setBatchOpen] = useState(false);

  useEffect(() => {
    const sync = () => setDrafts(loadDrafts());
    const onActive = (e: Event) => {
      const id = (e as CustomEvent<{ id?: string }>).detail?.id;
      if (id) setActiveId(id);
    };
    window.addEventListener(DRAFTS_CHANGED, sync);
    window.addEventListener('campus:active-draft', onActive);
    // 首屏先用本地快照，再拉后端覆盖（换设备 / 清缓存后草稿能回来）
    void hydrateDrafts();
    return () => {
      window.removeEventListener(DRAFTS_CHANGED, sync);
      window.removeEventListener('campus:active-draft', onActive);
    };
  }, []);

  // 从助手页带着 ?draft=<id> 跳来时，自动打开那一篇（只触发一次）
  const openedFromQuery = useRef(false);
  useEffect(() => {
    if (openedFromQuery.current) return;
    openedFromQuery.current = true;
    const query = window.location.hash.split('?')[1] ?? '';
    const draftId = new URLSearchParams(query).get('draft');
    if (!draftId) return;
    const d = loadDrafts().find((x) => x.id === draftId);
    if (!d) return;
    window.setTimeout(() => {
      window.dispatchEvent(new CustomEvent(DRAFT_OPEN, { detail: d }));
    }, 0);
  }, []);

  const openDraft = (d: Draft) => {
    setActiveId(d.id);
    window.dispatchEvent(new CustomEvent(DRAFT_OPEN, { detail: d }));
  };

  const newArticle = () => {
    setActiveId(undefined);
    window.dispatchEvent(new Event('campus:new-article'));
  };

  const removeDraft = (id: string) => {
    const next = persistDrafts(loadDrafts().filter((d) => d.id !== id));
    void deleteDraftRemote(id);
    setDrafts(next);
    if (activeId === id) setActiveId(undefined);
  };

  return (
    <div className={s.shell}>
      <AppRail
        active="compose"
        drafts={drafts.map((d) => ({
          id: d.id,
          topic: d.topic,
          at: d.at,
          platform: d.result.platform?.id === 'xhs' ? '小红书' : '公众号',
        }))}
        activeDraftId={activeId}
        onOpenDraft={(id) => {
          const d = drafts.find((x) => x.id === id);
          if (d) openDraft(d);
        }}
        onRemoveDraft={removeDraft}
        onNew={newArticle}
        onBatch={() => setBatchOpen(true)}
      />
      <div className={s.editor}>
        <ComposeChat />
      </div>
      {batchOpen && <BatchJobs onClose={() => setBatchOpen(false)} />}
    </div>
  );
}
