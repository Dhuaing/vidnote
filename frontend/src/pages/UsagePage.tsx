import { useEffect, useState } from 'react';
import { ErrorState, LoadingState, PageHeading } from '../components/Common';
import { Icon } from '../components/Icons';
import type { DvaApi, SessionInfo, UsageInfo } from '../lib/types';

interface UsagePageProps {
  api: DvaApi;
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
          <p className="quota-number">
            {usage.used_minutes}{' '}
            <span>/ {usage.limit_minutes} 分钟</span>
          </p>
          <progress max={usage.limit_minutes} value={usage.used_minutes} />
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
