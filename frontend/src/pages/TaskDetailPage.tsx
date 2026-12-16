import { useEffect, useState } from 'react';
import { ErrorState, LoadingState, PageHeading, StatusBadge } from '../components/Common';
import { Icon } from '../components/Icons';
import { formatTime, isActiveJob, jobTitle, stageLabel } from '../lib/format';
import type { VidNoteApi, JobItem } from '../lib/types';

interface TaskDetailPageProps {
  api: VidNoteApi;
  jobId: string;
  jobs: JobItem[];
  busyJobs: Set<string>;
  canManageCookies?: boolean;
  onJobAction: (job: JobItem, action: 'cancel' | 'delete') => void;
}

const UPLOAD_STEPS = [
  { key: 'queued', label: '接收视频' },
  { key: 'extract', label: '转写与画面提取' },
  { key: 'knowledge', label: '提炼结构化笔记' },
  { key: 'done', label: '完成可阅读' },
];

const URL_STEPS = [
  { key: 'queued', label: '接收链接' },
  { key: 'fetch', label: '抓取视频文件' },
  { key: 'extract', label: '转写与画面提取' },
  { key: 'knowledge', label: '提炼结构化笔记' },
  { key: 'done', label: '完成可阅读' },
];

function stepState(job: JobItem, key: string): 'done' | 'current' | 'pending' {
  const completed = new Set(job.completed_stages || []);
  if (job.status === 'succeeded') return 'done';
  if (key === 'queued') return job.status === 'queued' ? 'current' : 'done';
  if (key === 'fetch') {
    if (completed.has('fetch') || completed.has('extract')) return 'done';
    return job.stage === 'fetch' && job.status === 'running' ? 'current' : 'pending';
  }
  if (key === 'extract') {
    if (completed.has('extract')) return 'done';
    return job.stage === 'extract' && job.status === 'running' ? 'current' : 'pending';
  }
  if (key === 'knowledge') {
    if (completed.has('knowledge')) return 'done';
    return job.stage === 'knowledge' && job.status === 'running' ? 'current' : 'pending';
  }
  return 'pending';
}

export function TaskDetailPage({
  api,
  jobId,
  jobs,
  busyJobs,
  canManageCookies = false,
  onJobAction,
}: TaskDetailPageProps) {
  const cached = jobs.find((j) => j.id === jobId) || null;
  const [fetched, setFetched] = useState<JobItem | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(!cached);

  const matchedFetched = fetched && fetched.id === jobId ? fetched : null;
  const job = matchedFetched || cached;

  useEffect(() => {
    const controller = new AbortController();
    setFetched(null);
    setLoading(!cached);
    setError('');
    api
      .getJob(jobId, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) {
          setFetched(data);
          setLoading(false);
        }
      })
      .catch((err: Error) => {
        if (!controller.signal.aborted && err.name !== 'AbortError') {
          setError(err.message || '无法读取任务详情。');
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [api, jobId]);

  if (loading && !job) {
    return (
      <section>
        <PageHeading
          title="任务详情"
          action={
            <a className="button quiet" href="#/tasks">
              <Icon name="back" />
              返回列表
            </a>
          }
        />
        <LoadingState message="正在读取任务状态…" />
      </section>
    );
  }

  if (error && !job) {
    return (
      <section>
        <PageHeading
          title="任务详情"
          action={
            <a className="button quiet" href="#/tasks">
              <Icon name="back" />
              返回列表
            </a>
          }
        />
        <ErrorState message={error} />
      </section>
    );
  }

  if (!job) return null;

  const active = isActiveJob(job) && job.stage !== 'deleting';
  const busy = busyJobs.has(job.id);

  return (
    <section>
      <PageHeading
        title="任务详情"
        subtitle="实时跟踪视频提取与笔记合成阶段，完成后即可进入阅读器。"
        action={
          <a className="button quiet" href="#/tasks">
            <Icon name="back" />
            返回列表
          </a>
        }
      />

      <div className="panel task-detail">
        <div className="section-head">
          <div>
            <p className="section-kicker mono">JOB · {job.id.slice(0, 8)}</p>
            <h2>{jobTitle(job)}</h2>
          </div>
          <StatusBadge job={job} />
        </div>

        <p className="muted small">
          提交于 <span className="mono">{formatTime(job.created_at)}</span> · 尝试次数{' '}
          <span className="mono">{job.attempts}</span>
        </p>

        <ol className="steps" aria-label="处理阶段">
          {(job.source_type === 'url' ? URL_STEPS : UPLOAD_STEPS).map((s) => {
            const state = stepState(job, s.key);
            return (
              <li key={s.key} className={state}>
                <span className="step-dot" aria-hidden="true">
                  {state === 'done' ? <Icon name="check" /> : null}
                </span>
                <span>{s.label}</span>
              </li>
            );
          })}
        </ol>

        <div className="status-explanation">{stageLabel(job)}</div>

        <div className="job-actions">
          {job.status === 'succeeded' && (
            <a className="button primary" href={`#/read/${encodeURIComponent(job.id)}`}>
              阅读笔记
            </a>
          )}
          {job.status === 'failed' && job.error_code === 'URL_AUTH_REQUIRED' && canManageCookies && (
            <a className="button primary" href="#/settings">
              去设置页配置 Cookie
            </a>
          )}
          {active && (
            <button
              type="button"
              className="button"
              disabled={busy}
              onClick={() => onJobAction(job, 'cancel')}
            >
              取消
            </button>
          )}
          {job.stage !== 'deleting' && (
            <button
              type="button"
              className="button danger"
              disabled={busy}
              onClick={() => onJobAction(job, 'delete')}
            >
              删除
            </button>
          )}
        </div>
      </div>
    </section>
  );
}
