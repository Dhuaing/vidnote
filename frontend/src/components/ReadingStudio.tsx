import { useEffect, useMemo, useRef, useState } from 'react';
import { EmptyState, ErrorState, LoadingState } from './Common';
import { Icon } from './Icons';
import { formatTimestamp, isActiveJob, jobTitle, relativeTime, statusLabel } from '../lib/format';
import { parseMarkdown } from '../lib/markdown';
import type { VidNoteApi, JobItem, JobResult, ReadingSize } from '../lib/types';

interface ReadingStudioProps {
  mode: 'library' | 'reader';
  api: VidNoteApi;
  jobs: JobItem[];
  jobsState: 'loading' | 'ready' | 'error';
  selectedJobId: string | null;
  query: string;
  readingSize: ReadingSize;
  onQueryChange: (q: string) => void;
  onCycleReadingSize: () => void;
  onNotify: (message: string, kind?: 'success' | 'error' | 'info') => void;
}

const SIZE_LABELS: Record<ReadingSize, string> = {
  compact: '紧凑',
  normal: '标准',
  large: '大字',
};

export function ReadingStudio({
  mode,
  api,
  jobs,
  jobsState,
  selectedJobId,
  query,
  readingSize,
  onQueryChange,
  onCycleReadingSize,
  onNotify,
}: ReadingStudioProps) {
  const notebooks = useMemo(() => jobs.filter((j) => j.status === 'succeeded'), [jobs]);
  const activeJob = useMemo(
    () => jobs.find((j) => isActiveJob(j) && j.stage !== 'deleting') || null,
    [jobs],
  );

  const q = query.trim().toLowerCase();
  const visible = useMemo(
    () =>
      q
        ? notebooks.filter(
            (j) => jobTitle(j).toLowerCase().includes(q) || j.id.toLowerCase().includes(q),
          )
        : notebooks,
    [notebooks, q],
  );

  const activeNotebookId =
    mode === 'reader' ? selectedJobId : selectedJobId || notebooks[0]?.id || null;
  const activeJobMeta = notebooks.find((j) => j.id === activeNotebookId) || null;
  const articleHeadingRef = useRef<HTMLHeadingElement>(null);
  const shelfSearchRef = useRef<HTMLInputElement>(null);

  const [result, setResult] = useState<JobResult | null>(null);
  const [loading, setLoading] = useState(Boolean(activeNotebookId));
  const [error, setError] = useState('');
  const [sourcesOpen, setSourcesOpen] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [reloadTick, setReloadTick] = useState(0);

  useEffect(() => {
    setSourcesOpen(false);
    if (!activeNotebookId) {
      setResult(null);
      setLoading(false);
      setError('');
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    setError('');
    setResult(null);
    api
      .getResult(activeNotebookId, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) {
          setResult(data);
          setLoading(false);
        }
      })
      .catch((err: Error) => {
        if (!controller.signal.aborted && err.name !== 'AbortError') {
          setError(err.message || '无法加载笔记内容。');
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [api, activeNotebookId, reloadTick]);

  useEffect(() => {
    if (!sourcesOpen) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setSourcesOpen(false);
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [sourcesOpen]);

  const parsed = useMemo(() => (result ? parseMarkdown(result.markdown) : null), [result]);

  useEffect(() => {
    if (loading || !parsed || !articleHeadingRef.current) return;
    const active = document.activeElement;
    if (
      active === document.body ||
      active === null ||
      (active instanceof HTMLElement && active.classList.contains('sr-heading'))
    ) {
      if (active !== shelfSearchRef.current) {
        articleHeadingRef.current.focus({ preventScroll: true });
      }
    }
  }, [loading, parsed, activeNotebookId]);

  async function handleCopy() {
    if (!result) return;
    try {
      await navigator.clipboard.writeText(result.markdown);
      onNotify('笔记已复制到剪贴板。');
    } catch {
      onNotify('未能访问剪贴板，请选中文字手动复制。', 'error');
    }
  }

  async function handleDownload() {
    if (!activeNotebookId) return;
    setExporting(true);
    try {
      const blob = await api.export(activeNotebookId);
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = 'learning-manual.md';
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
      onNotify('已开始下载 Markdown 笔记。');
    } catch (err) {
      onNotify(err instanceof Error ? err.message : '导出失败，请重试。', 'error');
    } finally {
      setExporting(false);
    }
  }

  if (jobsState === 'loading' && notebooks.length === 0 && mode === 'library') {
    return (
      <section className="studio-empty-wrap">
        <h1 className="sr-heading" tabIndex={-1}>
          我的知识库
        </h1>
        <LoadingState message="正在打开知识库…" />
      </section>
    );
  }

  if (notebooks.length === 0 && mode === 'library') {
    return (
      <section className="studio-empty-wrap">
        <header className="studio-simple-head">
          <div>
            <h1 tabIndex={-1}>我的知识库</h1>
            <p className="muted">每一篇学习笔记都来自你私有空间内的视频分析，可按章节阅读与回溯原文。</p>
          </div>
          <a className="button primary pill" href="#/new">
            <Icon name="plus" />
            新建分析
          </a>
        </header>
        <div className="panel">
          <EmptyState
            title="知识库还是空的"
            description="完成第一段视频分析后，结构化的学习手册会自动收录在这里。"
            action={
              <a className="button primary pill" href="#/new">
                上传第一段视频
              </a>
            }
          />
        </div>
      </section>
    );
  }

  return (
    <section
      className={`reading-studio mode-${mode}${sourcesOpen ? ' sources-open' : ''}`}
      aria-label="知识库与精读空间"
    >
      <aside className="studio-shelf" aria-label="知识库目录">
        <div className="shelf-header">
          <div className="shelf-title-row">
            <span className="section-kicker">我的知识库</span>
            <span className="muted small mono">{notebooks.length} 篇</span>
          </div>
          <div className="shelf-search">
            <Icon name="search" />
            <input
              ref={shelfSearchRef}
              type="search"
              aria-label="搜索我的知识库"
              placeholder="筛选笔记…"
              value={query}
              onChange={(e) => onQueryChange(e.target.value)}
            />
          </div>
        </div>

        {activeJob && (
          <a className="shelf-whisper" href={`#/tasks/${encodeURIComponent(activeJob.id)}`}>
            <span className="whisper-dot" aria-hidden="true" />
            <span>
              {statusLabel(activeJob)}：{jobTitle(activeJob)}
            </span>
          </a>
        )}

        {visible.length === 0 ? (
          <div className="shelf-empty">
            <p className="muted small">没有匹配的笔记</p>
            <button type="button" className="button quiet" onClick={() => onQueryChange('')}>
              显示全部
            </button>
          </div>
        ) : (
          <ul className="shelf-list">
            {visible.map((job) => {
              const selected = job.id === activeNotebookId;
              return (
                <li key={job.id}>
                  <a
                    href={`#/read/${encodeURIComponent(job.id)}`}
                    className={`notebook shelf-item${selected ? ' selected' : ''}`}
                    aria-current={selected ? 'true' : undefined}
                  >
                    <strong className="shelf-item-title">{jobTitle(job)}</strong>
                    <span className="shelf-item-meta muted small">
                      <span>{relativeTime(job.created_at)}</span>
                      <span>支持溯源</span>
                    </span>
                  </a>
                </li>
              );
            })}
          </ul>
        )}
      </aside>

      <div className="studio-reader-pane">
        <div className="reader-studio-bar">
          <div className="reader-bar-left">
            <a className="button quiet mobile-back" href="#/library">
              <Icon name="back" />
              书架
            </a>
            <span className="reader-meta-pill muted small">
              {activeJobMeta
                ? `整理自视频 · ${relativeTime(activeJobMeta.created_at)}`
                : '视频知识精读'}
              {parsed?.headings.length ? ` · ${parsed.headings.length} 章节` : ''}
            </span>
          </div>

          <div className="reader-toolbar">
            <button
              type="button"
              className="button quiet"
              title="切换正文字号"
              aria-label={`当前字号${SIZE_LABELS[readingSize]}，点击切换`}
              onClick={onCycleReadingSize}
            >
              <Icon name="fontSize" />
              <span>{SIZE_LABELS[readingSize]}</span>
            </button>
            <button type="button" className="button quiet" disabled={!result} onClick={handleCopy}>
              <Icon name="copy" />
              <span>复制</span>
            </button>
            <button
              id="download"
              type="button"
              className="button quiet"
              disabled={exporting || !result}
              onClick={handleDownload}
            >
              <Icon name="download" />
              <span>导出</span>
            </button>
            <button
              type="button"
              className={`button pill${sourcesOpen ? ' primary' : ''}`}
              disabled={!result}
              aria-expanded={sourcesOpen}
              aria-controls="source-panel"
              onClick={() => setSourcesOpen((prev) => !prev)}
            >
              <Icon name="panelRight" />
              <span>原文依据</span>
            </button>
          </div>
        </div>

        {loading ? (
          <div className="studio-paper-wrap">
            <h1 className="sr-heading" tabIndex={-1}>
              {activeJobMeta ? jobTitle(activeJobMeta) : '我的知识库'}
            </h1>
            <LoadingState message="正在打开学习手册…" />
          </div>
        ) : error || !result || !parsed ? (
          <div className="studio-paper-wrap">
            <h1 className="sr-heading" tabIndex={-1}>
              学习笔记
            </h1>
            <ErrorState
              message={error || '笔记内容不可用。'}
              onRetry={() => setReloadTick((n) => n + 1)}
            />
          </div>
        ) : (
          <div className="studio-paper-grid">
            <div className="reading-surface studio-paper">
              <header className="article-header">
                <p className="section-kicker">
                  {mode === 'library' ? '我的知识库 · 精选精读' : '结构化视频笔记'}
                </p>
                <h1 ref={articleHeadingRef} tabIndex={-1}>
                  {parsed.title}
                </h1>
                <p className="article-lead muted small">
                  由视频材料整理；原文依据用于核对，时间点仅在可靠定位时显示。
                </p>
              </header>

              {result.markdown.trim() ? (
                <article className="markdown" id="manual">
                  {parsed.nodes}
                </article>
              ) : (
                <div id="manual">
                  <EmptyState
                    title="笔记内容为空"
                    description="可以返回任务页面查看状态，或重新上传材料。"
                    action={
                      activeNotebookId ? (
                        <a
                          className="button"
                          href={`#/tasks/${encodeURIComponent(activeNotebookId)}`}
                        >
                          查看任务
                        </a>
                      ) : undefined
                    }
                  />
                </div>
              )}
            </div>

            <nav className="reader-toc whisper-toc" aria-label="笔记目录">
              <p className="section-kicker">目录</p>
              {parsed.headings.length === 0 ? (
                <p className="muted small">暂无章节</p>
              ) : (
                parsed.headings.map((item) => (
                  <a
                    key={item.id}
                    href={`#/read/${encodeURIComponent(activeNotebookId || '')}`}
                    className={item.level > 2 ? 'subheading' : ''}
                    onClick={(event) => {
                      event.preventDefault();
                      const target = document.getElementById(item.id);
                      target?.scrollIntoView({ behavior: 'auto', block: 'start' });
                      target?.focus({ preventScroll: true });
                    }}
                  >
                    {item.title}
                  </a>
                ))
              )}
            </nav>
          </div>
        )}
      </div>

      {sourcesOpen && (
        <button
          type="button"
          className="drawer-backdrop"
          aria-label="关闭原文依据抽屉"
          onClick={() => setSourcesOpen(false)}
        />
      )}

      <aside className="source-panel source-drawer" id="source-panel" aria-labelledby="source-heading">
        <div className="section-head">
          <div>
            <p className="section-kicker">可回溯校验</p>
            <h2 id="source-heading">原文依据</h2>
          </div>
          <button type="button" className="button quiet" onClick={() => setSourcesOpen(false)}>
            收起
          </button>
        </div>
        <ul className="sources" id="sources">
          {!result || result.points.length === 0 ? (
            <li>
              <EmptyState
                title="暂无可展示的原文条目"
                description="这次分析未提取到具有可靠依据的条目。"
                symbol="source"
              />
            </li>
          ) : (
            result.points.map((point, index) => (
              <li key={`${point.source_label}-${index}`}>
                <strong>{point.content}</strong>
                <div>
                  <small>
                    {point.source_label || '视频'} · {formatTimestamp(point.source_t)}
                  </small>
                </div>
                {point.quote ? (
                  <blockquote>{point.quote}</blockquote>
                ) : (
                  <p className="muted small">材料未提供可定位的引句。</p>
                )}
              </li>
            ))
          )}
        </ul>
      </aside>
    </section>
  );
}
