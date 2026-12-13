import { Icon, type IconName } from './Icons';

interface DockTab {
  route: string;
  label: string;
  icon: IconName;
  badge?: number;
}

interface BottomDockProps {
  currentNav: string;
  activeCount: number;
}

export function BottomDock({ currentNav, activeCount }: BottomDockProps) {
  const leftTabs: DockTab[] = [
    { route: 'overview', label: '工作台', icon: 'overview' },
    { route: 'library', label: '知识库', icon: 'book' },
  ];

  const rightTabs: DockTab[] = [
    { route: 'tasks', label: '任务', icon: 'tasks', badge: activeCount },
    { route: 'usage', label: '额度', icon: 'usage' },
    { route: 'settings', label: '设置', icon: 'settings' },
  ];

  const renderTab = (item: DockTab) => {
    const selected = currentNav === item.route;
    return (
      <a
        key={item.route}
        href={`#/${item.route}`}
        data-route={item.route}
        className={`dock-item${selected ? ' selected' : ''}`}
        aria-current={selected ? 'page' : undefined}
      >
        <span className="dock-icon-wrap">
          <Icon name={item.icon} />
          {item.badge ? (
            <span className="dock-badge" aria-label={`${item.badge} 个处理中`}>
              {item.badge}
            </span>
          ) : null}
        </span>
        <span className="dock-label">{item.label}</span>
      </a>
    );
  };

  return (
    <div className="dock-shell">
      <nav id="main-nav" className="bottom-dock" aria-label="主导航">
        {leftTabs.map(renderTab)}

        <a
          href="#/new"
          data-route="new"
          className={`dock-fab${currentNav === 'new' ? ' selected' : ''}`}
          aria-label="新建分析"
          aria-current={currentNav === 'new' ? 'page' : undefined}
          title="新建视频分析"
        >
          <Icon name="plus" />
        </a>

        {rightTabs.map(renderTab)}
      </nav>
    </div>
  );
}
