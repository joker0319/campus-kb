import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import App from '../App';
import Skills from './Skills';
import type { SkillResult } from '../lib/api';

function urlOf(input: RequestInfo | URL): string {
  if (typeof input === 'string') return input;
  return input instanceof URL ? input.href : input.url;
}

function bodyOf(init: RequestInit | undefined): string {
  return typeof init?.body === 'string' ? init.body : '';
}

function mockFetch(status: number, body: unknown) {
  const fn = vi.fn((_input: RequestInfo | URL, _init?: RequestInit) =>
    Promise.resolve(
      new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      }),
    ),
  );
  vi.stubGlobal('fetch', fn);
  return fn;
}

const PLAN: SkillResult = {
  kind: 'plan',
  title: '内容策划｜开学｜公众号',
  markdown: '# 内容策划｜开学｜公众号\n\n## 1. 新生报到\n- 建议标题：开学啦\n- 切入角度：服务攻略',
  draftPath: '/data/skill-drafts/plan-1.md',
  references: [
    { school: '某对标校', title: '开学典礼举行', published: '2026-09-02', nodes: ['开学'] },
  ],
};

const NEWS: SkillResult = {
  kind: 'news',
  title: '港城莞举行招生宣讲会',
  markdown: '# 港城莞举行招生宣讲会\n\n正文第一段。',
  draftPath: '/data/skill-drafts/news-1.md',
  references: [],
  review: { counts: { total: 0, error: 0, warn: 0, info: 0 } },
};

const SPEECH: SkillResult = {
  kind: 'speech',
  title: '在2027年开学典礼上的致辞',
  markdown: '# 在2027年开学典礼上的致辞\n\n尊敬的各位来宾：\n\n大家好！',
  draftPath: '/data/skill-drafts/speech-1.md',
  references: [],
};

