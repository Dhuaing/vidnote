import { PageHeading } from '../components/Common';
import type {
  PalettePreference,
  Preferences,
  ReadingSize,
  SessionInfo,
  ThemePreference,
} from '../lib/types';

interface SettingsPageProps {
  session: SessionInfo | null;
  preferences: Preferences;
  onChangePreferences: (patch: Partial<Preferences>) => void;
  onLogout: () => void;
  onDeleteAccount: () => void;
}

const PALETTE_CHOICES: {
  value: PalettePreference;
  label: string;
}[] = [
  { value: 'cobalt', label: '冰雾钴蓝' },
  { value: 'indigo', label: '雾白深靛' },
  { value: 'paper', label: '宣纸赭红' },
  { value: 'sage', label: '云松青苔' },
  { value: 'ink', label: '珍珠石炭' },
];

export function SettingsPage({
  session,
  preferences,
  onChangePreferences,
  onLogout,
  onDeleteAccount,
}: SettingsPageProps) {
  const themeChoices: { value: ThemePreference; label: string }[] = [
    { value: 'system', label: '跟随系统' },
    { value: 'light', label: '浅色' },
    { value: 'dark', label: '深色' },
  ];

  return (
    <section>
      <PageHeading
        title="设置"
        subtitle="自定义空间配色、阅读偏好，查看当前部署模式与隐私边界。"
      />

      <div className="panel settings-section">
        <h2>阅读偏好</h2>

        <fieldset className="preference-options">
          <legend>配色方案</legend>
          {PALETTE_CHOICES.map((choice) => (
            <label key={choice.value} className="radio-option">
              <input
                type="radio"
                name="palette"
                value={choice.value}
                checked={preferences.palette === choice.value}
                onChange={() => onChangePreferences({ palette: choice.value })}
              />
              <span className="palette-swatch" data-swatch={choice.value} aria-hidden="true">
                <span className="palette-swatch-base" />
                <span className="palette-swatch-accent" />
              </span>
              <span>{choice.label}</span>
            </label>
          ))}
        </fieldset>

        <fieldset className="preference-options">
          <legend>颜色主题</legend>
          {themeChoices.map((choice) => (
            <label key={choice.value} className="radio-option">
              <input
                type="radio"
                name="theme"
                value={choice.value}
                checked={preferences.theme === choice.value}
                onChange={() => onChangePreferences({ theme: choice.value })}
              />
              <span>{choice.label}</span>
            </label>
          ))}
        </fieldset>

        <label className="field-label" htmlFor="reading-size-select">
          笔记字号
        </label>
        <select
          id="reading-size-select"
          value={preferences.size}
          onChange={(e) => onChangePreferences({ size: e.target.value as ReadingSize })}
        >
          <option value="compact">紧凑（14px）</option>
          <option value="normal">标准（16px）</option>
          <option value="large">大字号（19px）</option>
        </select>
      </div>

      <div className="panel settings-section">
        <h2>模型与数据</h2>
        <dl className="settings-details">
          <dt>运行模式</dt>
          <dd>{session?.mode === 'hosted' ? '托管学习空间' : '自部署 · 本机私有空间'}</dd>
          <dt>模型服务</dt>
          <dd className="mono">{session?.model_provider || '已配置的模型服务'}</dd>
          <dt>密钥策略</dt>
          <dd>API Key 仅通过服务端环境变量或 Docker Secrets 注入 Worker，网页与数据库绝不保存密钥。</dd>
          <dt>数据归属</dt>
          <dd>视频、转写与笔记默认仅属于当前私有工作区，删除任务会一并清理本地媒体与数据库记录。</dd>
        </dl>
      </div>

      {session?.capabilities.accounts && session.user && (
        <div className="panel settings-section">
          <h2>账户与安全</h2>
          <dl className="settings-details">
            <dt>登录邮箱</dt>
            <dd className="mono">{session.user.email}</dd>
            <dt>显示名称</dt>
            <dd>{session.user.display_name || '学习者'}</dd>
          </dl>
          <div className="settings-actions">
            <button type="button" className="button" onClick={onLogout}>
              退出登录
            </button>
            <button
              type="button"
              className="button danger"
              onClick={onDeleteAccount}
            >
              删除账户与全部数据
            </button>
          </div>
        </div>
      )}
    </section>
  );
}
