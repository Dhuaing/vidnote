import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App } from '../src/App';
import { DemoApi } from '../src/lib/demo';

afterEach(() => {
  document.body.innerHTML = '';
  window.location.hash = '';
});

describe('App 路由与无障碍', () => {
  it('路由切换后把焦点交给新页面标题', async () => {
    window.location.hash = '#/overview';
    render(<App />);

    await screen.findByRole('heading', { level: 1, name: /学习工作台/ });

    window.location.hash = '#/tasks';
    await screen.findByRole('heading', { level: 1, name: /分析任务/ });

    await waitFor(() => {
      expect(document.activeElement?.tagName).toBe('H1');
    });
    expect(document.activeElement?.textContent).toContain('分析任务');
  });

  it('首页展示不对称主推卡片与顶部灵动岛、底部悬浮导航', async () => {
    window.location.hash = '#/overview';
    render(<App />);

    await screen.findByText('最近完成 · 可回溯原文');
    expect(screen.getByRole('navigation', { name: '主导航' })).toBeInTheDocument();
    expect(screen.getByText(/分析中：团队协作中的问题定位与交接/)).toBeInTheDocument();
    expect(screen.getByText('快速投递视频')).toBeInTheDocument();
  });

  it('知识库与精读一体化视图支持目录、字号切换与按需滑出原文依据', async () => {
    window.location.hash = '#/library';
    render(<App />);

    await screen.findByRole('heading', { level: 1, name: /把问题解决过程，变成可以复用的经验/ });
    expect(screen.getByRole('navigation', { name: '笔记目录' })).toBeInTheDocument();

    const sourceBtn = screen.getByRole('button', { name: /原文依据/ });
    expect(sourceBtn).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(sourceBtn);
    expect(sourceBtn).toHaveAttribute('aria-expanded', 'true');
    expect(await screen.findByText(/01:16/)).toBeInTheDocument();
  });

  it('Ctrl+K 唤起全局检索面板并可过滤跳转', async () => {
    window.location.hash = '#/overview';
    render(<App />);
    await screen.findByRole('heading', { level: 1, name: /学习工作台/ });

    fireEvent.keyDown(document, { key: 'k', ctrlKey: true });
    const searchInput = await screen.findByRole('searchbox', { name: '搜索知识笔记与快捷命令' });
    fireEvent.change(searchInput, { target: { value: '客户反馈' } });
    const option = await screen.findByRole('option', { name: /把客户反馈整理成改进动作/ });
    expect(option).toBeInTheDocument();
    fireEvent.click(option);
    expect(window.location.hash).toContain('#/read/');
  });

  it('设置页支持切换配色方案并持久化到 html dataset，且无内联 style（满足 CSP）', async () => {
    localStorage.clear();
    window.location.hash = '#/settings';
    const view = render(<App />);

    await screen.findByRole('heading', { level: 1, name: /设置/ });
    expect(document.documentElement.dataset.palette).toBe('cobalt');
    expect(view.container.querySelector('[style]')).toBeNull();

    const sageOption = screen.getByLabelText('云松青苔');
    fireEvent.click(sageOption);
    expect(document.documentElement.dataset.palette).toBe('sage');
    expect(localStorage.getItem('vidnote.ui.palette')).toBe('sage');
  });

  it('书架筛选打字不会误切换正文或重复请求 /result', async () => {
    const getResultSpy = vi.spyOn(DemoApi.prototype, 'getResult');
    window.location.hash = '#/library';
    render(<App />);

    await screen.findByRole('heading', { level: 1, name: /把问题解决过程，变成可以复用的经验/ });
    const callsBefore = getResultSpy.mock.calls.length;

    const shelfSearch = screen.getByRole('searchbox', { name: '搜索我的知识库' });
    fireEvent.change(shelfSearch, { target: { value: '客户反馈' } });
    expect(screen.getByText('把客户反馈整理成改进动作')).toBeInTheDocument();
    expect(getResultSpy.mock.calls.length).toBe(callsBefore);
  });

  it('CommandPalette 在任意焦点下按 Escape 都能关闭', async () => {
    window.location.hash = '#/overview';
    render(<App />);
    await screen.findByRole('heading', { level: 1, name: /学习工作台/ });

    fireEvent.keyDown(document, { key: 'k', ctrlKey: true });
    expect(await screen.findByRole('dialog', { name: '全局检索与快捷跳转' })).toBeInTheDocument();

    const escBtn = screen.getByRole('button', { name: 'Esc' });
    escBtn.focus();
    fireEvent.keyDown(document, { key: 'Escape' });
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: '全局检索与快捷跳转' })).toBeNull();
    });
  });
});

