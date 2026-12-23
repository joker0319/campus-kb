import { useEffect, useState, type FormEvent, type ReactNode } from 'react';
import { SoftBackdrop } from '../components/SoftBackdrop';
import { AppRail } from '../components/AppRail';
import { postSkillNews, postSkillPlan, postSkillSpeech, type SkillResult } from '../lib/api';
import {
  deleteDraftRemote,
  hydrateDrafts,
  loadDrafts,
  persistDrafts,
  type Draft,
} from '../lib/drafts';
import shell from '../styles/railShell.module.css';
import s from '../styles/skills.module.css';

type Tab = 'plan' | 'news' | 'speech';

const TABS: readonly { id: Tab; label: string; sub: string }[] = [
  { id: 'plan', label: '内容策划', sub: '按节点出选题清单' },
  { id: 'news', label: '新闻稿', sub: '谁在何时做了什么' },
  { id: 'speech', label: '校长致辞', sub: '按活动写致辞稿' },
];

const PLAN_NODES = ['开学', '毕业', '招生', '科研', '活动', '节日', '校庆', '五一', '十一', '圣诞'];
const OCCASIONS = [
  '开学典礼',
  '毕业典礼',
  '签约仪式',
  '揭牌仪式',
  '论坛',
  '校庆',
  '教师节',
  '迎新',
];

function initialTab(): Tab {
  const query = window.location.hash.split('?')[1] ?? '';
  const value = new URLSearchParams(query).get('tab');
  return value === 'news' || value === 'speech' ? value : 'plan';
}

function errorText(err: unknown, fallback: string): string {
  return err instanceof Error ? err.message : fallback;
}

function inline(text: string): ReactNode {
  return text
    .split(/(\*\*[^*]+\*\*)/g)
    .map((part, i) =>
      part.startsWith('**') && part.endsWith('**') ? (
        <strong key={i}>{part.slice(2, -2)}</strong>
      ) : (
        part
      ),
    );
}

/** 轻量展示模型返回的 Markdown（标题 / 列表 / 段落），不引第三方解析器。 */
function MarkdownView({ text }: { text: string }) {
  return (
    <div className={s.md}>
      {text.split('\n').map((raw, i) => {
        const line = raw.trim();
        if (!line) return null;
        if (line.startsWith('# '))
          return (
            <h2 key={i} className={s.mdTitle}>
              {inline(line.slice(2))}
            </h2>
          );
        if (line.startsWith('## '))
          return (
            <h3 key={i} className={s.mdH2}>
              {inline(line.slice(3))}
            </h3>
          );
        if (line.startsWith('### '))
          return (
            <h4 key={i} className={s.mdH3}>
              {inline(line.slice(4))}
            </h4>
          );
        if (line.startsWith('- '))
          return (
            <p key={i} className={s.mdLi}>
              • {inline(line.slice(2))}
            </p>
          );
        if (line.startsWith('---')) return null;
        return (
          <p key={i} className={s.mdP}>
            {inline(line)}
          </p>
        );
      })}
    </div>
  );
}

function Field({
  id,
  label,
  hint,
  children,
}: {
  id: string;
  label: string;
  hint?: string;
  children: ReactNode;
}) {
  return (
    <div className={s.field}>
      <label className={s.label} htmlFor={id}>
        {label}
        {hint ? <span className={s.hint}>{hint}</span> : null}
      </label>
      {children}
    </div>
  );
}

