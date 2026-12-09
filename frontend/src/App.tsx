import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { EmptyState, ErrorState, LoadingState } from './components/Common';
import { ConfirmDialog, type ConfirmOptions } from './components/ConfirmDialog';
import { Icon, type IconName } from './components/Icons';
import { HttpApi } from './lib/api';
import { DemoApi } from './lib/demo';
import { isActiveJob } from './lib/format';
import type {
  DvaApi,
  JobItem,
  Preferences,
  ReadingSize,
  SessionInfo,
  ThemePreference,
  UploadProgress,
} from './lib/types';
import { AuthPage } from './pages/AuthPage';
import { LibraryPage } from './pages/LibraryPage';
import { NewAnalysisPage } from './pages/NewAnalysisPage';
import { OverviewPage } from './pages/OverviewPage';
import { ReaderPage } from './pages/ReaderPage';
import { SettingsPage } from './pages/SettingsPage';
import { TaskDetailPage } from './pages/TaskDetailPage';
import { TasksPage } from './pages/TasksPage';
import { UsagePage } from './pages/UsagePage';

const NAV_ITEMS: { route: string; label: string; icon: IconName }[] = [
  { route: 'overview', label: '学习工作台', icon: 'overview' },
  { route: 'new', label: '新建分析', icon: 'plus' },
  { route: 'tasks', label: '分析任务', icon: 'tasks' },
  { route: 'library', label: '我的知识库', icon: 'book' },
  { route: 'usage', label: '使用额度', icon: 'usage' },
  { route: 'settings', label: '设置', icon: 'settings' },
];

const AUTH_ROUTES = new Set(['login', 'register', 'forgot', 'reset', 'verify']);

