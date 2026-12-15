import { useState } from 'react';
import { Icon } from '../components/Icons';
import type { VidNoteApi, SessionInfo } from '../lib/types';

interface AuthPageProps {
  api: VidNoteApi;
  route: string;
  params: URLSearchParams;
  demo: boolean;
  defaultEmail: string;
  onSession: (session: SessionInfo) => Promise<void>;
  onNavigate: (path: string) => void;
  onNotify: (message: string, kind?: 'success' | 'error' | 'info') => void;
}

export function AuthPage({
  api,
  route,
  params,
  demo,
  defaultEmail,
  onSession,
  onNavigate,
  onNotify,
}: AuthPageProps) {
  const [email, setEmail] = useState(defaultEmail);
  const [password, setPassword] = useState('');
  const [inviteCode, setInviteCode] = useState(demo ? 'VIDNOTE-DEMO' : '');
  const [token, setToken] = useState(params.get('token') || (demo ? 'demo-token' : ''));
  const [showPwd, setShowPwd] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [doneMessage, setDoneMessage] = useState('');
  const [doneHref, setDoneHref] = useState('');

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      if (route === 'login') {
        const session = await api.login({ email: email.trim(), password });
        await onSession(session);
        onNavigate('/overview');
        onNotify('已进入学习空间。');
      } else if (route === 'register') {
        const result = await api.register({
          email: email.trim(),
          password,
          invite_code: inviteCode.trim(),
        });
        setDoneMessage(result.message || '注册成功，请完成邮箱验证后登录。');
        if (result.dev_token) {
          // 邮件服务尚未接入（内测）：把一次性验证令牌直接交给用户。
          setDoneHref(`#/verify?token=${encodeURIComponent(result.dev_token)}`);
        }
      } else if (route === 'forgot') {
        const result = await api.forgot({ email: email.trim() });
        setDoneMessage(result.message || '如果该邮箱已注册，重置说明已发送。');
        if (result.dev_token) {
          setDoneHref(`#/reset?token=${encodeURIComponent(result.dev_token)}`);
        }
      } else if (route === 'reset') {
        const result = await api.reset({ token: token.trim(), password });
        setDoneMessage(result.message || '密码已更新，现在可以返回登录。');
      } else if (route === 'verify') {
        const session = await api.verify({ token: token.trim() });
        await onSession(session);
        if (session.user) {
          onNavigate('/overview');
          onNotify('邮箱验证完成。');
        } else {
          setDoneMessage('邮箱验证完成，请登录学习空间。');
        }
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '操作未完成，请重试。');
    } finally {
      setBusy(false);
    }
  }

  const titles: Record<string, { h1: string; sub: string; cta: string }> = {
    login: { h1: '登录学习空间', sub: '继续阅读你的私有经验笔记与分析任务。', cta: '登录' },
    register: { h1: '邀请注册', sub: '内测阶段需要邀请码开通私有空间。', cta: '提交注册' },
    forgot: { h1: '找回密码', sub: '输入注册邮箱以获取重置链接。', cta: '发送重置说明' },
    reset: { h1: '设置新密码', sub: '请设置至少 8 位的新密码。', cta: '更新密码' },
    verify: { h1: '验证邮箱', sub: '输入验证令牌以激活你的学习空间。', cta: '确认验证' },
  };
  const copy = titles[route] || titles.login;

  return (
    <section className="auth-page">
      <div className="auth-intro">
        <p className="section-kicker">VidNote · 视频经验知识库</p>
        <h2>把零散经验视频，整理成可核对的案头手册</h2>
        <p className="muted">
          每一条归纳结论都可以回到原始转写与时间点核对。你的学习空间默认私有，不向他人公开。
        </p>
      </div>

      <div className="panel auth-card">
        <h1 tabIndex={-1}>{copy.h1}</h1>
        <p className="muted">{copy.sub}</p>

        {demo && (
          <p className="inline-note">
            当前处于交互演示模式，不会发起真实网络请求。演示邀请码为 <code>VIDNOTE-DEMO</code>。
          </p>
        )}

        {doneMessage ? (
          <div className="auth-success">
            <Icon name="check" />
            <p>{doneMessage}</p>
            {doneHref && (
              <a className="button full-width" href={doneHref}>
                继续下一步
              </a>
            )}
            <a className="button primary full-width" href="#/login">
              返回登录
            </a>
          </div>
        ) : (
          <form onSubmit={handleSubmit}>
            {['login', 'register', 'forgot'].includes(route) && (
              <div className="form-field">
                <label htmlFor="auth-email">邮箱</label>
                <input
                  id="auth-email"
                  type="email"
                  required
                  autoComplete="email"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  placeholder="name@example.com"
                />
              </div>
            )}

            {route === 'register' && (
              <div className="form-field">
                <label htmlFor="auth-invite">邀请码</label>
                <input
                  id="auth-invite"
                  type="text"
                  required
                  value={inviteCode}
                  onChange={(e) => setInviteCode(e.target.value)}
                  placeholder="请输入邀请码"
                />
              </div>
            )}

            {['reset', 'verify'].includes(route) && (
              <div className="form-field">
                <label htmlFor="auth-token">验证令牌</label>
                <input
                  id="auth-token"
                  type="text"
                  required
                  value={token}
                  onChange={(e) => setToken(e.target.value)}
                />
              </div>
            )}

            {['login', 'register', 'reset'].includes(route) && (
              <div className="form-field">
                <label htmlFor="auth-password">密码</label>
                <div className="password-field">
                  <input
                    id="auth-password"
                    type={showPwd ? 'text' : 'password'}
                    required
                    minLength={route === 'login' ? 1 : 10}
                    autoComplete={route === 'login' ? 'current-password' : 'new-password'}
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    placeholder="至少 10 位，含字母与数字"
                  />
                  <button
                    type="button"
                    className="button quiet"
                    onClick={() => setShowPwd((v) => !v)}
                  >
                    {showPwd ? '隐藏' : '显示'}
                  </button>
                </div>
              </div>
            )}

            <p className="field-error" role="alert">
              {error}
            </p>

            <button type="submit" className="button primary full-width" disabled={busy}>
              {busy ? '请稍候…' : copy.cta}
            </button>

            <div className="auth-links">
              {route !== 'login' && <a href="#/login">返回登录</a>}
              {route === 'login' && <a href="#/register">邀请注册</a>}
              {route === 'login' && <a href="#/forgot">忘记密码？</a>}
            </div>
          </form>
        )}
      </div>
    </section>
  );
}