/** 策划工具：内容策划 / 新闻稿 / 校长致辞 三个 skill 的统一入口。 */
export default function Skills() {
  const [drafts, setDrafts] = useState<Draft[]>(loadDrafts);
  const [tab, setTab] = useState<Tab>(initialTab);
  const [busy, setBusy] = useState<Tab | null>(null);
  const [copied, setCopied] = useState(false);
  const [results, setResults] = useState<Partial<Record<Tab, SkillResult>>>({});
  const [errors, setErrors] = useState<Partial<Record<Tab, string>>>({});

  const [plan, setPlan] = useState({
    node: '',
    period: '',
    platform: 'wechat',
    count: '5',
    focus: '',
  });
  const [news, setNews] = useState({
    who: '',
    what: '',
    when: '',
    where: '',
    result: '',
    background: '',
    requirements: '',
  });
  // 左侧栏草稿箱：与其他工具页共用 store
  useEffect(() => {
    const sync = () => setDrafts(loadDrafts());
    window.addEventListener('campus:drafts-changed', sync);
    void hydrateDrafts();
    return () => window.removeEventListener('campus:drafts-changed', sync);
  }, []);

  const [speech, setSpeech] = useState({
    occasion: '',
    event: '',
    speaker: '校长',
    speakerName: '',
    date: '',
    place: '',
    audience: '',
    highlights: '',
    length: '',
    requirements: '',
  });

  const fail = (target: Tab, message: string) => {
    setErrors((prev) => ({ ...prev, [target]: message }));
    setResults((prev) => ({ ...prev, [target]: undefined }));
  };

  const submitPlan = async (event: FormEvent) => {
    event.preventDefault();
    if (busy) return;
    const node = plan.node.trim();
    if (!node) {
      fail('plan', '请先填写节点，如「开学」「毕业」「招生」');
      return;
    }
    setBusy('plan');
    setErrors((prev) => ({ ...prev, plan: '' }));
    try {
      const res = await postSkillPlan({
        node,
        period: plan.period.trim(),
        platform: plan.platform === 'xhs' ? 'xhs' : 'wechat',
        count: Number(plan.count) || 5,
        focus: plan.focus.trim(),
      });
      setResults((prev) => ({ ...prev, plan: res }));
    } catch (err) {
      fail('plan', errorText(err, '内容策划生成失败，请稍后重试'));
    } finally {
      setBusy(null);
    }
  };

  const submitNews = async (event: FormEvent) => {
    event.preventDefault();
    if (busy) return;
    const who = news.who.trim();
    const what = news.what.trim();
    if (!who || !what) {
      fail('news', '请填写「人物/主体」和「做了什么」');
      return;
    }
    setBusy('news');
    setErrors((prev) => ({ ...prev, news: '' }));
    try {
      const res = await postSkillNews({
        who,
        what,
        when: news.when.trim(),
        where: news.where.trim(),
        result: news.result.trim(),
        background: news.background.trim(),
        requirements: news.requirements.trim(),
        platform: 'wechat',
      });
      setResults((prev) => ({ ...prev, news: res }));
    } catch (err) {
      fail('news', errorText(err, '新闻稿生成失败，请稍后重试'));
    } finally {
      setBusy(null);
    }
  };

  const submitSpeech = async (event: FormEvent) => {
    event.preventDefault();
    if (busy) return;
    const occasion = speech.occasion.trim();
    if (!occasion) {
      fail('speech', '请先填写场合，如「开学典礼」「毕业典礼」「签约仪式」');
      return;
    }
    setBusy('speech');
    setErrors((prev) => ({ ...prev, speech: '' }));
    try {
      const res = await postSkillSpeech({
        occasion,
        event: speech.event.trim(),
        speaker: speech.speaker.trim() || '校长',
        speakerName: speech.speakerName.trim(),
        date: speech.date.trim(),
        place: speech.place.trim(),
        audience: speech.audience.trim(),
        highlights: speech.highlights.trim(),
        length: speech.length.trim(),
        requirements: speech.requirements.trim(),
      });
      setResults((prev) => ({ ...prev, speech: res }));
    } catch (err) {
      fail('speech', errorText(err, '致辞生成失败，请稍后重试'));
    } finally {
      setBusy(null);
    }
  };

  const current = results[tab];
  const error = errors[tab] ?? '';
  const isBusy = busy === tab;

  const copyMarkdown = async () => {
    if (!current) return;
    try {
      await navigator.clipboard.writeText(current.markdown);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      // 浏览器拒绝剪贴板权限时不打断阅读，用户仍可下载 .md
    }
  };

  const downloadMarkdown = () => {
    if (!current) return;
    const safe = (current.title || tab).replace(/[\\/:*?"<>|]/g, '-');
    const blob = new Blob([current.markdown], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${safe}.md`;
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className={shell.shell}>
      <AppRail
        active="skills"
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
        <div className={s.page}>
          <SoftBackdrop />
          <header className={s.bar}>
            <a className={s.back} href="#/">
              ← 返回首页
            </a>
            <span className={s.barName}>策划工具</span>
            <span className={s.barTag}>内容策划 · 新闻稿 · 校长致辞</span>
          </header>

          <div className={s.body}>
            <div className={s.inner}>
              <section className={s.intro}>
                <p className={s.kicker}>CONTENT SKILLS</p>
                <h1 className={s.title}>内容策划与稿件起草</h1>
                <p className={s.sub}>
                  三个写作工具：按节点出选题、按要素写新闻稿、按活动写致辞。
                  <br />
                  事实只来自本校语料与口径，生成结果同时保存一份草稿文件。
                </p>
              </section>

              <div className={s.tabs} role="tablist" aria-label="策划工具">
                {TABS.map((item) => (
                  <button
                    key={item.id}
                    id={`skill-tab-${item.id}`}
                    type="button"
                    role="tab"
                    aria-selected={tab === item.id}
                    aria-controls={`skill-panel-${item.id}`}
                    className={`${s.tab} ${tab === item.id ? s.tabOn : ''}`}
                    onClick={() => setTab(item.id)}
                  >
                    <span className={s.tabLabel}>{item.label}</span>
                    <span className={s.tabSub}>{item.sub}</span>
                  </button>
                ))}
              </div>

              <div
                className={s.work}
                role="tabpanel"
                id={`skill-panel-${tab}`}
                aria-labelledby={`skill-tab-${tab}`}
              >
                {tab === 'plan' ? (
                  <form className={s.form} onSubmit={(e) => void submitPlan(e)}>
                    <div className={s.formHead}>
                      <h2 className={s.formTitle}>内容策划</h2>
                      <p className={s.formDesc}>选一个节点，给出可执行的选题清单（不直接成稿）。</p>
                    </div>
                    <Field id="plan-node" label="节点" hint="必填">
                      <input
                        id="plan-node"
                        className={s.input}
                        list="plan-node-options"
                        value={plan.node}
                        onChange={(e) => setPlan({ ...plan, node: e.target.value })}
                        placeholder="如：开学 / 毕业 / 招生 / 五一"
                      />
                      <datalist id="plan-node-options">
                        {PLAN_NODES.map((n) => (
                          <option key={n} value={n} />
                        ))}
                      </datalist>
                    </Field>
                    <div className={s.row}>
                      <Field id="plan-period" label="档期">
                        <input
                          id="plan-period"
                          className={s.input}
                          value={plan.period}
                          onChange={(e) => setPlan({ ...plan, period: e.target.value })}
                          placeholder="如 2026-12 / 2027 年春季"
                        />
                      </Field>
                      <Field id="plan-platform" label="平台">
                        <select
                          id="plan-platform"
                          className={s.select}
                          value={plan.platform}
                          onChange={(e) => setPlan({ ...plan, platform: e.target.value })}
                        >
                          <option value="wechat">公众号</option>
                          <option value="xhs">小红书</option>
                        </select>
                      </Field>
                    </div>
                    <Field id="plan-count" label="选题数量" hint="1–12">
                      <input
                        id="plan-count"
                        className={s.input}
                        type="number"
                        min={1}
                        max={12}
                        value={plan.count}
                        onChange={(e) => setPlan({ ...plan, count: e.target.value })}
                      />
                    </Field>
                    <Field id="plan-focus" label="侧重方向">
                      <textarea
                        id="plan-focus"
                        className={s.textarea}
                        rows={2}
                        value={plan.focus}
                        onChange={(e) => setPlan({ ...plan, focus: e.target.value })}
                        placeholder="可留空，如：侧重校园文化、想带人物故事"
                      />
                    </Field>
                    <button className={s.submit} type="submit" disabled={isBusy}>
                      {isBusy ? '正在策划…' : '生成策划'}
                    </button>
                  </form>
                ) : null}

                {tab === 'news' ? (
                  <form className={s.form} onSubmit={(e) => void submitNews(e)}>
                    <div className={s.formHead}>
                      <h2 className={s.formTitle}>新闻稿</h2>
                      <p className={s.formDesc}>填写「谁、何时、何地、做了什么」，直接出新闻稿。</p>
                    </div>
                    <Field id="news-who" label="人物 / 主体" hint="必填">
                      <input
                        id="news-who"
                        className={s.input}
                        value={news.who}
                        onChange={(e) => setNews({ ...news, who: e.target.value })}
                        placeholder="如：香港城市大学（东莞）"
                      />
                    </Field>
                    <Field id="news-what" label="做了什么" hint="必填">
                      <textarea
                        id="news-what"
                        className={s.textarea}
                        rows={2}
                        value={news.what}
                        onChange={(e) => setNews({ ...news, what: e.target.value })}
                        placeholder="如：举行2027年招生宣讲会"
                      />
                    </Field>
                    <div className={s.row}>
                      <Field id="news-when" label="时间">
                        <input
                          id="news-when"
                          className={s.input}
                          value={news.when}
                          onChange={(e) => setNews({ ...news, when: e.target.value })}
                          placeholder="如 2026-12-18"
                        />
                      </Field>
                      <Field id="news-where" label="地点">
                        <input
                          id="news-where"
                          className={s.input}
                          value={news.where}
                          onChange={(e) => setNews({ ...news, where: e.target.value })}
                          placeholder="如：东莞松山湖"
                        />
                      </Field>
                    </div>
                    <Field id="news-result" label="成果 / 亮点">
                      <input
                        id="news-result"
                        className={s.input}
                        value={news.result}
                        onChange={(e) => setNews({ ...news, result: e.target.value })}
                        placeholder="如：吸引 300 余名学生和家长参加"
                      />
                    </Field>
                    <Field id="news-background" label="背景 / 补充">
                      <textarea
                        id="news-background"
                        className={s.textarea}
                        rows={2}
                        value={news.background}
                        onChange={(e) => setNews({ ...news, background: e.target.value })}
                        placeholder="可留空，如活动背景、嘉宾名单"
                      />
                    </Field>
                    <Field id="news-requirements" label="其他要求">
                      <input
                        id="news-requirements"
                        className={s.input}
                        value={news.requirements}
                        onChange={(e) => setNews({ ...news, requirements: e.target.value })}
                        placeholder="可留空，如篇幅、语气"
                      />
                    </Field>
                    <button className={s.submit} type="submit" disabled={isBusy}>
                      {isBusy ? '正在写稿…' : '生成新闻稿'}
                    </button>
                  </form>
                ) : null}

                {tab === 'speech' ? (
                  <form className={s.form} onSubmit={(e) => void submitSpeech(e)}>
                    <div className={s.formHead}>
                      <h2 className={s.formTitle}>校长致辞</h2>
                      <p className={s.formDesc}>绑定具体活动内容写致辞，不是通用模板。</p>
                    </div>
                    <Field id="speech-occasion" label="场合" hint="必填">
                      <input
                        id="speech-occasion"
                        className={s.input}
                        list="speech-occasion-options"
                        value={speech.occasion}
                        onChange={(e) => setSpeech({ ...speech, occasion: e.target.value })}
                        placeholder="如：开学典礼 / 毕业典礼 / 签约仪式"
                      />
                      <datalist id="speech-occasion-options">
                        {OCCASIONS.map((o) => (
                          <option key={o} value={o} />
                        ))}
                      </datalist>
                    </Field>
                    <Field id="speech-event" label="活动 / 主题">
                      <input
                        id="speech-event"
                        className={s.input}
                        value={speech.event}
                        onChange={(e) => setSpeech({ ...speech, event: e.target.value })}
                        placeholder="如：2027年开学典礼"
                      />
                    </Field>
                    <div className={s.row}>
                      <Field id="speech-speaker" label="讲话人职务">
                        <input
                          id="speech-speaker"
                          className={s.input}
                          value={speech.speaker}
                          onChange={(e) => setSpeech({ ...speech, speaker: e.target.value })}
                          placeholder="校长"
                        />
                      </Field>
                      <Field id="speech-name" label="讲话人姓名" hint="可空">
                        <input
                          id="speech-name"
                          className={s.input}
                          value={speech.speakerName}
                          onChange={(e) => setSpeech({ ...speech, speakerName: e.target.value })}
                          placeholder="留空则不写具体姓名"
                        />
                      </Field>
                    </div>
                    <div className={s.row}>
                      <Field id="speech-date" label="时间">
                        <input
                          id="speech-date"
                          className={s.input}
                          value={speech.date}
                          onChange={(e) => setSpeech({ ...speech, date: e.target.value })}
                          placeholder="如：2027 年 9 月"
                        />
                      </Field>
                      <Field id="speech-place" label="地点">
                        <input
                          id="speech-place"
                          className={s.input}
                          value={speech.place}
                          onChange={(e) => setSpeech({ ...speech, place: e.target.value })}
                          placeholder="如：东莞校区"
                        />
                      </Field>
                    </div>
                    <Field id="speech-audience" label="听众">
                      <input
                        id="speech-audience"
                        className={s.input}
                        value={speech.audience}
                        onChange={(e) => setSpeech({ ...speech, audience: e.target.value })}
                        placeholder="如：2027 级新生"
                      />
                    </Field>
                    <Field id="speech-highlights" label="要提到的亮点">
                      <textarea
                        id="speech-highlights"
                        className={s.textarea}
                        rows={2}
                        value={speech.highlights}
                        onChange={(e) => setSpeech({ ...speech, highlights: e.target.value })}
                        placeholder="如：学校科研进展、新区建设、本届招生亮点"
                      />
                    </Field>
                    <div className={s.row}>
                      <Field id="speech-length" label="篇幅">
                        <input
                          id="speech-length"
                          className={s.input}
                          value={speech.length}
                          onChange={(e) => setSpeech({ ...speech, length: e.target.value })}
                          placeholder="如：1000 字 / 8 分钟"
                        />
                      </Field>
                      <Field id="speech-requirements" label="其他要求">
                        <input
                          id="speech-requirements"
                          className={s.input}
                          value={speech.requirements}
                          onChange={(e) => setSpeech({ ...speech, requirements: e.target.value })}
                          placeholder="可留空"
                        />
                      </Field>
                    </div>
                    <button className={s.submit} type="submit" disabled={isBusy}>
                      {isBusy ? '正在起草…' : '生成致辞'}
                    </button>
                  </form>
                ) : null}

                <section className={s.result} aria-live="polite" aria-busy={isBusy}>
                  {error ? (
                    <p className={s.error} role="alert">
                      {error}
                    </p>
                  ) : null}

                  {isBusy ? (
                    <div className={s.empty}>
                      <p>正在检索本校语料与对标写法，生成中…</p>
                    </div>
                  ) : current ? (
                    <>
                      <div className={s.resultHead}>
                        <div>
                          <span className={s.kind}>
                            {TABS.find((t) => t.id === current.kind)?.label ?? '生成结果'}
                          </span>
                          <h2 className={s.resultTitle}>{current.title}</h2>
                        </div>
                        <div className={s.actions}>
                          <button
                            type="button"
                            className={s.actionBtn}
                            onClick={() => void copyMarkdown()}
                          >
                            {copied ? '已复制' : '复制全文'}
                          </button>
                          <button type="button" className={s.actionBtn} onClick={downloadMarkdown}>
                            下载 .md
                          </button>
                        </div>
                      </div>

                      <p className={s.draftPath} title={current.draftPath}>
                        草稿文件：{current.draftPath}
                      </p>

                      {current.review?.counts ? (
                        <div className={s.reviewBar}>
                          <span>发前检查</span>
                          <span
                            className={current.review.counts.total > 0 ? s.warnCount : s.okCount}
                          >
                            {current.review.counts.total === 0
                              ? '未发现问题'
                              : `共 ${current.review.counts.total} 项：错误 ${current.review.counts.error} · 警告 ${current.review.counts.warn}`}
                          </span>
                        </div>
                      ) : null}

                      {current.citations?.mode === 'general' ? (
                        <p className={s.note}>部分内容本校语料未覆盖，属通识撰写，请核对后再用。</p>
                      ) : null}

                      {current.references.length > 0 ? (
                        <details className={s.refs}>
                          <summary>
                            对标写法参考 {current.references.length} 篇（只借写法，不作事实来源）
                          </summary>
                          <ul className={s.refList}>
                            {current.references.map((ref, i) => (
                              <li key={`${ref.title}-${i}`}>
                                <span className={s.refTitle}>{ref.title}</span>
                                <span className={s.refMeta}>
                                  {ref.published} · {ref.nodes.join(' / ') || '未打标'}
                                </span>
                              </li>
                            ))}
                          </ul>
                        </details>
                      ) : null}

                      <MarkdownView text={current.markdown} />
                    </>
                  ) : (
                    <div className={s.empty}>
                      <p>填好左侧要素后生成，结果会显示在这里。</p>
                      <p className={s.emptySub}>每次生成都会在服务器保存一份 Markdown 草稿文件。</p>
                    </div>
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
