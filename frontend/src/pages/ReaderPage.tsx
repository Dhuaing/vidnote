import { useEffect, useMemo, useState } from 'react';
import { EmptyState, ErrorState, LoadingState, PageHeading } from '../components/Common';
import { Icon } from '../components/Icons';
import { formatTimestamp } from '../lib/format';
import { parseMarkdown } from '../lib/markdown';
import type { DvaApi, JobResult } from '../lib/types';

interface ReaderPageProps {
  api: DvaApi;
  jobId: string;
  onNotify: (message: string, kind?: 'success' | 'error' | 'info') => void;
}

export function ReaderPage({ api, jobId, onNotify }: ReaderPageProps) {
  const [result, setResult] = useState<JobResult | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [sourcesOpen, setSourcesOpen] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [reloadTick, setReloadTick] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError('');
    setResult(null);
    api
      .getResult(jobId, controller.signal)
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
  }, [api, jobId, reloadTick]);

  const parsed = useMemo(() => (result ? parseMarkdown(result.markdown) : null), [result]);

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
    setExporting(true);
    try {
      const blob = await api.export(jobId);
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

  if (loading) {
    return (
      <section className="reader-page">
        <PageHeading
          title="学习笔记"
          subtitle="按章节阅读，需要时核对原文。"
          action={
            <a className="button quiet" href="#/library">
              <Icon name="back" />
              返回知识库
            </a>
          }
        />
        <LoadingState message="正在打开学习手册…" />
      </section>
    );
  }

  if (error || !result || !parsed) {
    return (
      <section className="reader-page">
        <PageHeading
          title="学习笔记"
          subtitle="结果未能打开。"
          action={
            <a className="button quiet" href="#/library">
              <Icon name="back" />
              返回知识库
            </a>
          }
        />
        <ErrorState message={error || '笔记内容不可用。'} onRetry={() => setReloadTick((n) => n + 1)} />
      </section>
    );
  }

  return (
    <section className={`reader-page${sourcesOpen ? ' sources-open' : ''}`}>
      <PageHeading
        title={parsed.title}
        subtitle="由视频材料整理；原文依据用于核对，时间点仅在可靠定位时显示。"
        action={
          <div className="reader-toolbar">
            <a className="button quiet" href="#/library">
              <Icon name="back" />
              返回知识库
            </a>
            <button type="button" className="button" onClick={handleCopy}>
              <Icon name="copy" />
              复制 Markdown
            </button>
            <button
              id="download"
              type="button"
              className="button"
              disabled={exporting}
              onClick={handleDownload}
            >
              <Icon name="download" />
              导出 Markdown
            </button>
            <button
              type="button"
              className={`button${sourcesOpen ? ' primary' : ''}`}
              aria-expanded={sourcesOpen}
              aria-controls="source-panel"
              onClick={() => setSourcesOpen((prev) => !prev)}
            >
              <Icon name="source" />
              原文依据
            </button>
          </div>
        }
      />

      <div className="reader-layout">
        <nav className="reader-toc" aria-label="笔记目录">
          <p className="section-kicker">本篇目录</p>
          {parsed.headings.length === 0 ? (
            <p className="muted small">这篇笔记暂无章节标题。</p>
          ) : (
            parsed.headings.map((item) => (
              <a
                key={item.id}
                href={`#/read/${encodeURIComponent(jobId)}`}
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

        <div className="reading-surface">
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
                  <a className="button" href={`#/tasks/${encodeURIComponent(jobId)}`}>
                    查看任务
                  </a>
                }
              />
            </div>
          )}
        </div>

        <aside className="source-panel" id="source-panel" aria-labelledby="source-heading">
          <div className="section-head">
            <h2 id="source-heading">原文依据</h2>
            <button type="button" className="button quiet" onClick={() => setSourcesOpen(false)}>
              收起
            </button>
          </div>
          <ul className="sources" id="sources">
            {result.points.length === 0 ? (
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
      </div>
    </section>
  );
}
