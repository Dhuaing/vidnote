import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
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
});

describe('App 轮询韧性', () => {
  it('单次刷新失败后轮询仍会继续，并在可见时补一次刷新', async () => {
    vi.useFakeTimers();
    const original = DemoApi.prototype.listJobs;
    let calls = 0;
    vi.spyOn(DemoApi.prototype, 'listJobs').mockImplementation(function (this: DemoApi) {
      calls += 1;
      if (calls === 2) return Promise.reject(new Error('网络中断'));
      return original.call(this);
    });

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

    vi.useRealTimers();
  });
});
