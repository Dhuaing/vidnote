import { useState } from 'react';
import { PageHeading } from '../components/Common';
import { Icon } from '../components/Icons';
import { formatBytes } from '../lib/format';
import type { LinkIngestMode, LinkSubmitPayload, SessionInfo, UploadProgress } from '../lib/types';

interface NewAnalysisPageProps {
  session: SessionInfo | null;
  file: File | null;
  fileProblem: string;
  uploadBusy: boolean;
  upload: UploadProgress;
  demo?: boolean;
  linkBusy?: boolean;
  onChooseFile: (file: File | null) => void;
  onStartUpload: () => void;
  onTrySampleUpload?: () => void;
  onStopUpload: () => void;
  onSubmitLink?: (payload: LinkSubmitPayload) => Promise<boolean>;
}

export function NewAnalysisPage({
  session,
  file,
  fileProblem,
  uploadBusy,
  upload,
  demo = false,
  linkBusy = false,
  onChooseFile,
  onStartUpload,
  onTrySampleUpload,
  onStopUpload,
  onSubmitLink,
}: NewAnalysisPageProps) {
  const [dragging, setDragging] = useState(false);
  const urlEnabled = session?.capabilities.url_ingest !== false && Boolean(onSubmitLink);
  const collectionCap = session?.capabilities.collection_max_videos ?? null;
  const [sourceTab, setSourceTab] = useState<'upload' | 'link'>('upload');
  const [linkText, setLinkText] = useState('');
  const [linkMode, setLinkMode] = useState<LinkIngestMode>('single');
  const [maxVideosText, setMaxVideosText] = useState('');

  const paused = Boolean(session?.capabilities.submissions_paused);
  const canStart = Boolean(file) && !fileProblem && !uploadBusy && !paused;
  const parsedMax = maxVideosText.trim() ? Number(maxVideosText.trim()) : null;
  const maxError =
    linkMode === 'collection' && parsedMax !== null
      ? !Number.isInteger(parsedMax) || parsedMax < 1
        ? '采集条数上限必须为正整数。'
        : collectionCap !== null && parsedMax > collectionCap
          ? `公网托管模式单次最多采集 ${collectionCap} 条视频。`
          : ''
      : '';
  const canSubmitLink =
    Boolean(linkText.trim()) && !maxError && !linkBusy && !paused && Boolean(onSubmitLink);

  async function handleLinkSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!canSubmitLink || !onSubmitLink) return;
    const ok = await onSubmitLink({
      text: linkText.trim(),
      mode: linkMode,
      max_videos: linkMode === 'collection' ? parsedMax : null,
    });
    if (ok) {
      setLinkText('');
      setMaxVideosText('');
    }
  }

  return (
    <section>
      <PageHeading
        title="新建分析"
        subtitle="上传单段 MP4 / MOV 视频，或粘贴抖音、B 站、YouTube 等平台链接直接抓取并整理为可核验笔记。"
        action={
          <a className="button quiet" href="#/tasks">
            查看任务列表
          </a>
        }
      />

      <div className="upload-layout">
        <div className="panel upload-panel">
          {paused && (
            <p className="guard-alert" role="status">
              平台已暂停接收新任务：当前无法开始新的分析。已有笔记仍可阅读与导出，服务恢复后本页会自动放行。
            </p>
          )}

          {urlEnabled && (
            <div className="ingest-tabs" role="tablist" aria-label="选择视频来源方式">
              <button
                type="button"
                role="tab"
                aria-selected={sourceTab === 'upload'}
                className={`ingest-tab${sourceTab === 'upload' ? ' active' : ''}`}
                onClick={() => setSourceTab('upload')}
              >
                本地视频上传
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={sourceTab === 'link'}
                className={`ingest-tab${sourceTab === 'link' ? ' active' : ''}`}
                onClick={() => setSourceTab('link')}
              >
                粘贴视频链接
              </button>
            </div>
          )}

          {sourceTab === 'upload' || !urlEnabled ? (
            <>
              <div
                className={`dropzone${dragging ? ' dragging' : ''}`}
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
                  id="video"
                  type="file"
                  accept=".mp4,.mov,video/mp4,video/quicktime"
                  disabled={uploadBusy || paused}
                  aria-label="选择要分析的视频文件"
                  onChange={(e) => {
                    onChooseFile(e.target.files?.[0] || null);
                    e.currentTarget.value = '';
                  }}
                />
                <span className="upload-symbol" aria-hidden="true">
                  <Icon name="upload" />
                </span>
                <strong>点击选择视频，或拖拽文件到这里</strong>
                <span className="muted small">仅支持 MP4 / MOV 格式，单文件不超过 200MiB</span>
              </div>

              <p className="file-name">
                {file ? (
                  <>
                    已选择：<strong>{file.name}</strong>（<span className="mono">{formatBytes(file.size)}</span>）
                  </>
                ) : (
                  '尚未选择文件；原始文件名不会上传到服务器。'
                )}
              </p>

              <p id="file-error" className="field-error" role="alert">
                {file ? fileProblem : ''}
              </p>

              <button
                id="start"
                type="button"
                className="button primary"
                disabled={!canStart}
                onClick={onStartUpload}
              >
                {uploadBusy ? '正在传输视频…' : '开始分析'}
              </button>

              {demo && onTrySampleUpload && !uploadBusy && !paused && (
                <button type="button" className="button quiet" onClick={onTrySampleUpload}>
                  没有本地视频？一键试传示例视频
                </button>
              )}

              {uploadBusy && (
                <div className="transfer">
                  <div className="section-head">
                    <span className="muted">
                      {upload.phase === 'confirming'
                        ? '已传完，正在校验文件并提交后台任务…'
                        : `正在上传 · ${upload.percent}%`}
                    </span>
                    <button type="button" className="button quiet" onClick={onStopUpload}>
                      停止上传
                    </button>
                  </div>
                  <progress max={100} value={upload.percent} />
                </div>
              )}
            </>
          ) : (
            <form className="link-ingest-form" onSubmit={handleLinkSubmit}>
              <div className="link-mode-row" role="radiogroup" aria-label="链接采集模式">
                <label className={`mode-chip${linkMode === 'single' ? ' active' : ''}`}>
                  <input
                    type="radio"
                    name="new-link-mode"
                    checked={linkMode === 'single'}
                    onChange={() => setLinkMode('single')}
                    disabled={linkBusy || paused}
                  />
                  <span>单条视频</span>
                </label>
                <label className={`mode-chip${linkMode === 'collection' ? ' active' : ''}`}>
                  <input
                    type="radio"
                    name="new-link-mode"
                    checked={linkMode === 'collection'}
                    onChange={() => setLinkMode('collection')}
                    disabled={linkBusy || paused}
                  />
                  <span>主页 / 合集批量</span>
                </label>
              </div>

              <label className="field-label" htmlFor="link-url-input">
                视频链接或分享文案
              </label>
              <textarea
                id="link-url-input"
                className="link-textarea"
                rows={4}
                disabled={linkBusy || paused}
                placeholder={
                  linkMode === 'single'
                    ? '粘贴 B 站、YouTube、抖音分享口令或公开视频链接（自动提取其中的 https:// 地址）'
                    : '粘贴博主主页、播放列表或合集链接（支持 B 站空间/合集、YouTube 频道/列表等）'
                }
                value={linkText}
                onChange={(e) => setLinkText(e.target.value)}
              />

              {linkMode === 'collection' && (
                <div className="link-limit-row">
                  <label className="field-label" htmlFor="link-max-videos">
                    最多采集条数（可选）
                  </label>
                  <input
                    id="link-max-videos"
                    type="number"
                    min={1}
                    max={collectionCap ?? undefined}
                    className="link-limit-input"
                    disabled={linkBusy || paused}
                    placeholder={
                      collectionCap !== null
                        ? `默认 ${collectionCap} 条（公网上限 ${collectionCap} 条）`
                        : '留空 = 不设上限，全量入队'
                    }
                    value={maxVideosText}
                    onChange={(e) => setMaxVideosText(e.target.value)}
                  />
                  <p className="muted small">
                    {collectionCap !== null
                      ? `当前为托管模式：单次主页/合集上限 ${collectionCap} 条，并受当前并发槽位与账户额度约束。`
                      : '当前为自部署模式：主页/合集采集默认不设条数上限，后台 Worker 会依次排队处理。'}
                  </p>
                </div>
              )}

              <p className="field-error" role="alert">
                {maxError}
              </p>

              <button
                type="submit"
                className="button primary pill full-width"
                disabled={!canSubmitLink}
              >
                {linkBusy
                  ? linkMode === 'collection'
                    ? '正在解析合集视频列表…'
                    : '正在校验并提交链接…'
                  : linkMode === 'collection'
                    ? '解析并加入分析队列'
                    : '读取链接并开始分析'}
              </button>

              {demo && !linkBusy && !paused && (
                <button
                  type="button"
                  className="button quiet pill full-width"
                  onClick={() =>
                    setLinkText(
                      linkMode === 'collection'
                        ? 'https://space.bilibili.com/12345678'
                        : '4.82 复制打开抖音，看看【工作流演示】 https://v.douyin.com/demo123/ ',
                    )
                  }
                >
                  填入示例链接体验
                </button>
              )}
            </form>
          )}
        </div>

        <aside className="panel upload-guide" aria-label="处理流程与隐私说明">
          <p className="section-kicker">处理流程</p>
          <h2>从视频到可核对笔记</h2>
          <ol className="guide-list">
            <li>
              <strong>安全校验与隔离存储</strong>
              <p>核验链接公网边界（防内网 SSRF）或视频容器签名，以随机编号保存在私有隔离目录。</p>
            </li>
            <li>
              <strong>抓取、语音转写与画面提取</strong>
              <p>后台隔离进程运行视频抓取、语音识别与关键帧 OCR，转写完成后原始视频按期自动清理。</p>
            </li>
            <li>
              <strong>经验提炼与原文溯源</strong>
              <p>按方法、问题解法与判断整理成手册，并附可核对的原文引句与时间点。</p>
            </li>
          </ol>

          <div className="privacy-note">
            <Icon name="lock" />
            <p>
              当前模型服务：<strong>{session?.model_provider || '已配置的模型服务'}</strong>
              。部分平台（如抖音登录风控视频）需在自部署配置只读 Cookie 文件，或下载后改用本地上传。
            </p>
          </div>
        </aside>
      </div>
    </section>
  );
}