describe('App 轮询韧性', () => {
  it('单次刷新失败后轮询仍会继续，并在可见时补一次刷新', async () => {
    vi.useFakeTimers();
    const original = DemoApi.prototype.listJobs;
    let calls = 0;
    const spy = vi.spyOn(DemoApi.prototype, 'listJobs').mockImplementation(function (this: DemoApi) {
      calls += 1;
      if (calls === 2) return Promise.reject(new Error('网络中断'));
      return original.call(this);
    });
    try {
      window.location.hash = '#/overview';
      render(<App />);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(1500);
      });
      expect(calls).toBe(1);

      // 第二次刷新失败
      await act(async () => {
        await vi.advanceTimersByTimeAsync(12000);
      });
      expect(calls).toBeGreaterThanOrEqual(2);
      const afterFailure = calls;

      // 关键回归：失败之后必须继续安排下一次轮询
      await act(async () => {
        await vi.advanceTimersByTimeAsync(12000);
      });
      expect(calls).toBeGreaterThan(afterFailure);

      // 切回前台立即补一次
      const beforeVisible = calls;
      await act(async () => {
        document.dispatchEvent(new Event('visibilitychange'));
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(calls).toBeGreaterThan(beforeVisible);
    } finally {
      spy.mockRestore();
      vi.useRealTimers();
    }
  });
});

describe('在线交互体验模式', () => {
  it('书房切换不同示例笔记时展示各自独立正文与时间戳依据', async () => {
    window.location.hash = '#/library';
    render(<App />);

    await screen.findByRole('heading', { level: 1, name: /把问题解决过程，变成可以复用的经验/ });

    const secondBook = await screen.findByRole('link', { name: /把客户反馈整理成改进动作/ });
    fireEvent.click(secondBook);

    await screen.findByRole('heading', { level: 1, name: /把客户反馈整理成可落地的改进动作/ });
    const sourceBtn = screen.getByRole('button', { name: /原文依据/ });
    fireEvent.click(sourceBtn);
    expect(await screen.findByText(/00:42/)).toBeInTheDocument();
  });

  it('首页一键试传内置示例视频可走完模拟提交并跳转任务详情', async () => {
    window.location.hash = '#/overview';
    render(<App />);

    const sampleBtn = await screen.findByRole('button', { name: /一键试传示例视频/ });
    fireEvent.click(sampleBtn);

    await waitFor(() => {
      expect(window.location.hash).toMatch(/^#\/tasks\/.+/);
    });
    expect(
      await screen.findByRole('heading', { level: 2, name: /产品演示-高效复盘工作流/ }),
    ).toBeInTheDocument();
  });

  it('新建分析页支持切换粘贴视频链接、校验托管合集上限并提交单条分享文案', async () => {
    window.location.hash = '#/new';
    const view = render(<App />);

    const linkTab = await screen.findByRole('tab', { name: '粘贴视频链接' });
    fireEvent.click(linkTab);

    // 切到合集批量，填超过演示托管上限（10）的数值应报错并禁点提交
    fireEvent.click(screen.getByLabelText('主页 / 合集批量'));
    const maxInput = screen.getByLabelText('最多采集条数（可选）');
    fireEvent.change(maxInput, { target: { value: '15' } });
    expect(screen.getByRole('alert')).toHaveTextContent(/最多采集 10 条/);

    // 切回单条视频并提交抖音分享文案
    fireEvent.click(screen.getByLabelText('单条视频'));
    const urlInput = screen.getByLabelText('视频链接或分享文案');
    fireEvent.change(urlInput, {
      target: { value: '4.82 复制打开抖音 https://v.douyin.com/demo123/ ' },
    });
    expect(view.container.querySelector('[style]')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '读取链接并开始分析' }));

    await waitFor(() => {
      expect(window.location.hash).toMatch(/^#\/tasks\/.+/);
    });
    expect(await screen.findByText('抓取视频文件')).toBeInTheDocument();
  });

  it('演示/托管模式的设置页隐藏自部署 Cookie 管理卡片', async () => {
    window.location.hash = '#/settings';
    render(<App />);

    await screen.findByRole('heading', { level: 1, name: '设置' });
    expect(screen.queryByRole('heading', { level: 2, name: '平台登录态 Cookie' })).toBeNull();
  });
});

