import { EmptyState, JobRow, LoadingState, PageHeading } from '../components/Common';
import { Icon } from '../components/Icons';
import { jobTitle } from '../lib/format';
import type { JobItem } from '../lib/types';

interface TasksPageProps {
  jobs: JobItem[];
  jobsState: 'loading' | 'ready' | 'error';
  query: string;
  statusFilter: string;
  busyJobs: Set<string>;
  onQueryChange: (q: string) => void;
  onStatusChange: (status: string) => void;
  onJobAction: (job: JobItem, action: 'cancel' | 'delete') => void;
}

export function TasksPage({
  jobs,
  jobsState,
  query,
  statusFilter,
  busyJobs,
  onQueryChange,
  onStatusChange,
  onJobAction,
}: TasksPageProps) {
  const normalized = query.trim().toLowerCase();
  const statusTabs = [
    { value: 'all', label: '全部' },
    { value: 'running', label: '处理中' },
    { value: 'succeeded', label: '已完成' },
    { value: 'failed', label: '分析失败' },
    { value: 'cancelled', label: '已取消' },
  ];
  const filtered = jobs.filter((job) => {
    if (statusFilter !== 'all') {
      if (statusFilter === 'running') {
        if (!['queued', 'running', 'retrying'].includes(job.status)) return false;
      } else if (job.status !== statusFilter) {
        return false;
      }
    }
    if (!normalized) return true;
    return (
      jobTitle(job).toLowerCase().includes(normalized) ||
      job.id.toLowerCase().includes(normalized)
    );
  });

  return (
    <section>
      <PageHeading
        title="分析任务"
        subtitle="查看后台队列进度，随时取消进行中的任务或彻底清理视频与笔记。"
        action={
          <a className="button primary pill" href="#/new">
            <Icon name="plus" />
            新建分析
          </a>
        }
      />

      <div className="panel">
        <div className="filter-bar">
          <div className="search-field">
            <Icon name="search" />
            <input
              type="search"
              aria-label="搜索分析任务"
              placeholder="按标题或任务编号搜索…"
              value={query}
              onChange={(e) => onQueryChange(e.target.value)}
            />
          </div>
          <div className="status-pills" role="group" aria-label="快速按状态筛选">
            {statusTabs.map((tab) => (
              <button
                key={tab.value}
                type="button"
                className={`status-pill${statusFilter === tab.value ? ' active' : ''}`}
                aria-pressed={statusFilter === tab.value}
                onClick={() => onStatusChange(tab.value)}
              >
                {tab.label}
              </button>
            ))}
          </div>
          <select
            className="status-select"
            aria-label="按任务状态筛选"
            value={statusFilter}
            onChange={(e) => onStatusChange(e.target.value)}
          >
            <option value="all">全部状态</option>
            <option value="running">处理中</option>
            <option value="succeeded">已完成</option>
            <option value="failed">分析失败</option>
            <option value="cancelled">已取消</option>
          </select>
        </div>

        {jobsState === 'loading' && jobs.length === 0 ? (
          <LoadingState message="正在读取任务列表…" />
        ) : jobs.length === 0 ? (
          <EmptyState
            title="暂无分析任务"
            description="点击右上角「新建分析」上传视频，后台会自动开始处理。"
            action={
              <a className="button primary" href="#/new">
                新建分析
              </a>
            }
          />
        ) : filtered.length === 0 ? (
          <EmptyState
            title="没有匹配的任务"
            description="试试清空搜索词或切换状态筛选条件。"
            action={
              <button
                type="button"
                className="button"
                onClick={() => {
                  onQueryChange('');
                  onStatusChange('all');
                }}
              >
                重置筛选
              </button>
            }
            symbol="search"
          />
        ) : (
          <>
            <ul className="jobs">
              {filtered.map((job) => (
                <JobRow
                  key={job.id}
                  job={job}
                  busy={busyJobs.has(job.id)}
                  onAction={onJobAction}
                />
              ))}
            </ul>
            <p className="list-note muted small">
              共显示 {filtered.length} / {jobs.length} 条记录（最多保留最近 50 条上传任务）。
            </p>
          </>
        )}
      </div>
    </section>
  );
}
