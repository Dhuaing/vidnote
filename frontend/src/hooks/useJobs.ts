import { useCallback, useEffect, useRef, useState, type MutableRefObject } from 'react';
import type { ConfirmOptions } from '../components/ConfirmDialog';
import { isActiveJob } from '../lib/format';
import type { VidNoteApi, JobItem, SessionInfo } from '../lib/types';

interface UseJobsOptions {
  api: VidNoteApi;
  session: SessionInfo | null;
  expired: boolean;
  epochRef: MutableRefObject<number>;
  currentRoutePath: string;
  navigate: (path: string) => void;
  notify: (message: string, kind?: 'success' | 'error' | 'info') => void;
  askConfirm: (options: ConfirmOptions) => Promise<{ confirmed: boolean; typed?: string }>;
}

export function useJobs({
  api,
  session,
  expired,
  epochRef,
  currentRoutePath,
  navigate,
  notify,
  askConfirm,
}: UseJobsOptions) {
  const [jobs, setJobs] = useState<JobItem[]>([]);
  const [jobsState, setJobsState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [jobsRefreshing, setJobsRefreshing] = useState(false);
  const [busyJobs, setBusyJobs] = useState<Set<string>>(() => new Set());

  const inFlightJobsRef = useRef<Promise<void> | null>(null);
  const queuedRefreshRef = useRef(false);

  const reloadJobs = useCallback(
    async (sessOverride?: SessionInfo | null) => {
      const activeSession = sessOverride !== undefined ? sessOverride : session;
      if (!activeSession || expired || (activeSession.capabilities.accounts && !activeSession.user)) {
        return;
      }
      if (inFlightJobsRef.current) {
        queuedRefreshRef.current = true;
        return inFlightJobsRef.current;
      }
      setJobsRefreshing(true);
      const task = (async () => {
        do {
          queuedRefreshRef.current = false;
          const epoch = epochRef.current;
          try {
            const list = await api.listJobs();
            if (epoch === epochRef.current) {
              setJobs(list);
              setJobsState('ready');
            }
          } catch {
            if (epoch === epochRef.current) {
              setJobsState((prev) => {
                if (prev !== 'error') {
                  notify('暂时无法更新任务，已保留最近一次读取的记录。', 'error');
                }
                return 'error';
              });
            }
          }
        } while (queuedRefreshRef.current);
      })();
      inFlightJobsRef.current = task;
      try {
        await task;
      } finally {
        inFlightJobsRef.current = null;
        setJobsRefreshing(false);
      }
    },
    [api, epochRef, expired, notify, session],
  );

  // 自适应轮询：无论本次刷新成功还是失败都续订下一次，切回前台立即补一次
  useEffect(() => {
    if (!session || expired || (session.capabilities.accounts && !session.user)) return;
    const interval = jobs.some((j) => isActiveJob(j)) ? 2500 : 10000;
    let timer = 0;
    let stopped = false;

    const schedule = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        void run();
      }, interval);
    };

    const run = async () => {
      if (stopped) return;
      if (!document.hidden) {
        try {
          await reloadJobs();
        } catch {
          // 单次刷新失败不应终止轮询：错误提示与旧列表保留由 reloadJobs 负责
        }
      }
      if (!stopped) schedule();
    };

    schedule();

    const onVisibilityChange = () => {
      if (document.hidden || stopped) return;
      void run();
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    return () => {
      stopped = true;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [session, expired, jobs, reloadJobs]);

  const handleJobAction = useCallback(
    async (job: JobItem, action: 'cancel' | 'delete') => {
      if (busyJobs.has(job.id)) return;
      if (action === 'delete') {
        const { confirmed } = await askConfirm({
          title: '删除这次分析？',
          message: '视频、转写、中间文件和学习笔记会一并清理。运行中的任务会先停止，再完成删除。',
          confirmLabel: '删除任务',
          danger: true,
        });
        if (!confirmed) return;
      } else {
        const { confirmed } = await askConfirm({
          title: '取消这次分析？',
          message: '后台会停止继续处理，已有用量不一定能够退还。材料仍会保留，直到到期或删除。',
          confirmLabel: '取消分析',
        });
        if (!confirmed) return;
      }
      setBusyJobs((prev) => new Set(prev).add(job.id));
      try {
        const res = action === 'cancel' ? await api.cancel(job.id) : await api.remove(job.id);
        epochRef.current += 1;
        if (action === 'cancel' && res) {
          setJobs((prev) => prev.map((j) => (j.id === job.id ? { ...j, ...(res as JobItem) } : j)));
        } else if (res) {
          setJobs((prev) =>
            prev.map((j) => (j.id === job.id ? { ...j, status: 'cancelled', stage: 'deleting' } : j)),
          );
        } else {
          setJobs((prev) => prev.filter((j) => j.id !== job.id));
        }
        notify(
          action === 'cancel'
            ? '已请求取消分析。'
            : res
              ? '正在停止任务并清理文件，完成后会从列表移除。'
              : '任务和文件已删除。',
        );
        if (action === 'delete' && (currentRoutePath === `tasks/${job.id}` || currentRoutePath === `read/${job.id}`)) {
          navigate('/tasks');
        }
        queuedRefreshRef.current = true;
        await reloadJobs();
      } catch (err) {
        notify(err instanceof Error ? err.message : '操作失败。', 'error');
      } finally {
        setBusyJobs((prev) => {
          const next = new Set(prev);
          next.delete(job.id);
          return next;
        });
      }
    },
    [api, askConfirm, busyJobs, currentRoutePath, epochRef, navigate, notify, reloadJobs],
  );

  return {
    jobs,
    setJobs,
    jobsState,
    setJobsState,
    jobsRefreshing,
    busyJobs,
    reloadJobs,
    queuedRefreshRef,
    handleJobAction,
  };
}
