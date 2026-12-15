import { useEffect, useState } from 'react';
import { ErrorState, LoadingState, PageHeading } from '../components/Common';
import { Icon } from '../components/Icons';
import type { VidNoteApi, SessionInfo, UsageInfo } from '../lib/types';

interface UsagePageProps {
  api: VidNoteApi;
  session: SessionInfo | null;
}

export function UsagePage({ api, session }: UsagePageProps) {
  const [usage, setUsage] = useState<UsageInfo | null>(null);
  const [loading, setLoading] = useState(Boolean(session?.capabilities.usage));
  const [error, setError] = useState('');

  useEffect(() => {
    if (!session?.capabilities.usage) return;
    const controller = new AbortController();
    setLoading(true);
    setError('');
    api
      .usage(controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) {
          setUsage(data);
          setLoading(false);
        }
      })
      .catch((err: Error) => {
        if (!controller.signal.aborted && err.name !== 'AbortError') {
          setError(err.message || '无法加载额度数据。');
          setLoading(false);
        }
      });
    return () => controller.abort();
  }, [api, session]);

  return (
    <section>
      <PageHeading
        title="使用额度"
        subtitle="透明查看当前空间的模型用量与处理时长统计。"
      />

      {!session?.capabilities.usage ? (
        <div className="panel mode-explanation">
          <Icon name="usage" />
          <h2>当前为自部署 BYOK 模式</h2>
          <p className="muted">
            本机自部署由你自己配置的模型 API Key 承担调用费用，不设平台月度分钟上限。你可以在服务端环境变量或模型服务商后台查看真实账单。
          </p>
          <a className="button" href="#/settings">
            查看模型与数据设置
          </a>
        </div>
      ) : loading ? (
        <LoadingState message="正在读取额度信息…" />
      ) : error || !usage ? (
        <ErrorState message={error || '暂时无法读取额度。'} />
      ) : (
        <div className="panel quota-panel">
          <p className="section-kicker">{usage.period}媒体处理额度</p>
          {usage.submissions_paused && (
            <p className="guard-alert" role="status">
              平台已暂停接收新任务：已有笔记仍可阅读与导出，恢复后即可继续上传。
            </p>
          )}
          <p className="quota-number">
            {usage.used_minutes}{' '}
            <span>/ {usage.limit_minutes} 分钟</span>
          </p>
          <progress max={usage.limit_minutes} value={usage.used_minutes} />
          {typeof usage.remaining_minutes === 'number' && (
            <p className="muted small">剩余 {usage.remaining_minutes} 分钟；删除笔记不会退还已处理时长。</p>
          )}
          <div className="quota-lines muted small">
            {usage.active_jobs && (
              <span>
                并行任务：{usage.active_jobs.active} / {usage.active_jobs.limit}
                （达到上限时需等待或取消现有任务）
              </span>
            )}
            {usage.daily && usage.daily.limit_minutes > 0 && (
              <span>
                今日媒体额度：{usage.daily.used_minutes} / {usage.daily.limit_minutes} 分钟
                {typeof usage.daily.remaining_minutes === 'number'
                  ? `，剩余 ${usage.daily.remaining_minutes} 分钟`
                  : ''}
                （每日 00:00 UTC 重置）
              </span>
            )}
            {usage.daily && usage.daily.limit_jobs > 0 && (
              <span>
                今日任务数：{usage.daily.used_jobs} / {usage.daily.limit_jobs}（每日 00:00 UTC 重置）
              </span>
            )}
            {usage.monthly_jobs && usage.monthly_jobs.limit > 0 && (
              <span>
                本月任务数：{usage.monthly_jobs.used} / {usage.monthly_jobs.limit}
              </span>
            )}
          </div>
          {usage.llm && (
            <dl className="settings-details">
              <dt>模型调用</dt>
              <dd>
                {usage.llm.llm_calls} 次 · 输入 {usage.llm.input_tokens} / 输出{' '}
                {usage.llm.output_tokens} tokens
              </dd>
              <dt>模型成本估算</dt>
              <dd>¥{(usage.llm.cost_microunits / 1_000_000).toFixed(4)}（本地估算，非账单）</dd>
              {typeof usage.global_budget_microunits === 'number' &&
                usage.global_budget_microunits > 0 && (
                  <>
                    <dt>全站月度预算</dt>
                    <dd>
                      已用 ¥{(Number(usage.global_spent_microunits || 0) / 1_000_000).toFixed(2)} / ¥
                      {(usage.global_budget_microunits / 1_000_000).toFixed(2)}
                    </dd>
                  </>
                )}
            </dl>
          )}
          <div className="table-scroll">
            <table>
              <thead>
                <tr>
                  <th scope="col">日期</th>
                  <th scope="col">分析主题</th>
                  <th scope="col">时长</th>
                  <th scope="col">状态</th>
                </tr>
              </thead>
              <tbody>
                {usage.records.length === 0 && (
                  <tr>
                    <td colSpan={4} className="muted">
                      暂无按任务的额度明细；账本按自然月汇总。
                    </td>
                  </tr>
                )}
                {usage.records.map((rec, idx) => (
                  <tr key={`${rec.date}-${idx}`}>
                    <td className="mono">{rec.date}</td>
                    <td>{rec.title}</td>
                    <td className="mono">{rec.minutes} 分钟</td>
                    <td>{rec.status}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </section>
  );
}
