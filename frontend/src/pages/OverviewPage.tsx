import { EmptyState, JobRow, LoadingState, PageHeading } from '../components/Common';
import { Icon } from '../components/Icons';
import { formatTime, isActiveJob, jobTitle } from '../lib/format';
import type { JobItem } from '../lib/types';

interface OverviewPageProps {
  jobs: JobItem[];
  jobsState: 'loading' | 'ready' | 'error';
  busyJobs: Set<string>;
  onJobAction: (job: JobItem, action: 'cancel' | 'delete') => void;
}

export function OverviewPage({ jobs, jobsState, busyJobs, onJobAction }: OverviewPageProps) {
  const completed = jobs.filter((j) => j.status === 'succeeded');
  const active = jobs.filter((j) => isActiveJob(j));
  const attention = jobs.filter((j) => j.status === 'failed');
  const latest = completed[0];

  return (
    <section>
      <PageHeading
        title="学习工作台"
        subtitle="把零散的经验视频沉淀成结构化手册，每一条都能回到原文核对。"
        action={
          <a className="button primary" href="#/new">
            <Icon name="plus" />
            新建分析
          </a>
        }
      />

      <div className="metrics" aria-label="学习空间统计">
        <a className="metric" href="#/library">
          <span className="metric-icon">
            <Icon name="book" />
          </span>
          <div>
            <span className="muted">已完成笔记</span>
            <strong>{completed.length}</strong>
          </div>
        </a>
        <a className="metric" href="#/tasks">
          <span className="metric-icon">
            <Icon name="clock" />
          </span>
          <div>
            <span className="muted">处理中任务</span>
            <strong>{active.length}</strong>
          </div>
        </a>
        <a className="metric" href="#/tasks?status=failed">
          <span className="metric-icon">
            <Icon name="alert" />
          </span>
          <div>
            <span className="muted">需要关注</span>
            <strong>{attention.length}</strong>
          </div>
        </a>
      </div>

      {latest ? (
        <div className="continue-panel">
          <div>
            <p className="section-kicker">继续阅读</p>
            <h2>{jobTitle(latest)}</h2>
            <p className="muted small">
              完成于 <span className="mono">{formatTime(latest.created_at)}</span> · 支持章节目录与原文依据核对
            </p>
          </div>
          <a className="button primary" href={`#/read/${encodeURIComponent(latest.id)}`}>
            开始阅读
          </a>
        </div>
      ) : (
        <div className="welcome-panel">
          <div>
            <p className="section-kicker">开始沉淀</p>
            <h2>上传第一段经验视频</h2>
            <p className="muted">
              支持 MP4 / MOV（200MiB 以内）。后台会自动完成语音转写、画面文字提取与经验整理，结果仅属于你的私有空间。
            </p>
          </div>
          <a className="button primary" href="#/new">
            选择视频
          </a>
        </div>
      )}

      <div className="panel">
        <div className="section-head">
          <h2>最近分析记录</h2>
          <a className="text-link" href="#/tasks">
            查看全部任务
          </a>
        </div>
        {jobsState === 'loading' && jobs.length === 0 ? (
          <LoadingState message="正在读取最近任务…" />
        ) : jobs.length === 0 ? (
          <EmptyState
            title="还没有分析任务"
            description="上传一段 MP4 或 MOV 视频，几分钟后即可在这里看到处理进度与结构化笔记。"
            action={
              <a className="button primary" href="#/new">
                新建分析
              </a>
            }
          />
        ) : (
          <ul className="jobs">
            {jobs.slice(0, 6).map((job) => (
              <JobRow
                key={job.id}
                job={job}
                busy={busyJobs.has(job.id)}
                onAction={onJobAction}
              />
            ))}
          </ul>
        )}
      </div>
    </section>
  );
}
