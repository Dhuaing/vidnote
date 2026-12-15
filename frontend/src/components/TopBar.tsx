import { Icon } from './Icons';
import { greetingByHour, isActiveJob, jobTitle, stagePercent, statusLabel } from '../lib/format';
import type { JobItem, SessionInfo, ThemePreference, UploadProgress } from '../lib/types';

interface TopBarProps {
  session: SessionInfo | null;
  demo: boolean;
  isAuthView: boolean;
  breadcrumb: string;
  jobs: JobItem[];
  jobsState: 'loading' | 'ready' | 'error';
  jobsRefreshing: boolean;
  expired: boolean;
  uploadBusy: boolean;
  upload: UploadProgress;
  theme: ThemePreference;
  onCycleTheme: () => void;
  onOpenSearch: () => void;
  onRetryJobs: () => void;
}

export function TopBar({
  session,
  demo,
  isAuthView,
  breadcrumb,
  jobs,
  jobsState,
  jobsRefreshing,
  expired,
  uploadBusy,
  upload,
  theme,
  onCycleTheme,
  onOpenSearch,
  onRetryJobs,
}: TopBarProps) {
  const activeJob = jobs.find((j) => isActiveJob(j) && j.stage !== 'deleting');
  const activePct = activeJob ? stagePercent(activeJob) : null;
  const displayName = session?.user?.display_name || session?.user?.email || '本机空间';

  let island: React.ReactNode = null;
  if (!isAuthView && session && !expired) {
    if (uploadBusy) {
      island = (
        <a id="upload-chip" href="#/new" className="dynamic-island is-uploading">
          <span className="island-dot uploading" aria-hidden="true" />
          <span className="island-text">
            {upload.percent === 100 ? '正在校验并提交任务…' : `正在上传视频 · ${upload.percent || 0}%`}
          </span>
        </a>
      );
    } else if (activeJob) {
      island = (
        <a
          href={`#/tasks/${encodeURIComponent(activeJob.id)}`}
          className="dynamic-island is-active"
          title="查看当前整理进度"
        >
          <span className="island-dot" aria-hidden="true" />
          <span className="island-text">
            {statusLabel(activeJob)}：{jobTitle(activeJob)}
          </span>
          {activePct !== null && <span className="island-meta mono">{activePct}%</span>}
        </a>
      );
    } else if (jobsState === 'error') {
      island = (
        <button
          id="connection-retry"
          type="button"
          className="dynamic-island is-warning"
          disabled={jobsRefreshing}
          onClick={onRetryJobs}
        >
          <span className="island-dot warning" aria-hidden="true" />
          <span className="island-text">同步暂断 · 点击重试</span>
        </button>
      );
    }
  }

  return (
    <header className="topbar">
      <div className="topbar-start">
        <a className="brand-inline" href="#/overview">
          <span className="brand-mark" aria-hidden="true">
            V
          </span>
          <span className="brand-word">VidNote</span>
        </a>
        <span className="topbar-divider" aria-hidden="true" />
        <span id="breadcrumb" className="topbar-greeting">
          {isAuthView
            ? breadcrumb
            : `${greetingByHour()}，${session?.user?.display_name || (session?.mode === 'hosted' ? '学习者' : '私有书房')}`}
        </span>
      </div>

      <div className="topbar-center">{island}</div>

      <div className="topbar-actions">
        {!isAuthView && session && !expired && (
          <button
            type="button"
            className="search-trigger"
            aria-label="全局搜索笔记与任务 (Ctrl+K)"
            onClick={onOpenSearch}
          >
            <Icon name="search" />
            <span className="search-trigger-label">搜索笔记</span>
            <kbd className="kbd-hint">⌘K</kbd>
          </button>
        )}

        <button
          id="theme-toggle"
          type="button"
          className="icon-button"
          aria-label={`当前${{ system: '跟随系统', light: '浅色', dark: '深色' }[theme]}主题，点击切换`}
          onClick={onCycleTheme}
        >
          <Icon name={theme === 'dark' ? 'moon' : 'sun'} />
        </button>

        {!isAuthView && session && (
          <a
            id="account-label"
            className="account-pill"
            href="#/settings"
            title={demo ? '独立交互演示' : session.mode === 'hosted' ? '托管学习空间' : '自部署 · 本机私有空间'}
          >
            <span className="privacy-dot" aria-hidden="true" />
            <span>{displayName}</span>
          </a>
        )}
      </div>
    </header>
  );
}
