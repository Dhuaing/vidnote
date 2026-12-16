import { useCallback, useEffect, useRef, useState } from 'react';
import { PageHeading } from '../components/Common';
import type { ConfirmOptions } from '../components/ConfirmDialog';
import { Icon } from '../components/Icons';
import { formatBytes, formatTime } from '../lib/format';
import type {
  CookiesStatus,
  PalettePreference,
  Preferences,
  ReadingSize,
  SessionInfo,
  ThemePreference,
  VidNoteApi,
} from '../lib/types';

interface SettingsPageProps {
  api?: VidNoteApi;
  session: SessionInfo | null;
  preferences: Preferences;
  onChangePreferences: (patch: Partial<Preferences>) => void;
  onLogout: () => void;
  onDeleteAccount: () => void;
  onNotify?: (message: string, kind?: 'success' | 'error' | 'info') => void;
  askConfirm?: (options: ConfirmOptions) => Promise<{ confirmed: boolean; typed?: string }>;
}

const MAX_COOKIES_CLIENT_BYTES = 512 * 1024;

const PALETTE_CHOICES: {
  value: PalettePreference;
  label: string;
}[] = [
  { value: 'cobalt', label: '冰雾钴蓝' },
  { value: 'indigo', label: '雾白深靛' },
  { value: 'paper', label: '宣纸赭红' },
  { value: 'sage', label: '云松青苔' },
  { value: 'ink', label: '珍珠石炭' },
];