function parseHash(): { path: string; params: URLSearchParams } {
  const raw = window.location.hash.replace(/^#\/?/, '') || 'overview';
  const idx = raw.indexOf('?');
  return {
    path: idx < 0 ? raw : raw.slice(0, idx),
    params: new URLSearchParams(idx < 0 ? '' : raw.slice(idx + 1)),
  };
}

function readPreferences(): Preferences {
  const prefs: Preferences = { theme: 'system', size: 'normal' };
  try {
    const theme = localStorage.getItem('dva.ui.theme') as ThemePreference | null;
    const size = localStorage.getItem('dva.ui.size') as ReadingSize | null;
    if (theme && ['system', 'light', 'dark'].includes(theme)) prefs.theme = theme;
    if (size && ['compact', 'normal', 'large'].includes(size)) prefs.size = size;
  } catch {
    // ignore storage errors
  }
  return prefs;
}

function validateFile(file: File | null): string {
  if (!file) return '请选择一个视频。';
  const ext = (file.name.split('.').pop() || '').toLowerCase();
  if (!['mp4', 'mov'].includes(ext)) return '仅支持 MP4 或 MOV 视频。';
  if (file.size === 0) return '文件为空，请重新选择。';
  if (file.size > 200 * 1024 * 1024) return '文件超过 200MiB，请选择更小的视频。';
  return '';
}

export function App() {
  const demo = useMemo(() => new URLSearchParams(window.location.search).get('demo') === '1', []);
  const api: DvaApi = useMemo(() => (demo ? new DemoApi() : new HttpApi()), [demo]);

  const [session, setSession] = useState<SessionInfo | null>(null);
  const [bootError, setBootError] = useState('');
  const [expired, setExpired] = useState(false);

  const [jobs, setJobs] = useState<JobItem[]>([]);
  const [jobsState, setJobsState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [jobsRefreshing, setJobsRefreshing] = useState(false);
  const [busyJobs, setBusyJobs] = useState<Set<string>>(() => new Set());

  const [routeState, setRouteState] = useState(parseHash);
  const [taskQuery, setTaskQuery] = useState('');
  const [taskStatus, setTaskStatus] = useState(() => parseHash().params.get('status') || 'all');
  const [libraryQuery, setLibraryQuery] = useState('');

  const [file, setFile] = useState<File | null>(null);
  const [requestKey, setRequestKey] = useState('');
  const [uploadBusy, setUploadBusy] = useState(false);
  const [upload, setUpload] = useState<UploadProgress>({ phase: 'idle', percent: 0 });
  const uploadControllerRef = useRef<AbortController | null>(null);

  const [preferences, setPreferences] = useState<Preferences>(readPreferences);
  const [navOpen, setNavOpen] = useState(false);
  const [notice, setNotice] = useState<{ message: string; kind: 'success' | 'error' | 'info' } | null>(null);
  const noticeTimerRef = useRef<number | undefined>(undefined);

  const [dialogOptions, setDialogOptions] = useState<ConfirmOptions | null>(null);
  const dialogResolverRef = useRef<((res: { confirmed: boolean; typed?: string }) => void) | null>(null);

  const [authEmail, setAuthEmail] = useState('');
  const epochRef = useRef(0);
  const inFlightJobsRef = useRef<Promise<void> | null>(null);
  const queuedRefreshRef = useRef(false);

  const notify = useCallback((message: string, kind: 'success' | 'error' | 'info' = 'success') => {
    window.clearTimeout(noticeTimerRef.current);
    setNotice({ message, kind });
    noticeTimerRef.current = window.setTimeout(
      () => setNotice(null),
      kind === 'error' ? 10000 : 5500,
    );
  }, []);

  const askConfirm = useCallback((options: ConfirmOptions) => {
    return new Promise<{ confirmed: boolean; typed?: string }>((resolve) => {
      dialogResolverRef.current = resolve;
      setDialogOptions(options);
    });
  }, []);

  const handleDialogResolve = useCallback((confirmed: boolean, typed?: string) => {
    setDialogOptions(null);
    const resolve = dialogResolverRef.current;
    dialogResolverRef.current = null;
    resolve?.({ confirmed, typed });
  }, []);

  const navigate = useCallback((path: string) => {
    const hash = `#${path.startsWith('/') ? path : `/${path}`}`;
    if (window.location.hash === hash) {
      setRouteState(parseHash());
    } else {
      window.location.hash = hash;
    }
  }, []);

  // Apply theme & reading size to <html>
  useEffect(() => {
    const apply = () => {
      const resolved =
        preferences.theme === 'system'
          ? window.matchMedia('(prefers-color-scheme: dark)').matches
            ? 'dark'
            : 'light'
          : preferences.theme;
      document.documentElement.dataset.theme = resolved;
      document.documentElement.dataset.readingSize = preferences.size;
    };
    apply();
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = () => {
      if (preferences.theme === 'system') apply();
    };
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, [preferences]);

  const updatePreferences = useCallback(
    (patch: Partial<Preferences>) => {
      setPreferences((prev) => {
        const next = { ...prev, ...patch };
        try {
          if (patch.theme) localStorage.setItem('dva.ui.theme', patch.theme);
          if (patch.size) localStorage.setItem('dva.ui.size', patch.size);
        } catch {
          // ignore
        }
        return next;
      });
      notify('阅读偏好已更新。');
    },
    [notify],
  );

  // Hash routing
  useEffect(() => {
    const onHash = () => {
      const parsed = parseHash();
      setRouteState(parsed);
      const statusParam = parsed.params.get('status');
      if (parsed.path === 'tasks' && statusParam) {
        setTaskStatus(statusParam);
      }
      setNavOpen(false);
      window.scrollTo(0, 0);
    };
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);

  // 路由切换后把焦点交给新页面标题，保留键盘与读屏用户的定位体验
  const firstRouteRef = useRef(true);
  useEffect(() => {
    if (firstRouteRef.current) {
      firstRouteRef.current = false;
      return;
    }
    const heading = document.querySelector<HTMLElement>('#content h1');
    if (heading) {
      heading.focus({ preventScroll: true });
    } else {
      document.getElementById('content')?.focus({ preventScroll: true });
    }
  }, [routeState.path]);

  // Mobile nav body class & Escape key
  useEffect(() => {
    document.body.classList.toggle('nav-open', navOpen);
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && navOpen) setNavOpen(false);
    };
    document.addEventListener('keydown', onKey);
    return () => {
      document.body.classList.remove('nav-open');
      document.removeEventListener('keydown', onKey);
    };
  }, [navOpen]);

  // Warn before unload while upload is transferring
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
    [api, expired, notify, session],
  );

  // Initial session bootstrap
  useEffect(() => {
    api.onExpired = () => {
      setExpired(true);
      epochRef.current += 1;
      setJobs([]);
      uploadControllerRef.current?.abort();
    };
    let cancelled = false;
    api
      .session()
      .then((sess) => {
        if (cancelled) return;
        setSession(sess);
        setAuthEmail(sess.user?.email || '');
        void reloadJobs(sess);
      })
      .catch((err: Error) => {
        if (!cancelled) setBootError(err.message || '无法连接服务。');
      });
    return () => {
      cancelled = true;
    };
  }, [api]);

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

  const handleSetSession = useCallback(
    async (nextSession: SessionInfo) => {
      epochRef.current += 1;
      setSession(nextSession);
      if (nextSession.csrf_token && 'csrf' in api) api.csrf = nextSession.csrf_token;
      setExpired(false);
      setJobs([]);
      setJobsState('loading');
      setAuthEmail(nextSession.user?.email || '');
      await reloadJobs(nextSession);
    },
    [api, reloadJobs],
  );

  const handleLogout = useCallback(async () => {
    try {
      await api.logout();
      epochRef.current += 1;
      setJobs([]);
      setSession((prev) => (prev ? { ...prev, user: null } : prev));
      navigate('/login');
      notify('已退出登录。');
    } catch (err) {
      notify(err instanceof Error ? err.message : '退出失败。', 'error');
    }
  }, [api, navigate, notify]);

  const handleDeleteAccount = useCallback(async () => {
    const email = session?.user?.email || '';
    const { confirmed, typed } = await askConfirm({
      title: '删除账户与全部数据？',
      message: `此操作将永久删除账号 ${email} 下的所有任务、媒体与笔记。请输入你的邮箱地址以确认。`,
      confirmLabel: '确认删除账户',
      danger: true,
      requireText: email,
      placeholder: email,
    });
    if (!confirmed || !typed) return;
    try {
      await api.deleteAccount(typed);
      epochRef.current += 1;
      setJobs([]);
      setSession((prev) => (prev ? { ...prev, user: null } : prev));
      navigate('/login');
      notify('账户及相关数据已提交清理。');
    } catch (err) {
      notify(err instanceof Error ? err.message : '删除账户失败。', 'error');
    }
  }, [api, askConfirm, navigate, notify, session]);

  const handleChooseFile = useCallback(
    (selected: File | null) => {
      if (uploadBusy) return;
      setFile(selected);
      setRequestKey(crypto.randomUUID());
      setUpload({ phase: 'idle', percent: 0 });
    },
    [uploadBusy],
  );

  const handleStartUpload = useCallback(async () => {
    if (uploadBusy || expired) return;
    const problem = validateFile(file);
    if (problem || !file) {
      notify(problem || '请选择一个视频。', 'error');
      return;
    }
    setUploadBusy(true);
    setUpload({ phase: 'transferring', percent: 0 });
    const controller = new AbortController();
    uploadControllerRef.current = controller;
    try {
      const job = await api.upload(
        file,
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
  }, [api, demo, expired, file, navigate, notify, reloadJobs, requestKey, uploadBusy]);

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
        if (action === 'delete' && routeState.path === `tasks/${job.id}`) {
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
    [api, askConfirm, busyJobs, navigate, notify, reloadJobs, routeState.path],
  );

  const isAuthView =
    AUTH_ROUTES.has(routeState.path) || Boolean(session?.capabilities.accounts && !session.user);
  const currentNav = routeState.path.startsWith('read/')
    ? 'library'
    : routeState.path.split('/')[0];
  const breadcrumb = isAuthView
    ? '账户与验证'
    : NAV_ITEMS.find((item) => item.route === currentNav)?.label || '学习空间';

  useEffect(() => {
    document.body.classList.toggle('auth-layout', isAuthView);
    document.title = `${breadcrumb} · DVA`;
  }, [isAuthView, breadcrumb]);

  const cycleTheme = () => {
    const order: ThemePreference[] = ['system', 'light', 'dark'];
    const next = order[(order.indexOf(preferences.theme) + 1) % order.length];
    updatePreferences({ theme: next });
  };

  let mainContent: React.ReactNode;
  if (bootError) {
    mainContent = <ErrorState message={bootError} onRetry={() => window.location.reload()} />;
  } else if (!session) {
    mainContent = <LoadingState message="正在准备学习空间…" />;
  } else if (expired) {
    mainContent = (
      <EmptyState
        title="页面会话已过期"
        description="刷新页面重新连接，已经提交的任务会继续保存在服务端。"
        action={
          <button type="button" className="button primary" onClick={() => window.location.reload()}>
            刷新页面
          </button>
        }
        symbol="lock"
      />
    );
  } else if (isAuthView) {
    mainContent = (
      <AuthPage
        api={api}
        route={AUTH_ROUTES.has(routeState.path) ? routeState.path : 'login'}
        params={routeState.params}
        demo={demo}
        defaultEmail={authEmail}
        onSession={handleSetSession}
        onNavigate={navigate}
        onNotify={notify}
      />
    );
  } else if (routeState.path === 'overview') {
    mainContent = (
      <OverviewPage
        jobs={jobs}
        jobsState={jobsState}
        busyJobs={busyJobs}
        onJobAction={handleJobAction}
      />
    );
  } else if (routeState.path === 'new') {
    mainContent = (
      <NewAnalysisPage
        session={session}
        file={file}
        fileProblem={file ? validateFile(file) : ''}
        uploadBusy={uploadBusy}
        upload={upload}
        onChooseFile={handleChooseFile}
        onStartUpload={handleStartUpload}
        onStopUpload={() => uploadControllerRef.current?.abort()}
      />
    );
  } else if (routeState.path === 'tasks') {
    mainContent = (
      <TasksPage
        jobs={jobs}
        jobsState={jobsState}
        query={taskQuery}
        statusFilter={taskStatus}
        busyJobs={busyJobs}
        onQueryChange={setTaskQuery}
        onStatusChange={setTaskStatus}
        onJobAction={handleJobAction}
      />
    );
  } else if (/^tasks\/[^/]+$/.test(routeState.path)) {
    mainContent = (
      <TaskDetailPage
        api={api}
        jobId={decodeURIComponent(routeState.path.slice(6))}
        jobs={jobs}
        busyJobs={busyJobs}
        onJobAction={handleJobAction}
      />
    );
  } else if (routeState.path === 'library') {
    mainContent = (
      <LibraryPage
        jobs={jobs}
        jobsState={jobsState}
        query={libraryQuery}
        onQueryChange={setLibraryQuery}
      />
    );
  } else if (/^read\/[^/]+$/.test(routeState.path)) {
    mainContent = (
      <ReaderPage
        api={api}
        jobId={decodeURIComponent(routeState.path.slice(5))}
        onNotify={notify}
      />
    );
  } else if (routeState.path === 'usage') {
    mainContent = <UsagePage api={api} session={session} />;
  } else if (routeState.path === 'settings') {
    mainContent = (
      <SettingsPage
        session={session}
        preferences={preferences}
        onChangePreferences={updatePreferences}
        onLogout={handleLogout}
        onDeleteAccount={handleDeleteAccount}
      />
    );
  } else {
    mainContent = (
      <EmptyState
        title="没有这个页面"
        description="可以回到工作台，继续浏览已有任务和笔记。"
        action={
          <a className="button primary" href="#/overview">
            返回工作台
          </a>
        }
      />
    );
  }

  return (
    <>
      <a className="skip-link" href="#content">
        跳到正文
      </a>

      <div id="demo-banner" className="demo-banner" hidden={!demo}>
        <strong>交互演示</strong>
        <span>示例数据，不会上传文件、调用模型或修改真实任务。</span>
        <a href="/">退出演示</a>
      </div>

      <div className="app-layout">
        <aside id="sidebar" className="sidebar" aria-label="学习空间导航">
          <button
            type="button"
            className="icon-button nav-close"
            aria-label="关闭导航"
            onClick={() => setNavOpen(false)}
          >
            <Icon name="close" />
          </button>

          <a className="brand" href="#/overview">
            <span className="brand-mark" aria-hidden="true">
              D
            </span>
            <span className="brand-text">
              <span className="brand-title">DVA</span>
              <small>视频经验知识库</small>
            </span>
          </a>

          <p className="nav-label">学习空间</p>
          <nav id="main-nav">
            {NAV_ITEMS.map((item) => {
              const selected = currentNav === item.route;
              return (
                <a
                  key={item.route}
                  href={`#/${item.route}`}
                  data-route={item.route}
                  className={selected ? 'selected' : ''}
                  aria-current={selected ? 'page' : undefined}
                >
                  <Icon name={item.icon} />
                  <span>{item.label}</span>
                </a>
              );
            })}
          </nav>

          <div className="sidebar-bottom">
            <p>
              <span className="privacy-dot" aria-hidden="true" />
              你的笔记默认私有
            </p>
            <span id="mode-label">
              {demo
                ? '独立交互演示'
                : session?.mode === 'hosted'
                  ? '托管学习空间'
                  : '自部署 · 本机私有空间'}
            </span>
          </div>
        </aside>

        <button
          id="nav-backdrop"
          type="button"
          className="nav-backdrop"
          aria-label="关闭导航"
          hidden={!navOpen}
          onClick={() => setNavOpen(false)}
        />

        <div className="workspace">
          <header className="topbar">
            <div className="topbar-start">
              <button
                id="menu-toggle"
                type="button"
                className="icon-button mobile-menu"
                aria-label="展开导航"
                aria-expanded={navOpen}
                aria-controls="sidebar"
                onClick={() => setNavOpen((prev) => !prev)}
              >
                <Icon name="menu" />
              </button>
              <span id="breadcrumb">{breadcrumb}</span>
            </div>

            <div className="topbar-actions">
              <a id="upload-chip" href="#/new" className="upload-chip" hidden={!uploadBusy}>
                {upload.percent === 100 ? '正在确认接收…' : `上传中 ${upload.percent || 0}%`}
              </a>
              <button
                id="theme-toggle"
                type="button"
                className="icon-button"
                aria-label={`当前${{ system: '跟随系统', light: '浅色', dark: '深色' }[preferences.theme]}主题，点击切换`}
                onClick={cycleTheme}
              >
                <Icon name={preferences.theme === 'dark' ? 'moon' : 'sun'} />
              </button>
              <span id="account-label" className="account-label">
                {session?.user?.display_name || session?.user?.email || '本机空间'}
              </span>
            </div>
          </header>

          <div
            id="connection-banner"
            className="connection-banner"
            role="status"
            hidden={jobsState !== 'error' || expired}
          >
            <span>任务状态暂时无法更新，当前展示最近成功读取的记录。</span>
            <button
              id="connection-retry"
              type="button"
              className="button quiet"
              disabled={jobsRefreshing}
              onClick={() => void reloadJobs()}
            >
              重试连接
            </button>
          </div>

          <main id="content" className="content" tabIndex={-1}>
            {mainContent}
          </main>

          <footer className="app-footer">
            <strong>DVA</strong>
            <span>从经验中学习，回到原文核对。</span>
            <a href="?demo=1#/overview">查看交互演示</a>
          </footer>
        </div>
      </div>

      <div
        id="notice"
        className={`toast${notice ? ` ${notice.kind}` : ''}`}
        role="status"
        aria-live="polite"
        hidden={!notice}
      >
        {notice?.message || ''}
      </div>

      <ConfirmDialog options={dialogOptions} onResolve={handleDialogResolve} />
    </>
  );
}
