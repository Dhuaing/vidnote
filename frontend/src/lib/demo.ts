import { ApiError } from './api';
import type { DvaApi, JobItem, JobResult, SessionInfo, UsageInfo, UserInfo } from './types';

const wait = (duration = 180, signal?: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', abort);
      resolve();
    }, duration);
    function abort() {
      clearTimeout(timer);
      signal?.removeEventListener('abort', abort);
      reject(new DOMException('已停止请求', 'AbortError'));
    }
    if (signal?.aborted) abort();
    else signal?.addEventListener('abort', abort, { once: true });
  });

const copy = <T,>(data: T): T => structuredClone(data);
const makeId = (n: number) => `10000000-0000-4000-8000-${String(n).padStart(12, '0')}`;

const DEMO_READING: JobResult = {
  markdown:
    '# 把问题解决过程，变成可以复用的经验\n\n## 一、先建立可验证的流程\n\n不要急于堆叠工具。先把目标、输入、验收方式写清楚，再拆成可以独立检查的步骤。\n\n- 为每一个步骤定义完成条件，而不是只记录“做过了”。（V1）\n- 修改前保留可复现的最小输入，逐步排除依赖。（V1）\n\n## 二、遇到问题时如何定位\n\n### 从现象回到证据\n\n先保留错误出现时的输入和环境，再比较正常与异常的差异。每次只改变一个条件，检查原来的问题是否消失。\n\n> 经验需要可核对的原文，也需要说明适用条件。\n\n```text\n复现问题 → 缩小范围 → 验证原因 → 修改 → 回归检查\n```\n\n## 三、把个人经验变成团队习惯\n\n| 具体做法 | 为什么有用 |\n| --- | --- |\n| 在结束时写下判断依据 | 让后续决策可以追溯 |\n| 为交接保留最小示例 | 减少反复解释的成本 |\n\n**学习提示：**选择一个正在处理的问题，用相同的步骤复盘一次。这些内容是界面演示材料，不来自真实创作者。\n',
  points: [
    {
      content: '为每一步定义完成条件，再开始执行。',
      quote: '每一个步骤都先说明怎样才算完成。',
      source_label: 'V1',
      source_t: 18,
    },
    {
      content: '保留最小复现输入，逐项排除影响因素。',
      quote: '先保留可复现的最小输入，再逐步排除依赖。',
      source_label: 'V1',
      source_t: 76,
    },
    {
      content: '结束后记录判断依据，便于团队交接和复盘。',
      quote: '把当时为什么这样判断写下来，交接时就不需要重新猜。',
      source_label: 'V1',
      source_t: null,
    },
  ],
};

interface DemoJob extends JobItem {
  started?: number;
}

export class DemoApi implements DvaApi {
  onExpired: () => void = () => {};
  user: UserInfo | null = {
    email: 'learner@example.com',
    display_name: '演示学习者',
    email_verified: true,
  };
  pendingEmail = '';
  keys = new Map<string, string>();
  jobs: DemoJob[];

  constructor() {
    const now = Date.now();
    const make = (
      n: number,
      title: string,
      status: JobItem['status'],
      stage: string,
      agoMinutes: number,
    ): DemoJob => ({
      id: makeId(n),
      title,
      status,
      stage,
      attempts: 1,
      error_code: status === 'failed' ? 'JOB_FAILED' : null,
      created_at: new Date(now - agoMinutes * 60000).toISOString(),
      completed_stages:
        status === 'succeeded'
          ? ['extract', 'knowledge']
          : stage === 'knowledge'
            ? ['extract']
            : [],
    });
    this.jobs = [
      make(1, '从零建立一个可复盘的工作流程', 'succeeded', 'knowledge', 40),
      make(2, '把客户反馈整理成改进动作', 'succeeded', 'knowledge', 180),
      make(3, '团队协作中的问题定位与交接', 'running', 'extract', 8),
      make(4, '一次文件处理失败的分析', 'failed', 'extract', 300),
    ];
  }

  async session(): Promise<SessionInfo> {
    await wait();
    return {
      csrf_token: 'demo-only',
      mode: 'hosted',
      model_provider: '演示模型服务（不会联网）',
      user: copy(this.user),
      capabilities: { accounts: true, usage: true, submissions_paused: false },
      demo: true,
    };
  }

  private advance(): void {
    for (const job of this.jobs) {
      if (!job.started || !['queued', 'running'].includes(job.status) || job.stage === 'deleting') {
        continue;
      }
      const age = Date.now() - job.started;
      job.status = age < 900 ? 'queued' : age < 3600 ? 'running' : 'succeeded';
      job.stage = age < 900 ? 'queued' : age < 2200 ? 'extract' : 'knowledge';
      job.completed_stages =
        age < 2200 ? [] : age < 3600 ? ['extract'] : ['extract', 'knowledge'];
    }
  }

  async listJobs(): Promise<JobItem[]> {
    await wait();
    this.advance();
    return copy(this.jobs);
  }

