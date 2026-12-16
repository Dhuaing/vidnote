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
  workspace?: { id: string; name: string } | null;
  capabilities: {
    accounts: boolean;
    usage: boolean;
    delete_account?: boolean;
    submissions_paused?: boolean;
    url_ingest?: boolean;
    collection_max_videos?: number | null;
    cookies_manager?: boolean;
  };
  demo?: boolean;
}

export interface JobItem {
  id: string;
  title?: string;
  source_type?: 'upload' | 'url';
  status: JobStatus;
  stage: string;
  attempts: number;
  error_code: string | null;
  created_at: string;
  completed_stages: string[];
}

export type LinkIngestMode = 'single' | 'collection';

export interface LinkSubmitPayload {
  text: string;
  mode: LinkIngestMode;
  max_videos?: number | null;
}

export interface LinkSubmitResponse {
  mode: LinkIngestMode;
  job: JobItem;
  jobs: JobItem[];
  admitted: number;
  total_discovered: number;
  max_videos?: number | null;
  skipped_by_limit?: number;
  limit_message?: string;
}

export interface CookieDomainSummary {
  domain: string;
  count: number;
}

export interface CookiesStatus {
  configured: boolean;
  source: 'managed' | 'env' | null;
  writable: boolean;
  domains: CookieDomainSummary[];
  entry_count: number;
  updated_at: string | null;
  env_missing?: boolean;
  parse_error?: boolean;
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
  period_end?: string;
  resets_at?: string;
  remaining_minutes?: number;
  records: UsageRecord[];
  submissions_paused?: boolean;
  active_jobs?: { limit: number; active: number };
  daily?: {
    resets_at?: string;
    limit_jobs: number;
    used_jobs: number;
    limit_minutes: number;
    used_minutes: number;
    remaining_minutes: number | null;
  };
  monthly_jobs?: { limit: number; used: number };
  llm?: {
    llm_calls: number;
    input_tokens: number;
    cached_tokens: number;
    output_tokens: number;
    cost_microunits: number;
  };
  global_budget_microunits?: number;
  global_spent_microunits?: number;
}

export type ThemePreference = 'system' | 'light' | 'dark';
export type ReadingSize = 'compact' | 'normal' | 'large';
export type PalettePreference = 'cobalt' | 'indigo' | 'paper' | 'sage' | 'ink';

export interface Preferences {
  theme: ThemePreference;
  size: ReadingSize;
  palette: PalettePreference;
}

export interface VidNoteApi {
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
  submitLink?(payload: LinkSubmitPayload, key: string): Promise<LinkSubmitResponse>;
  getCookiesStatus?(signal?: AbortSignal): Promise<CookiesStatus>;
  saveCookies?(content: string): Promise<CookiesStatus>;
  deleteCookies?(): Promise<CookiesStatus>;
  login(fields: { email: string; password: string }): Promise<SessionInfo>;
  register(fields: { email: string; password: string; invite_code: string }): Promise<{ message?: string; dev_token?: string }>;
  forgot(fields: { email: string }): Promise<{ message?: string; dev_token?: string }>;
  reset(fields: { token: string; password: string }): Promise<{ message?: string }>;
  verify(fields: { token: string }): Promise<SessionInfo>;
  logout(): Promise<SessionInfo>;
  usage(signal?: AbortSignal): Promise<UsageInfo>;
  deleteAccount(confirmation: string): Promise<null>;
}
