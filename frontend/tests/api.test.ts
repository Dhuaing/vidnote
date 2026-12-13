import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, HttpApi } from '../src/lib/api';

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('HttpApi 会话引导', () => {
  it('匿名托管会话可渲染登录页', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json({
      mode: 'hosted',
      model_provider: '平台模型服务',
      user: null,
      workspace: null,
      capabilities: { accounts: true, usage: true, delete_account: true },
    })));
    const session = await new HttpApi().session();
    expect(session.mode).toBe('hosted');
    expect(session.user).toBeNull();
    expect(session.capabilities.accounts).toBe(true);
    expect(session.csrf_token).toBe('');
  });

  it('自部署会话缺少 csrf 视为响应异常', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json({ mode: 'selfhosted', user: null })));
    await expect(new HttpApi().session()).rejects.toBeInstanceOf(ApiError);
  });
});

describe('HttpApi 认证流程', () => {
  it('登录后保存 csrf 并重新读取会话', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(json({ user: { email: 'a@b.co' }, csrf_token: 'csrf-1' }))
      .mockResolvedValueOnce(json({
        mode: 'hosted',
        user: { email: 'a@b.co', email_verified: false },
        workspace: { id: 'ws-1', name: '我的学习空间' },
        csrf_token: 'csrf-1',
        capabilities: { accounts: true, usage: true, delete_account: true },
      }));
    vi.stubGlobal('fetch', fetchMock);

    const api = new HttpApi();
    const session = await api.login({ email: 'a@b.co', password: 'correct-horse-1' });

    expect(session.user?.email).toBe('a@b.co');
    expect(session.workspace?.id).toBe('ws-1');
    expect(api.csrf).toBe('csrf-1');
    const [path, init] = fetchMock.mock.calls[0];
    expect(path).toBe('/api/auth/login');
    expect((init as RequestInit).method).toBe('POST');
    expect(String((init as RequestInit).body)).toContain('correct-horse-1');
  });

  it('注册与找回返回一次性令牌字段', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(json({ message: 'ok', dev_token: 'verify-1' }, 201))
      .mockResolvedValueOnce(json({ message: 'ok', dev_token: 'reset-1' }));
    vi.stubGlobal('fetch', fetchMock);

    const api = new HttpApi();
    expect((await api.register({ email: 'a@b.co', password: 'p', invite_code: 'INV' })).dev_token)
      .toBe('verify-1');
    expect((await api.forgot({ email: 'a@b.co' })).dev_token).toBe('reset-1');
    expect(fetchMock.mock.calls[1][0]).toBe('/api/auth/request-reset');
  });

  it('删除账户发送 confirm_email', async () => {
    const fetchMock = vi.fn(async () => new Response(null, { status: 204 }));
    vi.stubGlobal('fetch', fetchMock);
    await new HttpApi().deleteAccount('a@b.co');
    const [path, init] = fetchMock.mock.calls[0];
    expect(path).toBe('/api/account');
    expect((init as RequestInit).method).toBe('DELETE');
    expect(JSON.parse(String((init as RequestInit).body))).toEqual({ confirm_email: 'a@b.co' });
  });

  it('401 触发过期回调并抛出 ApiError', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json(
      { error: { code: 'SESSION_REQUIRED', message: '请先登录' } }, 401)));
    const api = new HttpApi();
    const expired = vi.fn();
    api.onExpired = expired;
    await expect(api.listJobs()).rejects.toMatchObject({ status: 401, code: 'SESSION_REQUIRED' });
    expect(expired).toHaveBeenCalledTimes(1);
  });
});

describe('HttpApi 用量', () => {
  it('把账本响应映射为 UsageInfo', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json({
      period: '2026-12-01',
      limit_minutes: 120,
      used_minutes: 18,
      remaining_minutes: 102,
      llm: { llm_calls: 3, input_tokens: 100, cached_tokens: 0, output_tokens: 40, cost_microunits: 2500 },
      global_budget_microunits: 50000000,
      global_spent_microunits: 2500,
    })));

    const usage = await new HttpApi().usage();
    expect(usage.remaining_minutes).toBe(102);
    expect(usage.records).toEqual([]);
    expect(usage.llm?.llm_calls).toBe(3);
    expect(usage.global_spent_microunits).toBe(2500);
  });

  it('缺少限额字段时报格式错误', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => json({ period: 'x' })));
    await expect(new HttpApi().usage()).rejects.toMatchObject({ code: 'INVALID_RESPONSE' });
  });
});