describe('策划工具页', () => {
  beforeEach(() => {
    window.location.hash = '#/skills';
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    window.location.hash = '';
  });

  it('展示三个工具标签，默认是内容策划表单', () => {
    render(<Skills />);
    expect(screen.getByRole('tab', { name: /内容策划/ })).toBeTruthy();
    expect(screen.getByRole('tab', { name: /新闻稿/ })).toBeTruthy();
    expect(screen.getByRole('tab', { name: /校长致辞/ })).toBeTruthy();
    expect(screen.getByRole('heading', { name: '内容策划与稿件起草' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '生成策划' })).toBeTruthy();
  });

  it('挂在与其他工具一致的左侧栏里，导航当前项是策划工具', () => {
    render(<Skills />);
    const nav = screen.getByRole('navigation', { name: '功能' });
    expect(nav).toBeTruthy();
    const current = screen.getByRole('link', { name: '策划工具' });
    expect(current.getAttribute('aria-current')).toBe('page');
    expect(screen.getByRole('link', { name: '资料库查询' }).getAttribute('href')).toBe(
      '#/assistant',
    );
  });

  it('内容策划：提交表单并展示结果、草稿路径与对标参考', async () => {
    const fetchMock = mockFetch(200, PLAN);
    render(<Skills />);

    fireEvent.change(screen.getByRole('combobox', { name: /^节点/ }), {
      target: { value: '开学' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: /^档期/ }), {
      target: { value: '2026-09' },
    });
    fireEvent.change(screen.getByRole('spinbutton', { name: /选题数量/ }), {
      target: { value: '3' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: /侧重方向/ }), {
      target: { value: '迎新服务' },
    });
    fireEvent.click(screen.getByRole('button', { name: '生成策划' }));

    await waitFor(() =>
      expect(screen.getByText('草稿文件：/data/skill-drafts/plan-1.md')).toBeTruthy(),
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(urlOf(url)).toBe('/api/skills/run');
    expect(JSON.parse(bodyOf(init))).toEqual({
      skill: 'campus-content-plan',
      params: {
        node: '开学',
        period: '2026-09',
        platform: 'wechat',
        count: 3,
        focus: '迎新服务',
      },
    });
    expect(screen.getByText('对标写法参考 1 篇（只借写法，不作事实来源）')).toBeTruthy();
    expect(screen.getByText('开学典礼举行')).toBeTruthy();
    expect(screen.getByText(/服务攻略/)).toBeTruthy();
  });

  it('新闻稿：填写要素卡并展示发前检查结果', async () => {
    const fetchMock = mockFetch(200, NEWS);
    render(<Skills />);
    fireEvent.click(screen.getByRole('tab', { name: /新闻稿/ }));

    fireEvent.change(screen.getByRole('textbox', { name: /人物 \/ 主体/ }), {
      target: { value: '香港城市大学（东莞）' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: /做了什么/ }), {
      target: { value: '举行招生宣讲会' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: /^时间/ }), {
      target: { value: '2026-12-18' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: /^地点/ }), {
      target: { value: '东莞松山湖' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: /成果/ }), {
      target: { value: '300 人参加' },
    });
    fireEvent.click(screen.getByRole('button', { name: '生成新闻稿' }));

    await waitFor(() =>
      expect(screen.getByText('草稿文件：/data/skill-drafts/news-1.md')).toBeTruthy(),
    );
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(urlOf(url)).toBe('/api/skills/run');
    expect(JSON.parse(bodyOf(init))).toEqual({
      skill: 'campus-news-release',
      params: {
        who: '香港城市大学（东莞）',
        what: '举行招生宣讲会',
        when: '2026-12-18',
        where: '东莞松山湖',
        result: '300 人参加',
        background: '',
        requirements: '',
        platform: 'wechat',
      },
    });
    expect(screen.getByText('未发现问题')).toBeTruthy();
  });

  it('校长致辞：填写活动要素并展示致辞正文', async () => {
    const fetchMock = mockFetch(200, SPEECH);
    render(<Skills />);
    fireEvent.click(screen.getByRole('tab', { name: /校长致辞/ }));

    fireEvent.change(screen.getByRole('combobox', { name: /^场合/ }), {
      target: { value: '开学典礼' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: /活动 \/ 主题/ }), {
      target: { value: '2027年开学典礼' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: /讲话人姓名/ }), {
      target: { value: '' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: /听众/ }), {
      target: { value: '2027级新生' },
    });
    fireEvent.change(screen.getByRole('textbox', { name: /要提到的亮点/ }), {
      target: { value: '科研进展' },
    });
    fireEvent.click(screen.getByRole('button', { name: '生成致辞' }));

    await waitFor(() =>
      expect(screen.getByText('草稿文件：/data/skill-drafts/speech-1.md')).toBeTruthy(),
    );
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(urlOf(url)).toBe('/api/skills/run');
    expect(JSON.parse(bodyOf(init))).toEqual({
      skill: 'campus-principal-speech',
      params: {
        occasion: '开学典礼',
        event: '2027年开学典礼',
        speaker: '校长',
        speaker_name: '',
        date: '',
        place: '',
        audience: '2027级新生',
        highlights: '科研进展',
        length: '',
        requirements: '',
      },
    });
    expect(screen.getByText(/大家好！/)).toBeTruthy();
  });

  it('接口报错时显示错误信息，不保留旧结果', async () => {
    mockFetch(503, { detail: '未配置 DEEPSEEK_API_KEY，请在 campus-kb/.env 中填入密钥' });
    render(<Skills />);

    fireEvent.change(screen.getByRole('combobox', { name: /^节点/ }), {
      target: { value: '开学' },
    });
    fireEvent.click(screen.getByRole('button', { name: '生成策划' }));

    await waitFor(() =>
      expect(screen.getByRole('alert').textContent).toContain('未配置 DEEPSEEK_API_KEY'),
    );
    expect(screen.queryByText(/草稿文件：/)).toBeNull();
  });

  it('必填项为空时前端直接提示，不发请求', () => {
    const fetchMock = mockFetch(200, PLAN);
    render(<Skills />);
    fireEvent.click(screen.getByRole('button', { name: '生成策划' }));
    expect(screen.getByRole('alert').textContent).toContain('请先填写节点');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('未登录访问 #/skills 会被带到登录页', async () => {
    localStorage.clear();
    mockFetch(200, {});
    window.location.hash = '#/skills';
    render(<App />);
    await waitFor(() => expect(window.location.hash).toContain('#/login'));
    expect(window.location.hash).toContain(encodeURIComponent('#/skills'));
  });
});