export function SettingsPage({
  api,
  session,
  preferences,
  onChangePreferences,
  onLogout,
  onDeleteAccount,
  onNotify,
  askConfirm,
}: SettingsPageProps) {
  const themeChoices: { value: ThemePreference; label: string }[] = [
    { value: 'system', label: '跟随系统' },
    { value: 'light', label: '浅色' },
    { value: 'dark', label: '深色' },
  ];

  const showCookiesManager = Boolean(
    session &&
      session.mode !== 'hosted' &&
      session.capabilities.cookies_manager &&
      api?.getCookiesStatus &&
      api?.saveCookies &&
      api?.deleteCookies,
  );

  const [cookieStatus, setCookieStatus] = useState<CookiesStatus | null>(null);
  const [cookieLoading, setCookieLoading] = useState(false);
  const [cookieError, setCookieError] = useState('');
  const [cookieBusy, setCookieBusy] = useState(false);
  const [cookieText, setCookieText] = useState('');
  const [stagedFile, setStagedFile] = useState<{ name: string; size: number; content: string } | null>(null);
  const [cookieDragging, setCookieDragging] = useState(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const fileReadSeqRef = useRef(0);

  const loadCookieStatus = useCallback(
    async (signal?: AbortSignal) => {
      if (!showCookiesManager || !api?.getCookiesStatus) return;
      setCookieLoading(true);
      setCookieError('');
      try {
        const data = await api.getCookiesStatus(signal);
        if (!signal?.aborted) {
          setCookieStatus(data);
        }
      } catch (err) {
        if (!signal?.aborted && (err as Error).name !== 'AbortError') {
          setCookieError((err as Error).message || '无法读取 Cookie 配置状态。');
        }
      } finally {
        if (!signal?.aborted) {
          setCookieLoading(false);
        }
      }
    },
    [api, showCookiesManager],
  );

  useEffect(() => {
    if (!showCookiesManager) return;
    const controller = new AbortController();
    void loadCookieStatus(controller.signal);
    return () => controller.abort();
  }, [loadCookieStatus, showCookiesManager]);

  const handleStageCookieFile = useCallback(
    async (picked: File | null | undefined) => {
      if (!picked) return;
      if (picked.size > MAX_COOKIES_CLIENT_BYTES) {
        const msg = 'Cookie 文件超过 512 KiB 上限，请仅导出所需视频平台的 cookies.txt。';
        setCookieError(msg);
        onNotify?.(msg, 'error');
        return;
      }
      const seq = ++fileReadSeqRef.current;
      try {
        const content = await picked.text();
        if (seq !== fileReadSeqRef.current) return;
        setCookieError('');
        setCookieText('');
        setStagedFile({ name: picked.name, size: picked.size, content });
      } catch {
        if (seq === fileReadSeqRef.current) {
          setCookieError('读取本地文件失败，请重试或直接粘贴文本内容。');
        }
      } finally {
        if (fileInputRef.current) fileInputRef.current.value = '';
      }
    },
    [onNotify],
  );

  const handleSaveCookies = useCallback(async () => {
    if (!api?.saveCookies || cookieBusy) return;
    const payload = stagedFile ? stagedFile.content : cookieText;
    if (!payload.trim()) {
      setCookieError('请先选择 cookies.txt 文件或粘贴 Netscape 格式内容。');
      return;
    }
    if (new TextEncoder().encode(payload).length > MAX_COOKIES_CLIENT_BYTES) {
      const msg = 'Cookie 内容超过 512 KiB 上限，请仅导出所需视频平台的 cookies.txt。';
      setCookieError(msg);
      onNotify?.(msg, 'error');
      return;
    }
    setCookieBusy(true);
    setCookieError('');
    try {
      const updated = await api.saveCookies(payload);
      setCookieStatus(updated);
      setCookieText('');
      setStagedFile(null);
      if (fileInputRef.current) fileInputRef.current.value = '';
      onNotify?.(
        `平台 Cookie 已保存并立即生效（识别 ${updated.entry_count} 条记录，覆盖 ${updated.domains.length} 个域名）。`,
      );
    } catch (err) {
      const msg = (err as Error).message || '保存 Cookie 失败，请检查文件格式。';
      setCookieError(msg);
      onNotify?.(msg, 'error');
    } finally {
      setCookieBusy(false);
    }
  }, [api, cookieBusy, cookieText, onNotify, stagedFile]);

  const handleDeleteCookies = useCallback(async () => {
    if (!api?.deleteCookies || cookieBusy) return;
    if (askConfirm) {
      const { confirmed } = await askConfirm({
        title: '清除已保存的平台 Cookie？',
        message: '清除后将立刻删除容器私有数据卷中的 cookies.txt，需要登录态的视频链接将回退为匿名抓取。',
        confirmLabel: '确认清除',
        danger: true,
      });
      if (!confirmed) return;
    }
    setCookieBusy(true);
    setCookieError('');
    try {
      const updated = await api.deleteCookies();
      setCookieStatus(updated);
      setCookieText('');
      setStagedFile(null);
      onNotify?.('已清除平台 Cookie。');
    } catch (err) {
      const msg = (err as Error).message || '清除 Cookie 失败。';
      setCookieError(msg);
      onNotify?.(msg, 'error');
    } finally {
      setCookieBusy(false);
    }
  }, [api, askConfirm, cookieBusy, onNotify]);

  const hasCookieInput = Boolean(stagedFile || cookieText.trim());

  return (
    <section>
      <PageHeading
        title="设置"
        subtitle="自定义空间配色、阅读偏好，查看当前部署模式与隐私边界。"
      />

      <div className="panel settings-section">
        <h2>阅读偏好</h2>

        <fieldset className="preference-options">
          <legend>配色方案</legend>
          {PALETTE_CHOICES.map((choice) => (
            <label key={choice.value} className="radio-option">
              <input
                type="radio"
                name="palette"
                value={choice.value}
                checked={preferences.palette === choice.value}
                onChange={() => onChangePreferences({ palette: choice.value })}
              />
              <span className="palette-swatch" data-swatch={choice.value} aria-hidden="true">
                <span className="palette-swatch-base" />
                <span className="palette-swatch-accent" />
              </span>
              <span>{choice.label}</span>
            </label>
          ))}
        </fieldset>

        <fieldset className="preference-options">
          <legend>颜色主题</legend>
          {themeChoices.map((choice) => (
            <label key={choice.value} className="radio-option">
              <input
                type="radio"
                name="theme"
                value={choice.value}
                checked={preferences.theme === choice.value}
                onChange={() => onChangePreferences({ theme: choice.value })}
              />
              <span>{choice.label}</span>
            </label>
          ))}
        </fieldset>

        <label className="field-label" htmlFor="reading-size-select">
          笔记字号
        </label>
        <select
          id="reading-size-select"
          value={preferences.size}
          onChange={(e) => onChangePreferences({ size: e.target.value as ReadingSize })}
        >
          <option value="compact">紧凑（14px）</option>
          <option value="normal">标准（16px）</option>
          <option value="large">大字号（19px）</option>
        </select>
      </div>

      {showCookiesManager && (
        <div id="platform-cookies" className="panel settings-section">
          <div className="cookie-head">
            <div>
              <h2>平台登录态 Cookie</h2>
              <p className="muted small">
                用于抖音、B 站、小红书、YouTube 等需要登录态风控的链接与主页采集，保存后立即生效，无需重启容器。
              </p>
            </div>
            <span
              className={`cookie-status-pill${cookieStatus?.configured ? ' configured' : ''}`}
            >
              {cookieLoading
                ? '读取中…'
                : cookieStatus?.env_missing
                  ? '环境文件缺失'
                  : cookieStatus?.parse_error
                    ? '格式异常'
                    : cookieStatus?.configured
                      ? `已生效 · ${cookieStatus.entry_count} 条`
                      : '未配置'}
            </span>
          </div>

          {cookieStatus?.configured && (
            <div className="cookie-summary">
              <div className="cookie-summary-meta">
                <span>
                  来源：
                  <strong>
                    {cookieStatus.source === 'env' ? '环境变量只读挂载' : '自部署网页管理'}
                  </strong>
                </span>
                {cookieStatus.updated_at && (
                  <span className="muted">
                    更新于 <span className="mono">{formatTime(cookieStatus.updated_at)}</span>
                  </span>
                )}
              </div>
              {cookieStatus.domains.length > 0 && (
                <div className="cookie-domains" aria-label="已识别平台域名">
                  {cookieStatus.domains.map((item) => (
                    <span key={item.domain} className="cookie-domain-chip mono">
                      {item.domain}
                      <em>{item.count}</em>
                    </span>
                  ))}
                </div>
              )}
            </div>
          )}

          {cookieStatus && !cookieStatus.writable ? (
            <p className="cookie-readonly-note">
              {cookieStatus.env_missing
                ? '环境变量 VIDNOTE_YTDLP_COOKIES_FILE 已设置，但指向的文件当前不存在或不可读；请检查容器挂载路径，或移除该环境变量后改用网页管理。'
                : cookieStatus.parse_error
                  ? '环境变量 VIDNOTE_YTDLP_COOKIES_FILE 指向的文件无法按 Netscape cookies.txt 解析或超过 512 KiB，请检查宿主机挂载文件。'
                  : '当前由环境变量 VIDNOTE_YTDLP_COOKIES_FILE 只读托管（优先于网页配置）。如需改为在网页中上传或覆盖，请先移除该环境变量并重启服务。'}
            </p>
          ) : (
            <>
              <ol className="cookie-guide">
                <li>
                  在 Chrome / Edge 安装开源扩展 <strong>Get cookies.txt LOCALLY</strong>。
                </li>
                <li>
                  打开抖音、B 站等目标平台网页（建议保持登录态），点扩展图标导出{' '}
                  <code className="mono">cookies.txt</code>。
                </li>
                <li>
                  在下方选择文件或粘贴文本保存；Cookie 过期时重新覆盖即可，无需重启服务。
                </li>
              </ol>

              <label
                className={`cookie-dropzone${cookieDragging ? ' dragging' : ''}`}
                onDragOver={(e) => {
                  e.preventDefault();
                  setCookieDragging(true);
                }}
                onDragLeave={() => setCookieDragging(false)}
                onDrop={(e) => {
                  e.preventDefault();
                  setCookieDragging(false);
                  void handleStageCookieFile(e.dataTransfer.files?.[0]);
                }}
              >
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".txt,text/plain"
                  disabled={cookieBusy}
                  onChange={(e) => void handleStageCookieFile(e.target.files?.[0])}
                />
                <Icon name="upload" />
                {stagedFile ? (
                  <span>
                    已选择文件：<strong className="mono">{stagedFile.name}</strong>（
                    {formatBytes(stagedFile.size)}）
                  </span>
                ) : (
                  <span>拖入导出的 cookies.txt，或点击选择文件（≤ 512 KB）</span>
                )}
              </label>

              {stagedFile && (
                <div className="cookie-staged-bar">
                  <span className="muted small">文件已载入内存，明文不在页面展示。</span>
                  <button
                    type="button"
                    className="button quiet small"
                    disabled={cookieBusy}
                    onClick={() => setStagedFile(null)}
                  >
                    取消文件
                  </button>
                </div>
              )}

              <label className="field-label" htmlFor="cookies-paste-input">
                或直接粘贴 Netscape cookies.txt 文本
              </label>
              <textarea
                id="cookies-paste-input"
                className="cookie-textarea mono"
                rows={4}
                spellCheck={false}
                autoComplete="off"
                placeholder={'# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tTRUE\t1799999999\t...'}
                value={cookieText}
                disabled={cookieBusy}
                onChange={(e) => {
                  fileReadSeqRef.current += 1;
                  setStagedFile(null);
                  setCookieError('');
                  setCookieText(e.target.value);
                }}
              />

              {cookieError && (
                <p className="field-error" role="alert">
                  {cookieError}
                </p>
              )}

              <div className="cookie-actions">
                <button
                  type="button"
                  className="button primary"
                  disabled={cookieBusy || !hasCookieInput}
                  onClick={() => void handleSaveCookies()}
                >
                  {cookieBusy
                    ? '正在保存…'
                    : cookieStatus?.configured
                      ? '覆盖更新并生效'
                      : '保存并生效'}
                </button>
                {cookieStatus?.configured && (
                  <button
                    type="button"
                    className="button danger"
                    disabled={cookieBusy}
                    onClick={() => void handleDeleteCookies()}
                  >
                    清除 Cookie
                  </button>
                )}
              </div>
            </>
          )}

          <div className="privacy-note cookie-privacy-note">
            <Icon name="lock" />
            <p>
              仅保存在本机自部署私有数据卷（0600 权限），不进入 PostgreSQL
              数据库或日志，网页绝不回显明文；公网 Hosted 模式自动禁用此能力。
            </p>
          </div>
        </div>
      )}

      <div className="panel settings-section">
        <h2>模型与数据</h2>
        <dl className="settings-details">
          <dt>运行模式</dt>
          <dd>{session?.mode === 'hosted' ? '托管学习空间' : '自部署 · 本机私有空间'}</dd>
          <dt>模型服务</dt>
          <dd className="mono">{session?.model_provider || '已配置的模型服务'}</dd>
          <dt>密钥策略</dt>
          <dd>API Key 仅通过服务端环境变量或 Docker Secrets 注入 Worker，网页与数据库绝不保存密钥。</dd>
          <dt>数据归属</dt>
          <dd>视频、转写与笔记默认仅属于当前私有工作区，删除任务会一并清理本地媒体与数据库记录。</dd>
        </dl>
      </div>

      {session?.capabilities.accounts && session.user && (
        <div className="panel settings-section">
          <h2>账户与安全</h2>
          <dl className="settings-details">
            <dt>登录邮箱</dt>
            <dd className="mono">{session.user.email}</dd>
            <dt>显示名称</dt>
            <dd>{session.user.display_name || '学习者'}</dd>
          </dl>
          <div className="settings-actions">
            <button type="button" className="button" onClick={onLogout}>
              退出登录
            </button>
            <button
              type="button"
              className="button danger"
              onClick={onDeleteAccount}
            >
              删除账户与全部数据
            </button>
          </div>
        </div>
      )}
    </section>
  );
}