describe('自部署平台 Cookie 管理与错误引导', () => {
  it('设置页支持保存与清除 Netscape cookies.txt、不保留明文，且任务失败页提供跳转按钮', async () => {
    const prevUrl = window.location.pathname + window.location.search + window.location.hash;
    window.history.replaceState(null, '', '/');
    window.location.hash = '#/settings';

    let savedCookieBody: { content?: string } | null = null;
    let deleted = false;
    let configured = false;

    const failedJob = {
      id: 'job-auth-fail-1',
      title: '需要登录态的抖音视频',
      source_type: 'url',
      status: 'failed',
      stage: 'fetch',
      attempts: 1,
      error_code: 'URL_AUTH_REQUIRED',
      created_at: new Date().toISOString(),
      completed_stages: [],
    };

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input.toString();
      const method = (init?.method || 'GET').toUpperCase();
      if (url === '/api/session') {
        return new Response(
          JSON.stringify({
            csrf_token: 'csrf-selfhosted',
            mode: 'selfhosted',
            model_provider: 'api.deepseek.com',
            capabilities: {
              accounts: false,
              usage: false,
              url_ingest: true,
              collection_max_videos: null,
              cookies_manager: true,
            },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url === '/api/jobs') {
        return new Response(JSON.stringify({ jobs: [failedJob] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url === `/api/jobs/${failedJob.id}`) {
        return new Response(JSON.stringify(failedJob), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url === '/api/settings/cookies' && method === 'GET') {
        return new Response(
          JSON.stringify({
            configured,
            source: configured ? 'managed' : null,
            writable: true,
            domains: configured ? [{ domain: 'douyin.com', count: 2 }] : [],
            entry_count: configured ? 2 : 0,
            updated_at: configured ? new Date().toISOString() : null,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url === '/api/settings/cookies' && method === 'PUT') {
        savedCookieBody = JSON.parse(String(init?.body || '{}'));
        configured = true;
        return new Response(
          JSON.stringify({
            configured: true,
            source: 'managed',
            writable: true,
            domains: [{ domain: 'douyin.com', count: 2 }],
            entry_count: 2,
            updated_at: new Date().toISOString(),
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      if (url === '/api/settings/cookies' && method === 'DELETE') {
        deleted = true;
        configured = false;
        return new Response(
          JSON.stringify({
            configured: false,
            source: null,
            writable: true,
            domains: [],
            entry_count: 0,
            updated_at: null,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response('{}', { status: 404 });
    });

    vi.stubGlobal('fetch', fetchMock);
    try {
      render(<App />);
      await screen.findByRole('heading', { level: 2, name: '平台登录态 Cookie' });
      expect(await screen.findByText('未配置')).toBeInTheDocument();

      const textarea = screen.getByLabelText('或直接粘贴 Netscape cookies.txt 文本') as HTMLTextAreaElement;
      const sampleText = '#HttpOnly_.douyin.com\tTRUE\t/\tTRUE\t1799999999\tsessionid\tabc123';
      fireEvent.change(textarea, { target: { value: sampleText } });
      fireEvent.click(screen.getByRole('button', { name: '保存并生效' }));

      expect(await screen.findByText('已生效 · 2 条')).toBeInTheDocument();
      expect(screen.getByText('douyin.com')).toBeInTheDocument();
      expect(savedCookieBody?.content).toBe(sampleText);
      // 保存后清空输入框，避免明文残留在页面 DOM 中
      expect(textarea.value).toBe('');

      // 清除 Cookie（经二次确认弹窗）
      fireEvent.click(screen.getByRole('button', { name: '清除 Cookie' }));
      fireEvent.click(await screen.findByRole('button', { name: '确认清除' }));
      expect(await screen.findByText('未配置')).toBeInTheDocument();
      expect(deleted).toBe(true);

      // 打开 URL_AUTH_REQUIRED 失败任务详情，显示前往设置页配置 Cookie 的快捷按钮
      window.location.hash = `#/tasks/${failedJob.id}`;
      fireEvent(window, new HashChangeEvent('hashchange'));
      const gotoSettings = await screen.findByRole('link', { name: '去设置页配置 Cookie' });
      expect(gotoSettings).toHaveAttribute('href', '#/settings');

      // 切换到不存在的任务 ID 时不得残留旧任务详情，应展示 404 错误
      window.location.hash = '#/tasks/nonexistent-job-id';
      fireEvent(window, new HashChangeEvent('hashchange'));
      expect(await screen.findByText(/当前服务未提供此功能或记录已移除/)).toBeInTheDocument();
    } finally {
      vi.unstubAllGlobals();
      window.history.replaceState(null, '', prevUrl);
    }
  });
});
