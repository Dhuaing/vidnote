import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { NewAnalysisPage } from '../src/pages/NewAnalysisPage';
import { OverviewPage } from '../src/pages/OverviewPage';
import { UsagePage } from '../src/pages/UsagePage';
import { withResetHint } from '../src/hooks/useUpload';
import type { VidNoteApi, SessionInfo, UsageInfo } from '../src/lib/types';

function session(paused: boolean): SessionInfo {
  return {
    csrf_token: 'csrf',
    mode: 'hosted',
    model_provider: '平台模型服务',
    user: { email: 'a@b.co' },
    workspace: { id: 'w1', name: '我的学习空间' },
    capabilities: { accounts: true, usage: true, delete_account: true, submissions_paused: paused },
  };
}

function apiWithUsage(usage: UsageInfo): VidNoteApi {
  return { usage: vi.fn().mockResolvedValue(usage) } as unknown as VidNoteApi;
}

const usage: UsageInfo = {
  used_minutes: 42,
  limit_minutes: 120,
  period: '本月',
  remaining_minutes: 78,
  submissions_paused: true,
  active_jobs: { limit: 2, active: 1 },
  daily: {
    limit_jobs: 5,
    used_jobs: 2,
    limit_minutes: 60,
    used_minutes: 42,
    remaining_minutes: 18,
  },
  monthly_jobs: { limit: 10, used: 2 },
  records: [],
};

describe('额度与暂停状态展示', () => {
  it('额度页展示并发、今日上限与暂停提示', async () => {
    render(<UsagePage api={apiWithUsage(usage)} session={session(true)} />);

    expect(await screen.findByText(/平台已暂停接收新任务/)).toBeInTheDocument();
    expect(screen.getByText(/并行任务：1 \/ 2/)).toBeInTheDocument();
    expect(screen.getByText(/今日媒体额度：42 \/ 60 分钟，剩余 18 分钟/)).toBeInTheDocument();
    expect(screen.getByText(/今日任务数：2 \/ 5/)).toBeInTheDocument();
    expect(screen.getByText(/本月任务数：2 \/ 10/)).toBeInTheDocument();
  });

  it('未配置日/月上限时不显示对应行', async () => {
    const plain: UsageInfo = { used_minutes: 1, limit_minutes: 120, period: '本月', records: [] };
    render(<UsagePage api={apiWithUsage(plain)} session={session(false)} />);

    await waitFor(() => expect(screen.getByText(/\/ 120 分钟/)).toBeInTheDocument());
    expect(screen.queryByText(/平台已暂停接收新任务/)).not.toBeInTheDocument();
    expect(screen.queryByText(/并行任务/)).not.toBeInTheDocument();
    expect(screen.queryByText(/今日媒体额度/)).not.toBeInTheDocument();
  });
});

describe('暂停时的新建分析入口', () => {
  const baseProps = {
    file: null,
    fileProblem: '',
    uploadBusy: false,
    upload: { percent: 0, phase: 'idle' as const },
    onChooseFile: vi.fn(),
    onStartUpload: vi.fn(),
    onStopUpload: vi.fn(),
  };

  it('暂停时提示并禁用开始按钮', () => {
    render(<NewAnalysisPage session={session(true)} {...baseProps} />);

    expect(screen.getByText(/平台已暂停接收新任务/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '开始分析' })).toBeDisabled();
    expect(screen.getByLabelText('选择要分析的视频文件')).toBeDisabled();
  });

  it('正常状态下不显示暂停提示', () => {
    render(<NewAnalysisPage session={session(false)} {...baseProps} />);

    expect(screen.queryByText(/平台已暂停接收新任务/)).not.toBeInTheDocument();
  });

  it('暂停时拖拽文件被忽略', () => {
    const onChooseFile = vi.fn();
    render(
      <NewAnalysisPage session={session(true)} {...baseProps} onChooseFile={onChooseFile} />,
    );
    const zone = screen.getByText(/点击选择视频/).closest('div.dropzone');
    expect(zone).not.toBeNull();
    fireEvent.drop(zone as Element, {
      dataTransfer: { files: [new File(['x'], 'a.mp4', { type: 'video/mp4' })] },
    });
    expect(onChooseFile).not.toHaveBeenCalled();
  });

  it('正常状态下拖拽文件会回显', () => {
    const onChooseFile = vi.fn();
    render(
      <NewAnalysisPage session={session(false)} {...baseProps} onChooseFile={onChooseFile} />,
    );
    const zone = screen.getByText(/点击选择视频/).closest('div.dropzone');
    fireEvent.drop(zone as Element, {
      dataTransfer: { files: [new File(['x'], 'a.mp4', { type: 'video/mp4' })] },
    });
    expect(onChooseFile).toHaveBeenCalledWith(expect.any(File));
  });
});

describe('暂停时首页快速投递入口', () => {
  const baseProps = {
    jobs: [],
    jobsState: 'ready' as const,
    file: null,
    fileProblem: '',
    uploadBusy: false,
    upload: { percent: 0, phase: 'idle' as const },
    onChooseFile: vi.fn(),
    onStartUpload: vi.fn(),
    onStopUpload: vi.fn(),
  };

  it('暂停时提示并禁用文件选择', () => {
    render(<OverviewPage session={session(true)} paused {...baseProps} />);

    expect(screen.getByText(/平台已暂停接收新任务/)).toBeInTheDocument();
    expect(screen.getByLabelText('快速选择视频文件')).toBeDisabled();
  });

  it('正常状态下不显示暂停提示', () => {
    render(<OverviewPage session={session(false)} paused={false} {...baseProps} />);

    expect(screen.queryByText(/平台已暂停接收新任务/)).not.toBeInTheDocument();
    expect(screen.getByLabelText('快速选择视频文件')).not.toBeDisabled();
  });
});

describe('上传拒绝提示带重置时间', () => {
  it('把 details.resets_at 渲染成本地时间提示', () => {
    const message = withResetHint('今日媒体分析额度已用尽', {
      resets_at: '2026-12-15T00:00:00+00:00',
    });
    expect(message).toContain('今日媒体分析额度已用尽');
    expect(message).toContain('重置');
    expect(message).not.toContain('2026-12-15T00:00:00');
  });

  it('没有 details 时保持原样', () => {
    expect(withResetHint('上传失败', {})).toBe('上传失败');
  });
});
