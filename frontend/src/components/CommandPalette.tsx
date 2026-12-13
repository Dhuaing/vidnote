import { useEffect, useMemo, useRef, useState } from 'react';
import { Icon, type IconName } from './Icons';
import { jobTitle, relativeTime, statusLabel } from '../lib/format';
import type { JobItem } from '../lib/types';

interface PaletteItem {
  id: string;
  group: string;
  title: string;
  meta: string;
  icon: IconName;
  action: () => void;
}

interface CommandPaletteProps {
  open: boolean;
  jobs: JobItem[];
  onClose: () => void;
  onNavigate: (path: string) => void;
  onCycleTheme: () => void;
}

export function CommandPalette({
  open,
  jobs,
  onClose,
  onNavigate,
  onCycleTheme,
}: CommandPaletteProps) {
  const [query, setQuery] = useState('');
  const [activeIndex, setActiveIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) return;
    setQuery('');
    setActiveIndex(0);
    const id = requestAnimationFrame(() => inputRef.current?.focus());
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onClose();
      }
    };
    document.addEventListener('keydown', onKey);
    return () => {
      cancelAnimationFrame(id);
      document.removeEventListener('keydown', onKey);
    };
  }, [open, onClose]);

  const items = useMemo<PaletteItem[]>(() => {
    const q = query.trim().toLowerCase();
    const notebooks = jobs
      .filter((j) => j.status === 'succeeded')
      .map((job) => ({
        id: `read-${job.id}`,
        group: '知识笔记本',
        title: jobTitle(job),
        meta: `${relativeTime(job.created_at)} · 打开精读`,
        icon: 'book' as IconName,
        action: () => onNavigate(`/read/${encodeURIComponent(job.id)}`),
      }));

    const tasks = jobs
      .filter((j) => j.status !== 'succeeded')
      .map((job) => ({
        id: `task-${job.id}`,
        group: '分析任务',
        title: jobTitle(job),
        meta: `${statusLabel(job)} · ${relativeTime(job.created_at)}`,
        icon: 'tasks' as IconName,
        action: () => onNavigate(`/tasks/${encodeURIComponent(job.id)}`),
      }));

    const shortcuts: PaletteItem[] = [
      {
        id: 'go-new',
        group: '快捷操作',
        title: '新建视频分析',
        meta: '上传 MP4 / MOV 视频',
        icon: 'plus',
        action: () => onNavigate('/new'),
      },
      {
        id: 'go-overview',
        group: '快捷操作',
        title: '返回学习工作台',
        meta: '首页空间',
        icon: 'overview',
        action: () => onNavigate('/overview'),
      },
      {
        id: 'go-library',
        group: '快捷操作',
        title: '打开我的知识库',
        meta: '沉浸书房视图',
        icon: 'book',
        action: () => onNavigate('/library'),
      },
      {
        id: 'go-usage',
        group: '快捷操作',
        title: '查看使用额度',
        meta: '分钟与模型用量',
        icon: 'usage',
        action: () => onNavigate('/usage'),
      },
      {
        id: 'toggle-theme',
        group: '快捷操作',
        title: '切换浅色 / 深色主题',
        meta: '系统 · 浅色 · 深色',
        icon: 'sun',
        action: onCycleTheme,
      },
    ];

    const all = [...notebooks, ...tasks, ...shortcuts];
    if (!q) return all.slice(0, 10);
    return all.filter(
      (item) => item.title.toLowerCase().includes(q) || item.meta.toLowerCase().includes(q),
    );
  }, [jobs, onCycleTheme, onNavigate, query]);

  useEffect(() => {
    setActiveIndex(0);
  }, [query]);

  if (!open) return null;

  const choose = (item: PaletteItem | undefined) => {
    if (!item) return;
    onClose();
    item.action();
  };

  return (
    <div
      className="palette-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="全局检索与快捷跳转"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="palette-card">
        <div className="palette-input-row">
          <Icon name="search" />
          <input
            ref={inputRef}
            type="search"
            value={query}
            placeholder="搜索知识笔记、任务，或跳转功能…"
            aria-label="搜索知识笔记与快捷命令"
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Escape') {
                e.preventDefault();
                onClose();
              } else if (e.key === 'ArrowDown') {
                e.preventDefault();
                setActiveIndex((prev) => (items.length ? (prev + 1) % items.length : 0));
              } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                setActiveIndex((prev) => (items.length ? (prev - 1 + items.length) % items.length : 0));
              } else if (e.key === 'Enter') {
                e.preventDefault();
                choose(items[activeIndex]);
              }
            }}
          />
          <button type="button" className="button quiet" onClick={onClose}>
            Esc
          </button>
        </div>

        <ul className="palette-list" role="listbox">
          {items.length === 0 ? (
            <li className="palette-empty muted">没有找到匹配的内容。</li>
          ) : (
            items.map((item, idx) => (
              <li key={item.id}>
                <button
                  type="button"
                  role="option"
                  aria-selected={idx === activeIndex}
                  className={`palette-item${idx === activeIndex ? ' active' : ''}`}
                  onMouseEnter={() => setActiveIndex(idx)}
                  onClick={() => choose(item)}
                >
                  <span className="palette-item-icon" aria-hidden="true">
                    <Icon name={item.icon} />
                  </span>
                  <span className="palette-item-body">
                    <strong>{item.title}</strong>
                    <small className="muted">
                      {item.group} · {item.meta}
                    </small>
                  </span>
                  <Icon name="chevronRight" className="palette-chevron" />
                </button>
              </li>
            ))
          )}
        </ul>
      </div>
    </div>
  );
}
