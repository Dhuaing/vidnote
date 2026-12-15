import { useState } from 'react';
import { PageHeading } from '../components/Common';
import { Icon } from '../components/Icons';
import { formatBytes } from '../lib/format';
import type { SessionInfo, UploadProgress } from '../lib/types';

interface NewAnalysisPageProps {
  session: SessionInfo | null;
  file: File | null;
  fileProblem: string;
  uploadBusy: boolean;
  upload: UploadProgress;
  demo?: boolean;
  onChooseFile: (file: File | null) => void;
  onStartUpload: () => void;
  onTrySampleUpload?: () => void;
  onStopUpload: () => void;
}

export function NewAnalysisPage({
  session,
  file,
  fileProblem,
  uploadBusy,
  upload,
  demo = false,
  onChooseFile,
  onStartUpload,
  onTrySampleUpload,
  onStopUpload,
}: NewAnalysisPageProps) {
  const [dragging, setDragging] = useState(false);
  const paused = Boolean(session?.capabilities.submissions_paused);
  const canStart = Boolean(file) && !fileProblem && !uploadBusy && !paused;

  return (
    <section>
      <PageHeading
        title="新建分析"
        subtitle="上传单段 MP4 或 MOV 视频，后台将自动完成转写、画面提取与经验整理。"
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
        </div>

        <aside className="panel upload-guide" aria-label="处理流程与隐私说明">
          <p className="section-kicker">处理流程</p>
          <h2>从视频到可核对笔记</h2>
          <ol className="guide-list">
            <li>
              <strong>安全校验与隔离存储</strong>
              <p>核验容器签名与体积限制，以随机编号保存在私有目录，不留原始文件名。</p>
            </li>
            <li>
              <strong>语音转写与画面文字提取</strong>
              <p>本地隔离进程运行语音识别与关键帧 OCR，转写完成后原始视频按期自动清理。</p>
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
              。转写与画面文字将发送至该服务用于归纳笔记；你的 API Key 仅由后台 Worker 读取，不会进入网页或数据库。
            </p>
          </div>
        </aside>
      </div>
    </section>
  );
}
