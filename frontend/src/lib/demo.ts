import { ApiError } from './api';
import type {
  JobItem,
  JobResult,
  LinkSubmitPayload,
  LinkSubmitResponse,
  SessionInfo,
  UsageInfo,
  UserInfo,
  VidNoteApi,
} from './types';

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

const DEMO_READING_FEEDBACK: JobResult = {
  markdown:
    '# 把客户反馈整理成可落地的改进动作\n\n## 一、先把“情绪抱怨”还原成“触发场景”\n\n原始反馈往往混杂了结果感受和猜测原因。复盘时先把每一条声音拆成三段：当时在做什么、卡在哪一步、原本预期是什么。\n\n- 只记录可观察的事实，不把用户的“方案建议”直接当需求。（V1）\n- 按出现频率与阻塞程度做二维分桶，优先处理高频阻断项。（V1）\n\n## 二、从单点修补升级为机制防呆\n\n### 用最小改动消除重复出错\n\n同一个困惑如果一周出现三次以上，说明不是说明文档不够长，而是界面或默认配置本身让人容易选错。\n\n> 好的产品改进不是教用户记住规则，而是让正确的路径成为默认路径。\n\n```text\n收集原话 → 还原操作路径 → 归类根因 → 最小验证 → 回访确认\n```\n\n## 三、闭环回访与沉淀模板\n\n| 反馈类型 | 典型信号 | 推荐动作 |\n| --- | --- | --- |\n| 引导缺失 | 反复询问“第一步点哪里” | 缩短首屏路径、提供示例入口 |\n| 预期落差 | 觉得“处理太慢/没反应” | 增加阶段进度与明确耗时提示 |\n| 边界报错 | 踩中隐性配额或格式限制 | 提前在提交前校验并给出原因 |\n\n**示例说明：**本篇为 VidNote 在线体验内置的虚构学习笔记，用于演示多笔记切换、章节目录与原文时间戳溯源。\n',
  points: [
    {
      content: '先把客户原话还原为“操作步骤 + 卡点 + 预期”，再讨论方案。',
      quote: '不要一听见用户说要加个按钮就立刻画原型，先问他当时正准备完成什么事。',
      source_label: 'V1',
      source_t: 42,
    },
    {
      content: '同一类问题重复出现三次以上，应从默认配置与引导入手防呆。',
      quote: '一周被问三次以上的问题，改文档不如改默认路径。',
      source_label: 'V1',
      source_t: 135,
    },
    {
      content: '把长耗时的后台步骤拆成可见阶段，能显著降低用户焦虑。',
      quote: '用户不怕等三十秒，怕的是界面卡住不知道它还在不在干活。',
      source_label: 'V1',
      source_t: 248,
    },
    {
      content: '每次改动上线后挑三位原反馈用户做简短回访，验证根因是否消失。',
      quote: '修完不回访，就只能靠猜自己到底修对没有。',
      source_label: 'V1',
      source_t: 390,
    },
  ],
};

const DEMO_READING_RELEASE: JobResult = {
  markdown:
    '# 用结构化清单降低线上变更风险\n\n## 一、把隐性经验前置为发布前检查\n\n线上事故很少源于完全未知的难题，多数来自“以为记得但临时漏掉”的小步骤——例如环境变量拼写、数据库迁移顺序或回滚脚本没演练。\n\n- 变更前写清回滚判定条件，而不是出事后再临时讨论。（V1）\n- 密钥与配置变更采用双查过渡窗口，避免一刀切踢掉在线会话。（V1）\n\n## 二、可观测信号必须先于放量就位\n\n### 看得见才能收得住\n\n在把流量切到新版本之前，先确认三类信号：核心接口错误率、后台队列积压年龄、以及外部 API 预算消耗比例。\n\n> 没有回滚演练的备份，本质上只是一厢情愿的心理安慰。\n\n| 检查维度 | 放行门禁 | 异常兜底 |\n| --- | --- | --- |\n| 数据安全 | 备份可恢复且全表校验通过 | 立即切回上一个只读快照 |\n| 成本控制 | 全站预算设 80% 预警 / 100% 熔断 | 开启暂停开关保护既有只读服务 |\n| 权限边界 | 跨租户越权返回不可区分的 404 | 强制会话吊销与密钥轮换 |\n',
  points: [
    {
      content: '上线前先约定回滚触发条件与负责人，减少故障时决策摩擦。',
      quote: '真正省时间的不是写多快，而是出问题时三分钟内知道要不要回滚。',
      source_label: 'V1',
      source_t: 35,
    },
    {
      content: '密钥轮换应保留新旧并存的重叠窗口，做到对在线用户零中断。',
      quote: '同时校验新旧两把钥匙，等老页面自然刷新后再下线旧钥匙。',
      source_label: 'V1',
      source_t: 112,
    },
    {
      content: '在放量前设置预算硬熔断与只读降级开关，守住成本底线。',
      quote: '宁可暂时停掉新任务提交，也不要让已有笔记打不开或者账单失控。',
      source_label: 'V1',
      source_t: 220,
    },
  ],
};

const BUILTIN_DEMO_READINGS: Record<string, JobResult> = {
  [makeId(1)]: DEMO_READING,
  [makeId(2)]: DEMO_READING_FEEDBACK,
  [makeId(5)]: DEMO_READING_RELEASE,
};

