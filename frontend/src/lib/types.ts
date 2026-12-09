export type JobStatus = 'queued' | 'running' | 'retrying' | 'succeeded' | 'failed' | 'cancelled';

export interface UserInfo {
  email: string;
  display_name?: string;
  email_verified?: boolean;
}

export interface SessionInfo {
  csrf_token: string;
  mode: 'selfhosted' | 'hosted';
  model_provider: string;
  user: UserInfo | null;
  capabilities: {
    accounts: boolean;
    usage: boolean;
  };
  demo?: boolean;
}

export interface JobItem {
  id: string;
  title?: string;
  status: JobStatus;
  stage: string;
  attempts: number;
  error_code: string | null;
  created_at: string;
  completed_stages: string[];
}

export interface SourcePoint {
  content: string;
  quote: string;
  source_label: string;
  source_t: number | null;
}

export interface JobResult {
  markdown: string;
  points: SourcePoint[];
}

export interface UploadProgress {
  sent?: number;
  total?: number;
  percent: number;
  phase: 'idle' | 'transferring' | 'confirming' | 'done' | 'error';
}

export interface UsageRecord {
  date: string;
  title: string;
  minutes: number;
  status: string;
}

export interface UsageInfo {
  used_minutes: number;
  limit_minutes: number;
  period: string;
  records: UsageRecord[];
}

export type ThemePreference = 'system' | 'light' | 'dark';
export type ReadingSize = 'compact' | 'normal' | 'large';

export interface Preferences {
  theme: ThemePreference;
  size: ReadingSize;
}

export interface DvaApi {
  csrf?: string;
  onExpired: () => void;
  session(): Promise<SessionInfo>;
  listJobs(): Promise<JobItem[]>;
  getJob(id: string, signal?: AbortSignal): Promise<JobItem>;
  getResult(id: string, signal?: AbortSignal): Promise<JobResult>;
  export(id: string): Promise<Blob>;
  cancel(id: string): Promise<JobItem>;
  remove(id: string): Promise<{ status: string } | null>;
  upload(
    file: File,
    key: string,
    onProgress: (p: { sent: number; total: number; percent: number }) => void,
    signal?: AbortSignal,
  ): Promise<JobItem>;
  login(fields: { email: string; password: string }): Promise<SessionInfo>;
  register(fields: { email: string; password: string; invite_code: string }): Promise<{ email: string; needs_verification?: boolean }>;
  forgot(fields: { email: string }): Promise<{ email: string }>;
  reset(fields: { token: string; password: string }): Promise<{ ok: boolean }>;
  verify(fields: { token: string }): Promise<SessionInfo>;
  resend(): Promise<{ ok: boolean }>;
  logout(): Promise<null>;
  usage(signal?: AbortSignal): Promise<UsageInfo>;
  deleteAccount(confirmation: string): Promise<null>;
}
