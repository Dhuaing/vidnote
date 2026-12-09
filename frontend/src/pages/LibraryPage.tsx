import { EmptyState, LoadingState, PageHeading } from '../components/Common';
import { Icon } from '../components/Icons';
import { formatTime, jobTitle } from '../lib/format';
import type { JobItem } from '../lib/types';

interface LibraryPageProps {
  jobs: JobItem[];
  jobsState: 'loading' | 'ready' | 'error';
  query: string;
  onQueryChange: (q: string) => void;
}

export function LibraryPage({ jobs, jobsState, query, onQueryChange }: LibraryPageProps) {
  const notebooks = jobs.filter((j) => j.status === 'succeeded');
  const q = query.trim().toLowerCase();
  const visible = q
    ? notebooks.filter(
        (j) => jobTitle(j).toLowerCase().includes(q) || j.id.toLowerCase().includes(q),
      )
    : notebooks;

  return (
    <section>
      <PageHeading
        title="我的知识库"
        subtitle="每一篇学习笔记都来自你私有空间内的视频分析，可按章节阅读、导出与回溯原文。"
        action={
          <a className="button primary" href="#/new">
            <Icon name="plus" />
            新建分析
          </a>
        }
      />

      {notebooks.length > 0 && (
        <div className="library-search">
          <div className="search-field">
            <Icon name="search" />
            <input
              type="search"
              aria-label="搜索我的知识库"
              placeholder="按笔记标题或编号检索…"
              value={query}
              onChange={(e) => onQueryChange(e.target.value)}
            />
          </div>
        </div>
      )}

      {jobsState === 'loading' && notebooks.length === 0 ? (
        <LoadingState message="正在打开知识库…" />
      ) : notebooks.length === 0 ? (
        <div className="panel">
          <EmptyState
            title="知识库还是空的"
            description="完成第一段视频分析后，结构化的学习手册会自动收录在这里。"
            action={
              <a className="button primary" href="#/new">
                上传第一段视频
              </a>
            }
          />
        </div>
      ) : visible.length === 0 ? (
        <div className="panel">
          <EmptyState
            title="没有匹配的笔记"
            description="换个关键词试试，或清空搜索框查看全部笔记。"
            action={
              <button type="button" className="button" onClick={() => onQueryChange('')}>
                显示全部
              </button>
            }
            symbol="search"
          />
        </div>
      ) : (
        <div className="notebook-list">
          {visible.map((job) => (
            <article key={job.id} className="notebook">
              <span className="document-icon" aria-hidden="true">
                <Icon name="book" />
              </span>
              <div>
                <h2>
                  <a href={`#/read/${encodeURIComponent(job.id)}`}>{jobTitle(job)}</a>
                </h2>
                <p className="muted small">
                  整理完成于 <span className="mono">{formatTime(job.created_at)}</span> · 可核对原文引句与导出 Markdown
                </p>
              </div>
              <a className="button primary" href={`#/read/${encodeURIComponent(job.id)}`}>
                开始阅读
              </a>
            </article>
          ))}
        </div>
      )}
    </section>
  );
}