function makeUploadedDemoReading(title: string): JobResult {
  const safeTitle = title.trim() || '新上传的演示视频';
  return {
    markdown:
      `# ${safeTitle}\n\n## 一、核心步骤提炼（模拟分析结果）\n\n这是一份由浏览器本地模拟生成的结构化学习笔记，用于演示 VidNote 从上传 MP4、后台阶段推进到精读与原文溯源的完整闭环。\n\n- 上传后自动完成格式签名校验、私有隔离落盘与后台队列调度。（V1）\n- 真实部署环境下，Worker 会运行语音转写（Whisper / 云端 Paraformer）与关键帧 OCR，再由大模型提炼为可核验章节。（V1）\n\n## 二、如何在自己机器上分析真实视频\n\n\`\`\`bash\ncp .env.example .env   # 填入你的 POSTGRES_PASSWORD 与 VIDNOTE_LLM_KEY\ndocker compose up -d --build\n\`\`\`\n\n> 在线体验版不联网、不上传文件，所有数据仅保存在当前浏览器内存中。\n`,
    points: [
      {
        content: '单文件上传后由独立 Worker 异步完成语音转写与画面文字识别。',
        quote: '真实自部署版会先抽音频转写、再抽关键帧做 OCR，原始视频处理后按期清理。',
        source_label: 'V1',
        source_t: 12,
      },
      {
        content: '每条提炼结论都附带原文引句与时间戳，方便随时核对出处。',
        quote: '右侧展开原文依据即可对照时间点回看，减少大模型臆造带来的误判。',
        source_label: 'V1',
        source_t: 58,
      },
    ],
  };
}

/** Create a tiny valid-header MP4 File in memory so demo visitors can test upload in one click. */
export function createDemoSampleFile(): File {
  const bytes = new Uint8Array(16 * 1024);
  // Minimal ISO-BMFF 'ftypisom' box header (passes MP4 magic-byte check)
  const header = [0x00, 0x00, 0x00, 0x18, 0x66, 0x74, 0x79, 0x70, 0x69, 0x73, 0x6f, 0x6d];
  bytes.set(header, 0);
  return new File([bytes], '产品演示-高效复盘工作流.mp4', { type: 'video/mp4' });
}

interface DemoJob extends JobItem {
  started?: number;
}

export class DemoApi implements VidNoteApi {
  onExpired: () => void = () => {};
  user: UserInfo | null = {
    email: 'learner@example.com',
    display_name: '演示学习者',
    email_verified: true,
  };
  pendingEmail = '';
  keys = new Map<string, string>();
  readings = new Map<string, JobResult>(Object.entries(BUILTIN_DEMO_READINGS));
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
      make(5, '用结构化清单降低线上变更风险', 'succeeded', 'knowledge', 480),
    ];
  }

  async session(): Promise<SessionInfo> {
    await wait();
    return {
      csrf_token: 'demo-only',
      mode: 'hosted',
      model_provider: '演示模型服务（不会联网）',
      user: copy(this.user),
      capabilities: {
        accounts: true,
        usage: true,
        submissions_paused: false,
        url_ingest: true,
        collection_max_videos: 10,
        cookies_manager: false,
      },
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
    return copy(this.readings.get(job.id) ?? DEMO_READING);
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
    this.readings.set(job.id, makeUploadedDemoReading(job.title || '新上传的演示视频'));
    return copy(job);
  }

  async submitLink(payload: LinkSubmitPayload, key: string): Promise<LinkSubmitResponse> {
    await wait(240);
    const match = (payload.text || '').match(/https?:\/\/[^\s]+/i);
    if (!match) {
      throw new ApiError('未识别到有效链接，请提供以 https:// 开头的视频地址。', 422, 'INVALID_URL');
    }
    const mode = payload.mode === 'collection' ? 'collection' : 'single';
    const cap = 10;
    if (mode === 'collection' && payload.max_videos && payload.max_videos > cap) {
      throw new ApiError(`公网托管模式单次主页/合集最多采集 ${cap} 条视频。`, 422, 'COLLECTION_LIMIT_EXCEEDED', {
        max_videos: cap,
      });
    }
    const count = mode === 'collection' ? Math.min(payload.max_videos || 3, 3) : 1;
    const created: DemoJob[] = [];
    for (let i = 0; i < count; i += 1) {
      const title =
        mode === 'collection'
          ? `链接合集演示第 ${i + 1} 讲 · 经验复盘`
          : '链接解析演示 · 拆解复杂问题';
      const job: DemoJob = {
        id: crypto.randomUUID(),
        title,
        source_type: 'url',
        status: 'queued',
        stage: 'queued',
        attempts: 0,
        error_code: null,
        created_at: new Date().toISOString(),
        completed_stages: [],
        started: Date.now() + i * 200,
      };
      this.jobs.unshift(job);
      this.keys.set(`${key}:${i}`, job.id);
      this.readings.set(job.id, makeUploadedDemoReading(title));
      created.push(copy(job));
    }
    return {
      mode,
      job: created[0],
      jobs: created,
      admitted: created.length,
      total_discovered: created.length,
      max_videos: mode === 'collection' ? cap : null,
      skipped_by_limit: 0,
      limit_message: '',
    };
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
    if (invite_code !== 'VIDNOTE-DEMO') throw new ApiError('演示邀请码为 VIDNOTE-DEMO。', 422);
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