  async getJob(key: string, signal?: AbortSignal): Promise<JobItem> {
    await wait(160, signal);
    this.advance();
    const job = this.jobs.find((j) => j.id === key);
    if (!job) throw new ApiError('任务已移除。', 404, 'NOT_FOUND');
    return copy(job);
  }

  async getResult(key: string, signal?: AbortSignal): Promise<JobResult> {
    const job = await this.getJob(key, signal);
    if (job.status !== 'succeeded') throw new ApiError('结果尚未就绪。', 409, 'RESULT_NOT_READY');
    return copy(DEMO_READING);
  }

  async export(key: string): Promise<Blob> {
    const res = await this.getResult(key);
    return new Blob([res.markdown], { type: 'text/markdown;charset=utf-8' });
  }

  async cancel(key: string): Promise<JobItem> {
    const job = await this.getJob(key);
    if (['queued', 'running', 'retrying'].includes(job.status)) {
      const target = this.jobs.find((j) => j.id === key);
      if (target) target.status = 'cancelled';
    }
    return this.getJob(key);
  }

  async remove(key: string): Promise<{ status: string } | null> {
    await this.getJob(key);
    const target = this.jobs.find((j) => j.id === key);
    if (target) {
      target.status = 'cancelled';
      target.stage = 'deleting';
      setTimeout(() => {
        this.jobs = this.jobs.filter((j) => j.id !== key);
      }, 900);
    }
    return { status: 'deleting' };
  }

  async upload(
    file: File,
    key: string,
    progress: (p: { sent: number; total: number; percent: number }) => void,
    signal?: AbortSignal,
  ): Promise<JobItem> {
    for (let sent = 0; sent <= 100; sent += 25) {
      await wait(90, signal);
      progress({ sent: (file.size * sent) / 100, total: file.size, percent: sent });
    }
    if (this.keys.has(key)) return this.getJob(this.keys.get(key)!);
    if (this.jobs.some((j) => j.started && ['queued', 'running', 'retrying'].includes(j.status))) {
      throw new ApiError('已有演示任务正在处理，请等待或取消。', 409, 'ACTIVE_JOB_EXISTS');
    }
    const job: DemoJob = {
      id: crypto.randomUUID(),
      title: file.name.replace(/\.[^.]+$/, ''),
      status: 'queued',
      stage: 'queued',
      attempts: 0,
      error_code: null,
      created_at: new Date().toISOString(),
      completed_stages: [],
      started: Date.now(),
    };
    this.jobs.unshift(job);
    this.keys.set(key, job.id);
    return copy(job);
  }

  async login({ email, password }: { email: string; password: string }): Promise<SessionInfo> {
    await wait();
    if (!email || password.length < 8) {
      throw new ApiError('请输入有效邮箱和至少 8 位演示密码。', 422);
    }
    this.user = { email, display_name: email.split('@')[0], email_verified: true };
    return this.session();
  }

  async register({
    email,
    invite_code,
  }: {
    email: string;
    password: string;
    invite_code: string;
  }) {
    await wait();
    if (invite_code !== 'DVA-DEMO') throw new ApiError('演示邀请码为 DVA-DEMO。', 422);
    this.pendingEmail = email;
    return { message: '演示注册成功，请完成邮箱验证。', dev_token: 'demo-verify-token' };
  }

  async forgot(_fields: { email: string }) {
    await wait();
    return { message: '演示：如果该邮箱已注册，重置说明已生成。', dev_token: 'demo-reset-token' };
  }

  async reset({ token }: { token: string; password: string }) {
    await wait();
    if (!token) throw new ApiError('请使用有效的重置链接。', 422);
    return { message: '演示密码已更新，请重新登录。' };
  }

  async verify({ token }: { token: string }): Promise<SessionInfo> {
    await wait();
    if (!token) throw new ApiError('请输入验证信息。', 422);
    if (this.pendingEmail) {
      this.user = { email: this.pendingEmail, display_name: '新学习者', email_verified: true };
    }
    return this.session();
  }

  async resend() {
    await wait();
    return { ok: true };
  }

  async logout(): Promise<SessionInfo> {
    await wait();
    this.user = null;
    return this.session();
  }

  async usage(signal?: AbortSignal): Promise<UsageInfo> {
    await wait(200, signal);
    return {
      used_minutes: 42,
      limit_minutes: 120,
      period: '本月',
      remaining_minutes: 78,
      submissions_paused: false,
      active_jobs: { limit: 2, active: 1 },
      daily: {
        limit_jobs: 5,
        used_jobs: 2,
        limit_minutes: 60,
        used_minutes: 42,
        remaining_minutes: 18,
      },
      monthly_jobs: { limit: 0, used: 2 },
      records: [
        { date: '12月08日', title: '工作流程与问题复盘', minutes: 18, status: '已完成' },
        { date: '12月07日', title: '客户反馈与改进动作', minutes: 24, status: '已完成' },
      ],
    };
  }

  async deleteAccount(confirmation: string): Promise<null> {
    await wait();
    if (confirmation !== this.user?.email) throw new ApiError('确认邮箱不一致。', 422);
    this.jobs = [];
    this.user = null;
    return null;
  }
}
