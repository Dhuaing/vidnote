import type { JobItem } from './types';

export function jobTitle(job: JobItem): string {
  return job.title || `视频分析 · ${job.id.slice(0, 8)}`;
}

export function statusLabel(job: JobItem): string {
  if (job.stage === 'deleting') return '正在删除';
  switch (job.status) {
    case 'queued':
      return '排队中';
    case 'running':
      return '分析中';
    case 'retrying':
      return '等待重试';
    case 'succeeded':
      return '已完成';
    case 'failed':
      return '分析失败';
    case 'cancelled':
      return '已取消';
    default:
      return job.status;
  }
}

export function stageLabel(job: JobItem): string {
  if (job.stage === 'deleting') return '正在清理原始媒体与结果记录';
  if (job.status === 'succeeded') return '学习笔记已整理完成，可随时阅读与核对原文';
  if (job.status === 'cancelled') return '任务已停止，不再继续处理';
  if (job.status === 'failed') return errorExplanation(job.error_code);
  if (job.status === 'queued') return '任务已进入队列，等待后台 Worker 领取';
  if (job.stage === 'fetch') return '正在通过链接抓取并校验视频文件';
  if (job.stage === 'extract') return '正在提取语音转写与画面文字';
  if (job.stage === 'knowledge') return '正在提炼经验条目并整理为结构化笔记';
  return '后台正在处理';
}

export function errorExplanation(code: string | null): string {
  switch (code) {
    case 'OWNER_UNAVAILABLE':
      return '当前工作区账户不可用，任务已中止。';
    case 'ATTEMPTS_EXHAUSTED':
      return '多次重试后仍未完成，请检查模型服务或媒体文件后重试。';
    case 'UNSUPPORTED_SOURCE':
      return '当前来源类型不受支持。';
    case 'TRANSIENT_FAILURE':
      return '外部模型或处理临时异常，系统会自动重试。';
    case 'URL_AUTH_REQUIRED':
      return '该平台链接需要登录态才能抓取；自部署可在「设置页」上传浏览器导出的 cookies.txt，或下载视频后本地上传。';
    case 'URL_TOO_LARGE':
      return '目标视频超过 200MiB 体积上限。';
    case 'URL_TOO_LONG':
      return '目标视频超过单条最长 2 小时限制。';
    case 'URL_UNSUPPORTED':
      return '暂不支持解析该链接格式，请确认是具体视频页或下载后本地上传。';
    case 'URL_UNAVAILABLE':
      return '目标视频不可用或非公开内容。';
    case 'UNSAFE_URL':
      return '链接指向受限地址，已被安全策略拦截。';
    case 'URL_FETCH_FAILED':
    case 'URL_TIMEOUT':
    case 'URL_UNREACHABLE':
      return '链接视频抓取失败或超时，请稍后重试或改用本地上传。';
    default:
      return '处理未能完成，可以重新提交或查看后台日志。';
  }
}

export function formatTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return new Intl.DateTimeFormat('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(date);
}

export function formatTimestamp(seconds: number | null | undefined): string {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) {
    return '视频级来源';
  }
  const mins = Math.floor(seconds / 60)
    .toString()
    .padStart(2, '0');
  const secs = Math.floor(seconds % 60)
    .toString()
    .padStart(2, '0');
  return `${mins}:${secs}`;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function isActiveJob(job: JobItem): boolean {
  return ['queued', 'running', 'retrying'].includes(job.status) || job.stage === 'deleting';
}

export function greetingByHour(now = new Date()): string {
  const hour = now.getHours();
  if (hour < 6) return '夜深了';
  if (hour < 12) return '上午好';
  if (hour < 14) return '中午好';
  if (hour < 18) return '下午好';
  return '晚上好';
}

export function relativeTime(iso: string, now = Date.now()): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const diffMs = Math.max(0, now - date.getTime());
  const mins = Math.floor(diffMs / 60000);
  if (mins < 2) return '刚刚';
  if (mins < 60) return `${mins} 分钟前`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours} 小时前`;
  const days = Math.floor(hours / 24);
  if (days === 1) return '昨天';
  if (days < 7) return `${days} 天前`;
  return formatTime(iso);
}

export function stagePercent(job: JobItem): number | null {
  if (job.stage === 'deleting') return null;
  if (job.status === 'succeeded') return 100;
  if (job.status === 'queued') return 12;
  if (job.stage === 'fetch') return 28;
  if (job.stage === 'extract') return 54;
  if (job.stage === 'knowledge') return 82;
  return null;
}
