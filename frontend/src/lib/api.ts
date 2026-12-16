import type {
  CookiesStatus,
  JobItem,
  JobResult,
  LinkSubmitPayload,
  LinkSubmitResponse,
  SessionInfo,
  UsageInfo,
  VidNoteApi,
} from './types';

export class ApiError extends Error {
  status: number;
  code: string;
  details?: Record<string, unknown>;

  constructor(
    message: string,
    status = 0,
    code = 'NETWORK_ERROR',
    details?: Record<string, unknown>,
  ) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

export class HttpApi implements VidNoteApi {
  csrf = '';
  onExpired: () => void = () => {};

  async request<T = unknown>(
    path: string,
    { signal, raw = false, timeoutMs = 20000, ...options }: RequestInit & { raw?: boolean; timeoutMs?: number } = {},
  ): Promise<T> {
    const controller = new AbortController();
    const abort = () => controller.abort();
    if (signal?.aborted) controller.abort();
    signal?.addEventListener('abort', abort, { once: true });
    const timeout = setTimeout(() => controller.abort('timeout'), timeoutMs);
    try {
      const response = await fetch(path, {
        ...options,
        signal: controller.signal,
        credentials: 'same-origin',
        headers: {
          'X-CSRF-Token': this.csrf,
          ...(options.headers as Record<string, string> | undefined),
        },
      });
      if (!response.ok) {
        const data = (await response.json().catch(() => ({}))) as {
          error?: { message?: string; code?: string; details?: Record<string, unknown> };
        };
        if (response.status === 401) this.onExpired();
        throw new ApiError(
          data.error?.message ||
            (response.status === 404
              ? '当前服务未提供此功能或记录已移除。'
              : '请求未完成，请稍后重试。'),
          response.status,
          data.error?.code || 'REQUEST_FAILED',
          data.error?.details,
        );
      }
      if (raw) return (await response.blob()) as T;
      if (response.status === 204) return null as T;
      return (await response.json()) as T;
    } catch (error) {
      if (error instanceof ApiError || signal?.aborted) throw error;
      if (controller.signal.aborted) {
        throw new ApiError('请求超时，请稍后重试。', 0, 'TIMEOUT');
      }
      throw new ApiError('连接失败，请检查服务是否运行，再重试。');
    } finally {
      clearTimeout(timeout);
      signal?.removeEventListener('abort', abort);
    }
  }

  async session(): Promise<SessionInfo> {
    const data = await this.request<Partial<SessionInfo>>('/api/session');
    const mode = data.mode === 'hosted' ? 'hosted' : 'selfhosted';
    this.csrf = data.csrf_token || '';
    if (mode === 'selfhosted' && !this.csrf) {
      throw new ApiError('会话信息尚未就绪，请刷新页面。', 502, 'INVALID_RESPONSE');
    }
    return {
      csrf_token: this.csrf,
      mode,
      model_provider: data.model_provider || '已配置的模型服务',
      user: data.user ?? null,
      workspace: data.workspace ?? null,
      capabilities: {
        submissions_paused: false,
        ...(data.capabilities ?? { accounts: false, usage: false }),
      },
      demo: data.demo,
    };
  }

  async listJobs(): Promise<JobItem[]> {
    const data = await this.request<{ jobs?: JobItem[] }>('/api/jobs');
    if (
      !Array.isArray(data.jobs) ||
      data.jobs.some((job) => !job || typeof job.id !== 'string' || typeof job.status !== 'string')
    ) {
      throw new ApiError('服务返回的任务列表格式不正确，请重试。', 502, 'INVALID_RESPONSE');
    }
    return data.jobs;
  }

  getJob(id: string, signal?: AbortSignal): Promise<JobItem> {
    return this.request<JobItem>(`/api/jobs/${encodeURIComponent(id)}`, { signal });
  }

  async getResult(id: string, signal?: AbortSignal): Promise<JobResult> {
    const data = await this.request<JobResult>(`/api/jobs/${encodeURIComponent(id)}/result`, {
      signal,
    });
    if (typeof data.markdown !== 'string' || !Array.isArray(data.points)) {
      throw new ApiError('笔记内容暂时无法读取，请重试。', 502, 'INVALID_RESPONSE');
    }
    return data;
  }

  export(id: string): Promise<Blob> {
    return this.request<Blob>(`/api/jobs/${encodeURIComponent(id)}/export`, { raw: true });
  }

  cancel(id: string): Promise<JobItem> {
    return this.request<JobItem>(`/api/jobs/${encodeURIComponent(id)}/cancel`, { method: 'POST' });
  }

