import { useState } from 'react';
import { EmptyState, LoadingState } from '../components/Common';
import { Icon } from '../components/Icons';
import { formatBytes, isActiveJob, jobTitle, relativeTime, statusLabel } from '../lib/format';
import type { JobItem, UploadProgress } from '../lib/types';

interface OverviewPageProps {
  jobs: JobItem[];
  jobsState: 'loading' | 'ready' | 'error';
  file: File | null;
  fileProblem: string;
  uploadBusy: boolean;
  upload: UploadProgress;
  paused: boolean;
  demo?: boolean;
  onChooseFile: (file: File | null) => void;
  onStartUpload: () => void;
  onTrySampleUpload?: () => void;
  onStopUpload: () => void;
}

export function OverviewPage({
  jobs,
  jobsState,
  file,
  fileProblem,
  uploadBusy,
  upload,
  paused,
  demo = false,
  onChooseFile,
  onStartUpload,
  onTrySampleUpload,
  onStopUpload,
}: OverviewPageProps) {
  const [dragging, setDragging] = useState(false);

  const completed = jobs.filter((j) => j.status === 'succeeded');
  const active = jobs.filter((j) => isActiveJob(j) && j.stage !== 'deleting');
  const latest = completed[0];
  const recent = jobs.slice(0, 4);
  const canStart = Boolean(file) && !fileProblem && !uploadBusy && !paused;

  return (
    <section className="overview-studio">
      <header className="studio-opener">
        <div>
          <h1 tabIndex={-1}>学习工作台</h1>
          <p className="muted">
            把经验视频沉淀为可回溯的知识手册 · 已收录 {completed.length} 篇笔记
            {active.length > 0 ? `，${active.length} 个任务整理中` : ''}
          </p>
        </div>
        <a className="button quiet" href="#/library">
          <span>进入书房</span>
          <Icon name="chevronRight" />
        </a>
      </header>

      <div className="asymmetric-studio">
        <div className="studio-hero-col">
          {latest ? (
            <article className="hero-focus-card">
              <div className="hero-focus-top">
                <span className="focus-pill">
                  <span className="focus-pill-dot" aria-hidden="true" />
                  最近完成 · 可回溯原文
                </span>
                <span className="muted small mono">{relativeTime(latest.created_at)}</span>
              </div>

              <h2 className="hero-focus-title">{jobTitle(latest)}</h2>
              <p className="hero-focus-desc">
                已提炼核心方法与结构化章节，每一条要点均附带原始语音转写与时间戳依据，可随时对照核验或导出为 Markdown。
              </p>

              <div className="hero-chapter-strip" aria-hidden="true">
                <span>章节精读</span>
                <span>原文引用核对</span>
                <span>Markdown 导出</span>
              </div>

              <div className="hero-focus-actions">
                <a
                  className="button primary pill"
                  href={`#/read/${encodeURIComponent(latest.id)}`}
                >
                  <span>继续阅读</span>
                  <Icon name="chevronRight" />
                </a>
                <a className="button pill" href={`#/tasks/${encodeURIComponent(latest.id)}`}>
                  任务详情
                </a>
              </div>
            </article>
          ) : (
            <article className="hero-focus-card is-welcome">
              <div className="hero-focus-top">
                <span className="focus-pill">
                  <span className="focus-pill-dot" aria-hidden="true" />
                  私有学习空间已就绪
                </span>
              </div>
              <h2 className="hero-focus-title">上传第一段经验视频</h2>
              <p className="hero-focus-desc">
                支持 MP4 或 MOV（200MiB 以内）。系统会在隔离环境中完成语音转写、画面文字提取与结构化笔记归纳，成果仅属于你的私有空间。
              </p>
              <div className="hero-focus-actions">
                <a className="button primary pill" href="#/new">
                  <Icon name="plus" />
                  <span>上传视频开始分析</span>
                </a>
                <a className="button pill" href="#/settings">
                  阅读与模型设置
                </a>
              </div>
            </article>
          )}
        </div>

        <div className="studio-side-col">
          <div className="panel quick-drop-card">
            <div className="section-head">
              <h2>快速投递视频</h2>
              <a className="text-link small" href="#/new">
                流程说明
              </a>
            </div>

            {paused && (
              <p className="guard-alert" role="status">
                平台已暂停接收新任务：现在无法提交新视频。已有笔记仍可阅读与导出，恢复后即可继续。
              </p>
            )}

            <div
              className={`mini-dropzone${dragging ? ' dragging' : ''}`}
              onDragOver={(e) => {
                e.preventDefault();
                setDragging(true);
              }}
              onDragLeave={() => setDragging(false)}
              onDrop={(e) => {
                e.preventDefault();
                setDragging(false);
                if (paused) return;
                const dropped = e.dataTransfer.files?.[0];
                if (dropped) onChooseFile(dropped);
              }}
            >
              <input
                type="file"
                accept=".mp4,.mov,video/mp4,video/quicktime"
                disabled={uploadBusy || paused}
                aria-label="快速选择视频文件"
                onChange={(e) => {
                  onChooseFile(e.target.files?.[0] || null);
                  e.currentTarget.value = '';
                }}
              />
              <span className="mini-drop-icon" aria-hidden="true">
                <Icon name="upload" />
              </span>
              <strong>{file ? file.name : '拖入或点击选择 MP4 / MOV'}</strong>
              <span className="muted small">
                {file ? (
                  <span className="mono">{formatBytes(file.size)}</span>
                ) : (
                  '单文件不超过 200MiB'
                )}
              </span>
            </div>

            {file && fileProblem && (
              <p className="field-error" role="alert">
                {fileProblem}
              </p>
            )}

            {uploadBusy ? (
              <div className="quick-upload-bar">
                <div className="section-head">
                  <span className="small muted">
                    {upload.phase === 'confirming'
                      ? '正在确认接收…'
                      : `上传中 · ${upload.percent}%`}
                  </span>
                  <button type="button" className="button quiet" onClick={onStopUpload}>
                    停止
                  </button>
                </div>
                <progress max={100} value={upload.percent} />
              </div>
            ) : file ? (
              <button
                type="button"
                className="button primary pill full-width"
                disabled={!canStart}
                onClick={onStartUpload}
              >
                开始分析这段视频
              </button>
            ) : (
              demo &&
              onTrySampleUpload &&
              !paused && (
                <button
                  type="button"
                  className="button quiet pill full-width"
                  onClick={onTrySampleUpload}
                >
                  没有本地视频？一键试传示例视频
                </button>
              )
            )}
          </div>

          <div className="panel recent-shelf-card">
            <div className="section-head">
              <h2>最近收录</h2>
              <a className="text-link small" href="#/tasks">
                全部任务
              </a>
            </div>

            {jobsState === 'loading' && jobs.length === 0 ? (
              <LoadingState message="正在同步记录…" />
            ) : recent.length === 0 ? (
              <EmptyState
                title="暂无分析记录"
                description="投递一段视频后，这里会展示处理进度与笔记入口。"
                symbol="doc"
              />
            ) : (
              <ul className="recent-list">
                {recent.map((job) => {
                  const href =
                    job.status === 'succeeded'
                      ? `#/read/${encodeURIComponent(job.id)}`
                      : `#/tasks/${encodeURIComponent(job.id)}`;
                  return (
                    <li key={job.id}>
                      <a href={href} className="recent-row">
                        <span className={`status-dot ${job.status}`} aria-hidden="true" />
                        <span className="recent-row-title">{jobTitle(job)}</span>
                        <span className="recent-row-meta muted small">
                          {job.status === 'succeeded'
                            ? relativeTime(job.created_at)
                            : statusLabel(job)}
                        </span>
                        <Icon name="chevronRight" className="recent-row-arrow" />
                      </a>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        </div>
      </div>
    </section>
  );
}
