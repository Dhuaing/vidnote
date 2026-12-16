import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { BottomDock } from './components/BottomDock';
import { CommandPalette } from './components/CommandPalette';
import { EmptyState, ErrorState, LoadingState } from './components/Common';
import { ConfirmDialog, type ConfirmOptions } from './components/ConfirmDialog';
import { TopBar } from './components/TopBar';
import { useHashRoute } from './hooks/useHashRoute';
import { useJobs } from './hooks/useJobs';
import { usePreferences } from './hooks/usePreferences';
import { useUpload } from './hooks/useUpload';
import { ApiError, HttpApi } from './lib/api';
import { DemoApi, createDemoSampleFile } from './lib/demo';
import { isActiveJob } from './lib/format';
import type { LinkSubmitPayload, SessionInfo, VidNoteApi } from './lib/types';
import { withResetHint } from './hooks/useUpload';
import { AuthPage } from './pages/AuthPage';
import { LibraryPage } from './pages/LibraryPage';
import { NewAnalysisPage } from './pages/NewAnalysisPage';
import { OverviewPage } from './pages/OverviewPage';
import { ReaderPage } from './pages/ReaderPage';
import { SettingsPage } from './pages/SettingsPage';
import { TaskDetailPage } from './pages/TaskDetailPage';
import { TasksPage } from './pages/TasksPage';
import { UsagePage } from './pages/UsagePage';

const ROUTE_TITLES: Record<string, string> = {
  overview: '学习工作台',
  new: '新建分析',
  tasks: '分析任务',
  library: '我的知识库',
  usage: '使用额度',
  settings: '设置',
};

const AUTH_ROUTES = new Set(['login', 'register', 'forgot', 'reset', 'verify']);