  remove(id: string): Promise<{ status: string } | null> {
    return this.request<{ status: string } | null>(`/api/jobs/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    });
  }

  submitLink(payload: LinkSubmitPayload, key: string): Promise<LinkSubmitResponse> {
    return this.request<LinkSubmitResponse>('/api/links', {
      method: 'POST',
      timeoutMs: 65000,
      headers: {
        'Content-Type': 'application/json',
        'Idempotency-Key': key,
      },
      body: JSON.stringify(payload),
    });
  }

  getCookiesStatus(signal?: AbortSignal): Promise<CookiesStatus> {
    return this.request<CookiesStatus>('/api/settings/cookies', { signal });
  }

  saveCookies(content: string): Promise<CookiesStatus> {
    return this.request<CookiesStatus>('/api/settings/cookies', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content }),
    });
  }

  deleteCookies(): Promise<CookiesStatus> {
    return this.request<CookiesStatus>('/api/settings/cookies', {
      method: 'DELETE',
    });
  }

  private post<T>(path: string, fields: Record<string, unknown>): Promise<T> {
    return this.request<T>(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(fields),
    });
  }

  async login(fields: { email: string; password: string }): Promise<SessionInfo> {
    const data = await this.post<{ csrf_token?: string }>('/api/auth/login', fields);
    if (data?.csrf_token) this.csrf = data.csrf_token;
    return this.session();
  }
  register(fields: { email: string; password: string; invite_code: string }) {
    return this.post<{ message?: string; dev_token?: string }>('/api/auth/register', fields);
  }
  forgot(fields: { email: string }) {
    return this.post<{ message?: string; dev_token?: string }>('/api/auth/request-reset', fields);
  }
  reset(fields: { token: string; password: string }) {
    return this.post<{ message?: string }>('/api/auth/reset-password', fields);
  }
  async verify(fields: { token: string }): Promise<SessionInfo> {
    await this.post<{ message?: string }>('/api/auth/verify-email', fields);
    return this.session();
  }
  async logout(): Promise<SessionInfo> {
    await this.post<{ message?: string }>('/api/auth/logout', {});
    this.csrf = '';
    return this.session();
  }
  async usage(signal?: AbortSignal): Promise<UsageInfo> {
    const data = await this.request<Partial<UsageInfo>>('/api/usage', { signal });
    if (typeof data.used_minutes !== 'number' || typeof data.limit_minutes !== 'number') {
      throw new ApiError('服务返回的额度数据格式不正确，请重试。', 502, 'INVALID_RESPONSE');
    }
    const daily = data.daily;
    return {
      used_minutes: data.used_minutes,
      limit_minutes: data.limit_minutes,
      period: data.period || '本月',
      period_end: data.period_end,
      resets_at: data.resets_at,
      remaining_minutes: data.remaining_minutes,
      submissions_paused: data.submissions_paused === true,
      active_jobs: data.active_jobs,
      daily:
        daily && typeof daily.limit_jobs === 'number' && typeof daily.used_jobs === 'number'
          ? {
              resets_at: daily.resets_at,
              limit_jobs: daily.limit_jobs,
              used_jobs: daily.used_jobs,
              limit_minutes: Number(daily.limit_minutes || 0),
              used_minutes: Number(daily.used_minutes || 0),
              remaining_minutes:
                typeof daily.remaining_minutes === 'number' ? daily.remaining_minutes : null,
            }
          : undefined,
      monthly_jobs: data.monthly_jobs,
      records: Array.isArray(data.records) ? data.records : [],
      llm: data.llm,
      global_budget_microunits: data.global_budget_microunits,
      global_spent_microunits: data.global_spent_microunits,
    };
  }
  deleteAccount(confirmation: string): Promise<null> {
    return this.request<null>('/api/account', {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm_email: confirmation }),
    });
  }

  upload(
    file: File,
    key: string,
    onProgress: (p: { sent: number; total: number; percent: number }) => void,
    signal?: AbortSignal,
  ): Promise<JobItem> {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      const extension = (file.name.split('.').pop() || '').toLowerCase();
      xhr.open('POST', '/api/uploads');
      xhr.timeout = 1800000;
      xhr.setRequestHeader('Content-Type', extension === 'mov' ? 'video/quicktime' : 'video/mp4');
      xhr.setRequestHeader('X-File-Extension', extension);
      xhr.setRequestHeader('Idempotency-Key', key);
      xhr.setRequestHeader('X-CSRF-Token', this.csrf);

      const abort = () => xhr.abort();
      const settle =
        <V,>(fn: (v: V) => void) =>
        (value: V) => {
          signal?.removeEventListener('abort', abort);
          fn(value);
        };
      const fail = settle(reject);
      const finish = settle(resolve);

      xhr.upload.onprogress = (event) => {
        if (event.lengthComputable) {
          onProgress({
            sent: event.loaded,
            total: event.total,
            percent: Math.round((event.loaded / event.total) * 100),
          });
        }
      };
      xhr.onload = () => {
        let data: {
          id?: string;
          error?: { message?: string; code?: string; details?: Record<string, unknown> };
        } = {};
        try {
          data = JSON.parse(xhr.responseText);
        } catch {
          data = {};
        }
        if (xhr.status >= 200 && xhr.status < 300) {
          if (typeof data.id !== 'string') {
            fail(new ApiError('未能确认任务编号，请刷新列表后再试。', 502, 'INVALID_RESPONSE'));
          } else {
            finish(data as JobItem);
          }
        } else {
          if (xhr.status === 401) this.onExpired();
          fail(
            new ApiError(
              data.error?.message || '上传未完成，请重试。',
              xhr.status,
              data.error?.code || 'UPLOAD_FAILED',
              data.error?.details,
            ),
          );
        }
      };
      xhr.onerror = () =>
        fail(new ApiError('未能确认上传结果。请刷新任务列表后重试；同一次上传不会重复创建任务。'));
      xhr.ontimeout = () => fail(new ApiError('上传超时，请检查网络后重试。', 0, 'TIMEOUT'));
      xhr.onabort = () => fail(new DOMException('上传已停止', 'AbortError'));

      if (signal?.aborted) {
        fail(new DOMException('上传已停止', 'AbortError'));
        return;
      }
      signal?.addEventListener('abort', abort, { once: true });
      xhr.send(file);
    });
  }
}
