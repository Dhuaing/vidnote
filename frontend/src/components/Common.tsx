import React from 'react';
import { Icon, type IconName } from './Icons';
import { formatTime, isActiveJob, jobTitle, stageLabel, statusLabel } from '../lib/format';
import type { JobItem } from '../lib/types';

export function PageHeading({
  title,
  subtitle,
  action,
}: {
  title: string;
  subtitle?: string;
  action?: React.ReactNode;
}) {
  return (
    <header className="page-heading">
      <div>
        <h1 tabIndex={-1}>{title}</h1>
        {subtitle && <p className="muted">{subtitle}</p>}
      </div>
      {action}
    </header>
  );
}

export function LoadingState({ message = '正在加载…' }: { message?: string }) {
  return (
    <div className="loading-state" role="status" aria-busy="true">
      <span className="spinner" aria-hidden="true" />
      <span>{message}</span>
    </div>
  );
}

export function EmptyState({
  title,
  description,
  action,
  symbol = 'book',
}: {
  title: string;
  description: string;
  action?: React.ReactNode;
  symbol?: IconName;
}) {
  return (
    <div className="empty-state" role="status">
      <Icon name={symbol} />
      <h3>{title}</h3>
      <p>{description}</p>
      {action}
    </div>
  );
}

export function ErrorState({
  message,
  onRetry,
}: {
  message: string;
  onRetry?: () => void;
}) {
  return (
    <div className="empty-state" role="alert">
      <Icon name="alert" />
      <h3>内容暂时无法加载</h3>
      <p>{message}</p>
      {onRetry && (
        <button type="button" className="button primary" onClick={onRetry}>
          重试
        </button>
      )}
    </div>
  );
}

export function StatusBadge({ job }: { job: JobItem }) {
  const cls =
    job.stage === 'deleting'
      ? 'badge running'
      : `badge ${job.status}`;
  return <span className={cls}>{statusLabel(job)}</span>;
}

export function JobRow({
  job,
  busy,
  onAction,
}: {
  job: JobItem;
  busy: boolean;
  onAction: (job: JobItem, action: 'cancel' | 'delete') => void;
}) {
  const active = isActiveJob(job) && job.stage !== 'deleting';
  const deleting = job.stage === 'deleting';
  return (
    <li className="job">
      <div className="job-main">
        <span className="document-icon" aria-hidden="true">
          <Icon name={job.status === 'succeeded' ? 'book' : 'doc'} />
        </span>
        <div className="job-description">
          <a className="job-title" href={`#/tasks/${encodeURIComponent(job.id)}`}>
            {jobTitle(job)}
          </a>
          <p className="muted small">
            {stageLabel(job)} · <span className="mono">{formatTime(job.created_at)}</span>
          </p>
        </div>
      </div>
      <StatusBadge job={job} />
      <div className="job-actions">
        {job.status === 'succeeded' && (
          <a className="button primary" href={`#/read/${encodeURIComponent(job.id)}`}>
            阅读笔记
          </a>
        )}
        {active && (
          <button
            type="button"
            className="button quiet"
            disabled={busy}
            onClick={() => onAction(job, 'cancel')}
          >
            取消
          </button>
        )}
        {!deleting && (
          <button
            type="button"
            className="button quiet"
            disabled={busy}
            onClick={() => onAction(job, 'delete')}
          >
            删除
          </button>
        )}
      </div>
    </li>
  );
}