export function App() {
  const standaloneDemo =
    typeof __VIDNOTE_STANDALONE_DEMO__ !== 'undefined' && __VIDNOTE_STANDALONE_DEMO__;
  const repoUrl =
    typeof __VIDNOTE_REPO_URL__ !== 'undefined' && __VIDNOTE_REPO_URL__ ? __VIDNOTE_REPO_URL__ : '';
  const demo = useMemo(
    () => standaloneDemo || new URLSearchParams(window.location.search).get('demo') === '1',
    [standaloneDemo],
  );
  const api: VidNoteApi = useMemo(() => (demo ? new DemoApi() : new HttpApi()), [demo]);

  const [session, setSession] = useState<SessionInfo | null>(null);
  const [bootError, setBootError] = useState('');
  const [expired, setExpired] = useState(false);

  const [taskQuery, setTaskQuery] = useState('');
  const [taskStatus, setTaskStatus] = useState('all');
  const [libraryQuery, setLibraryQuery] = useState('');
  const [paletteOpen, setPaletteOpen] = useState(false);

  const [notice, setNotice] = useState<{ message: string; kind: 'success' | 'error' | 'info' } | null>(null);
  const noticeTimerRef = useRef<number | undefined>(undefined);

  const [dialogOptions, setDialogOptions] = useState<ConfirmOptions | null>(null);
  const dialogResolverRef = useRef<((res: { confirmed: boolean; typed?: string }) => void) | null>(null);

  const [authEmail, setAuthEmail] = useState('');
  const [linkBusy, setLinkBusy] = useState(false);
  const linkDraftKeyRef = useRef<{ sig: string; key: string } | null>(null);
  const epochRef = useRef(0);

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

  const { routeState, navigate } = useHashRoute();
  const { preferences, updatePreferences, cycleTheme, cycleReadingSize } = usePreferences(notify);

  const {
    jobs,
    setJobs,
    jobsState,
    setJobsState,
    jobsRefreshing,
    busyJobs,
    reloadJobs,
    queuedRefreshRef,
    handleJobAction,
  } = useJobs({
    api,
    session,
    expired,
    epochRef,
    currentRoutePath: routeState.path,
    navigate,
    notify,
    askConfirm,
  });

  const {
    file,
    fileProblem,
    uploadBusy,
    upload,
    handleChooseFile,
    handleStartUpload,
    abortUpload,
  } = useUpload({
    api,
    demo,
    expired,
    epochRef,
    queuedRefreshRef,
    reloadJobs,
    navigate,
    notify,
  });

  useEffect(() => {
    const statusParam = routeState.params.get('status');
    if (routeState.path === 'tasks' && statusParam) {
      setTaskStatus(statusParam);
    }
  }, [routeState]);

  useEffect(() => {
    api.onExpired = () => {
      setExpired(true);
      setPaletteOpen(false);
      epochRef.current += 1;
      setJobs([]);
      abortUpload();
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

  const isAuthView =
    AUTH_ROUTES.has(routeState.path) || Boolean(session?.capabilities.accounts && !session.user);
  const currentNav = routeState.path.startsWith('read/')
    ? 'library'
    : routeState.path.split('/')[0];
  const breadcrumb = isAuthView ? '账户与验证' : ROUTE_TITLES[currentNav] || '学习空间';

  useEffect(() => {
    document.body.classList.toggle('auth-layout', isAuthView);
    document.title = `${breadcrumb} · VidNote`;
  }, [isAuthView, breadcrumb]);

  // ⌘K / Ctrl+K 打开全局检索面板
  useEffect(() => {
    if (isAuthView || !session || expired) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        setPaletteOpen((prev) => !prev);
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [isAuthView, session, expired]);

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
    [api, reloadJobs, setJobs, setJobsState],
  );

  const handleSubmitLink = useCallback(
    async (payload: LinkSubmitPayload): Promise<boolean> => {
      if (linkBusy || expired || !api.submitLink) return false;
      const sig = JSON.stringify([payload.mode, payload.text.trim(), payload.max_videos ?? null]);
      if (!linkDraftKeyRef.current || linkDraftKeyRef.current.sig !== sig) {
        linkDraftKeyRef.current = { sig, key: crypto.randomUUID() };
      }
      const idemKey = linkDraftKeyRef.current.key;
      const startEpoch = epochRef.current;
      setLinkBusy(true);
      try {
        const res = await api.submitLink(payload, idemKey);
        if (epochRef.current !== startEpoch) return false;
        linkDraftKeyRef.current = null;
        epochRef.current += 1;
        queuedRefreshRef.current = true;
        await reloadJobs();
        if (res.admitted === 1 && res.job?.id) {
          navigate(`/tasks/${res.job.id}`);
        } else {
          navigate('/tasks');
        }
        const suffix =
          res.skipped_by_limit && res.limit_message
            ? `（另有 ${res.skipped_by_limit} 条受限于配额/并发未入队：${res.limit_message}）`
            : '';
        notify(
          demo
            ? `演示链接已入队 ${res.admitted} 条（未访问外部网络）。`
            : res.admitted > 1
              ? `已解析并加入 ${res.admitted} 条视频到分析队列${suffix}。`
              : `视频链接已接收，后台将自动抓取并分析${suffix}。`,
        );
        return true;
      } catch (err) {
        if (epochRef.current !== startEpoch) return false;
        notify(
          err instanceof ApiError
            ? withResetHint(err.message, err.details)
            : err instanceof Error
              ? err.message
              : '链接提交失败，请重试。',
          'error',
        );
        await reloadJobs();
        return false;
      } finally {
        setLinkBusy(false);
      }
    },
    [api, demo, expired, linkBusy, navigate, notify, queuedRefreshRef, reloadJobs],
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
  }, [api, navigate, notify, setJobs]);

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
  }, [api, askConfirm, navigate, notify, session, setJobs]);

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
          <button type="button" className="button primary pill" onClick={() => window.location.reload()}>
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
        file={file}
        fileProblem={fileProblem}
        uploadBusy={uploadBusy}
        upload={upload}
        paused={Boolean(session.capabilities.submissions_paused)}
        demo={demo}
        urlIngestEnabled={session.capabilities.url_ingest !== false}
        collectionMaxVideos={session.capabilities.collection_max_videos ?? null}
        linkBusy={linkBusy}
        onChooseFile={handleChooseFile}
        onStartUpload={() => void handleStartUpload()}
        onTrySampleUpload={() => void handleStartUpload(createDemoSampleFile())}
        onStopUpload={abortUpload}
        onSubmitLink={handleSubmitLink}
      />
    );
  } else if (routeState.path === 'new') {
    mainContent = (
      <NewAnalysisPage
        session={session}
        file={file}
        fileProblem={fileProblem}
        uploadBusy={uploadBusy}
        upload={upload}
        demo={demo}
        linkBusy={linkBusy}
        onChooseFile={handleChooseFile}
        onStartUpload={() => void handleStartUpload()}
        onTrySampleUpload={() => void handleStartUpload(createDemoSampleFile())}
        onStopUpload={abortUpload}
        onSubmitLink={handleSubmitLink}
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
    const taskId = decodeURIComponent(routeState.path.slice(6));
    mainContent = (
      <TaskDetailPage
        key={taskId}
        api={api}
        jobId={taskId}
        jobs={jobs}
        busyJobs={busyJobs}
        canManageCookies={Boolean(
          session.mode !== 'hosted' && session.capabilities.cookies_manager,
        )}
        onJobAction={handleJobAction}
      />
    );
  } else if (routeState.path === 'library') {
    mainContent = (
      <LibraryPage
        api={api}
        jobs={jobs}
        jobsState={jobsState}
        query={libraryQuery}
        readingSize={preferences.size}
        onQueryChange={setLibraryQuery}
        onCycleReadingSize={cycleReadingSize}
        onNotify={notify}
      />
    );
  } else if (/^read\/[^/]+$/.test(routeState.path)) {
    mainContent = (
      <ReaderPage
        api={api}
        jobId={decodeURIComponent(routeState.path.slice(5))}
        jobs={jobs}
        jobsState={jobsState}
        query={libraryQuery}
        readingSize={preferences.size}
        onQueryChange={setLibraryQuery}
        onCycleReadingSize={cycleReadingSize}
        onNotify={notify}
      />
    );
  } else if (routeState.path === 'usage') {
    mainContent = <UsagePage api={api} session={session} />;
  } else if (routeState.path === 'settings') {
    mainContent = (
      <SettingsPage
        api={api}
        session={session}
        preferences={preferences}
        onChangePreferences={updatePreferences}
        onLogout={handleLogout}
        onDeleteAccount={handleDeleteAccount}
        onNotify={notify}
        askConfirm={askConfirm}
      />
    );
  } else {
    mainContent = (
      <EmptyState
        title="没有这个页面"
        description="可以回到工作台，继续浏览已有任务和笔记。"
        action={
          <a className="button primary pill" href="#/overview">
            返回工作台
          </a>
        }
      />
    );
  }

  const activeCount = jobs.filter((j) => isActiveJob(j) && j.stage !== 'deleting').length;

  return (
    <div className="app-shell">
      <a className="skip-link" href="#content">
        跳到正文
      </a>

      <div id="demo-banner" className="demo-banner" hidden={!demo}>
        <strong>{standaloneDemo ? '在线体验版' : '交互演示'}</strong>
        <span>
          {standaloneDemo
            ? '内置示例数据，纯浏览器运行（不联网、不上传真实文件）；完整视频分析请 Docker 自部署。'
            : '示例数据，不会上传文件、调用模型或修改真实任务。'}
        </span>
        {standaloneDemo ? (
          repoUrl ? (
            <a href={repoUrl} target="_blank" rel="noreferrer noopener">
              GitHub 自部署 ↗
            </a>
          ) : (
            <a href="#/new">体验模拟上传</a>
          )
        ) : (
          <a href="/">退出演示</a>
        )}
      </div>

      <TopBar
        session={session}
        demo={demo}
        isAuthView={isAuthView}
        breadcrumb={breadcrumb}
        jobs={jobs}
        jobsState={jobsState}
        jobsRefreshing={jobsRefreshing}
        expired={expired}
        uploadBusy={uploadBusy}
        upload={upload}
        theme={preferences.theme}
        onCycleTheme={cycleTheme}
        onOpenSearch={() => setPaletteOpen(true)}
        onRetryJobs={() => void reloadJobs()}
      />

      <main id="content" className="content" tabIndex={-1}>
        {mainContent}
      </main>

      {!isAuthView && session && !expired && (
        <BottomDock currentNav={currentNav} activeCount={activeCount} />
      )}

      <CommandPalette
        open={paletteOpen && !isAuthView && Boolean(session) && !expired}
        jobs={jobs}
        onClose={() => setPaletteOpen(false)}
        onNavigate={navigate}
        onCycleTheme={cycleTheme}
      />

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
    </div>
  );
}
