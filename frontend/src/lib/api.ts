import type { DvaApi, JobItem, JobResult, SessionInfo, UsageInfo } from './types';

export class ApiError extends Error {
  status: number;
  code: string;

  constructor(message: string, status = 0, code = 'NETWORK_ERROR') {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
  }
}

export class HttpApi implements DvaApi {
  csrf = '';
  onExpired: () => void = () => {};

  async request<T = unknown>(
    path: string,
    { signal, raw = false, ...options }: RequestInit & { raw?: boolean } = {},
  ): Promise<T> {
    const controller = new AbortController();
    const abort = () => controller.abort();
    if (signal?.aborted) controller.abort();
    signal?.addEventListener('abort', abort, { once: true });
    const timeout = setTimeout(() => controller.abort('timeout'), 20000);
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
          error?: { message?: string; code?: string };
        };
        if (response.status === 401) this.onExpired();
        throw new ApiError(
          data.error?.message ||
            (response.status === 404
              ? '当前服务未提供此功能或记录已移除。'
              : '请求未完成，请稍后重试。'),
          response.status,
          data.error?.code || 'REQUEST_FAILED',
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
    this.csrf = data.csrf_token || '';
    if (!this.csrf) {
      throw new ApiError('会话信息尚未就绪，请刷新页面。', 502, 'INVALID_RESPONSE');
    }
    return {
      mode: 'selfhosted',
      model_provider: '已配置的模型服务',
      user: null,
      capabilities: { accounts: false, usage: false },
      ...data,
      csrf_token: this.csrf,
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

  private post<T>(path: string, fields: Record<string, unknown>): Promise<T> {
    return this.request<T>(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(fields),
    });
  }

  login(fields: { email: string; password: string }): Promise<SessionInfo> {
    return this.post('/api/auth/login', fields);
  }
  register(fields: { email: string; password: string; invite_code: string }) {
    return this.post<{ email: string; needs_verification?: boolean }>('/api/auth/register', fields);
  }
  forgot(fields: { email: string }) {
    return this.post<{ email: string }>('/api/auth/forgot-password', fields);
  }
  reset(fields: { token: string; password: string }) {
    return this.post<{ ok: boolean }>('/api/auth/reset-password', fields);
  }
  verify(fields: { token: string }): Promise<SessionInfo> {
    return this.post('/api/auth/verify-email', fields);
  }
  resend() {
    return this.post<{ ok: boolean }>('/api/auth/resend-verification', {});
  }
  logout(): Promise<null> {
    return this.post('/api/auth/logout', {});
  }
  usage(signal?: AbortSignal): Promise<UsageInfo> {
    return this.request<UsageInfo>('/api/usage', { signal });
  }
  deleteAccount(confirmation: string): Promise<null> {
    return this.request<null>('/api/account', {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirmation }),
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
        let data: { id?: string; error?: { message?: string; code?: string } } = {};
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
