import { useCallback, useEffect, useRef, useState, type MutableRefObject } from 'react';
import { ApiError } from '../lib/api';
import type { VidNoteApi, JobItem, UploadProgress } from '../lib/types';

export function validateFile(file: File | null): string {
  if (!file) return '请选择一个视频。';
  const ext = (file.name.split('.').pop() || '').toLowerCase();
  if (!['mp4', 'mov'].includes(ext)) return '仅支持 MP4 或 MOV 视频。';
  if (file.size === 0) return '文件为空，请重新选择。';
  if (file.size > 200 * 1024 * 1024) return '文件超过 200MiB，请选择更小的视频。';
  return '';
}

/** Surface the server-provided reset time (T4.3 `details`) instead of dropping it. */
export function withResetHint(message: string, details?: Record<string, unknown>): string {
  const resets = details?.resets_at;
  if (typeof resets !== 'string') return message;
  const when = new Date(resets);
  if (Number.isNaN(when.getTime())) return message;
  return `${message}（额度将于 ${when.toLocaleString('zh-CN', { hour12: false })} 重置）`;
}

interface UseUploadOptions {
  api: VidNoteApi;
  demo: boolean;
  expired: boolean;
  epochRef: MutableRefObject<number>;
  queuedRefreshRef: MutableRefObject<boolean>;
  reloadJobs: () => Promise<void>;
  navigate: (path: string) => void;
  notify: (message: string, kind?: 'success' | 'error' | 'info') => void;
}

export function useUpload({
  api,
  demo,
  expired,
  epochRef,
  queuedRefreshRef,
  reloadJobs,
  navigate,
  notify,
}: UseUploadOptions) {
  const [file, setFile] = useState<File | null>(null);
  const [requestKey, setRequestKey] = useState('');
  const [uploadBusy, setUploadBusy] = useState(false);
  const [upload, setUpload] = useState<UploadProgress>({ phase: 'idle', percent: 0 });
  const uploadControllerRef = useRef<AbortController | null>(null);

  useEffect(() => {
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      if (uploadBusy) {
        event.preventDefault();
        event.returnValue = '';
      }
    };
    window.addEventListener('beforeunload', onBeforeUnload);
    return () => window.removeEventListener('beforeunload', onBeforeUnload);
  }, [uploadBusy]);

  const handleChooseFile = useCallback(
    (selected: File | null) => {
      if (uploadBusy) return;
      setFile(selected);
      setRequestKey(crypto.randomUUID());
      setUpload({ phase: 'idle', percent: 0 });
    },
    [uploadBusy],
  );

  const handleStartUpload = useCallback(
    async (chosenFile?: File | null) => {
      const target = chosenFile ?? file;
      if (uploadBusy || expired) return;
      const problem = validateFile(target);
      if (problem || !target) {
        notify(problem || '请选择一个视频。', 'error');
        return;
      }
      setUploadBusy(true);
      setUpload({ phase: 'transferring', percent: 0 });
      const controller = new AbortController();
      uploadControllerRef.current = controller;
      try {
        const job: JobItem = await api.upload(
          target,
          requestKey || crypto.randomUUID(),
          (progress) => {
            setUpload({
              phase: progress.percent === 100 ? 'confirming' : 'transferring',
              ...progress,
            });
          },
          controller.signal,
        );
        setFile(null);
        setUpload({ phase: 'done', percent: 100 });
        epochRef.current += 1;
        queuedRefreshRef.current = true;
        await reloadJobs();
        navigate(`/tasks/${job.id}`);
        notify(demo ? '演示任务已提交，没有发送真实文件。' : '视频已接收，分析会在后台继续。');
      } catch (err) {
        const isAbort = err instanceof DOMException && err.name === 'AbortError';
        setUpload((prev) => ({ ...prev, phase: isAbort ? 'idle' : 'error' }));
        notify(
          isAbort
            ? '已停止上传；已接收的任务可在列表中取消。'
            : err instanceof ApiError
              ? withResetHint(err.message, err.details)
              : err instanceof Error
                ? err.message
                : '上传失败，请重试。',
          isAbort ? 'info' : 'error',
        );
        await reloadJobs();
      } finally {
        setUploadBusy(false);
        uploadControllerRef.current = null;
      }
    },
    [api, demo, epochRef, expired, file, navigate, notify, queuedRefreshRef, reloadJobs, requestKey, uploadBusy],
  );

  const abortUpload = useCallback(() => {
    uploadControllerRef.current?.abort();
  }, []);

  return {
    file,
    fileProblem: file ? validateFile(file) : '',
    uploadBusy,
    upload,
    handleChooseFile,
    handleStartUpload,
    abortUpload,
  };
}
