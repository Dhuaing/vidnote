import { describe, expect, it } from 'vitest';
import { render } from '@testing-library/react';
import { parseMarkdown } from '../src/lib/markdown';

function renderMarkdown(markdown: string) {
  const parsed = parseMarkdown(markdown);
  const view = render(<div data-testid="prose">{parsed.nodes}</div>);
  return { parsed, view };
}

describe('parseMarkdown 安全渲染', () => {
  it('原始 script 标签只作为文本输出', () => {
    const { view } = renderMarkdown('<script>window.__xss = 1</script>');
    expect(view.container.querySelector('script')).toBeNull();
    expect((window as unknown as { __xss?: number }).__xss).toBeUndefined();
    expect(view.container.textContent).toContain('<script>');
  });

  it('内联 HTML 事件属性不会生成真实元素', () => {
    const { view } = renderMarkdown('<img src=x onerror="window.__xss=2">');
    expect(view.container.querySelector('img')).toBeNull();
    expect(view.container.textContent).toContain('onerror');
  });

  it('javascript: 与 data: 链接被拒绝，仅保留文本', () => {
    const js = renderMarkdown('[点我](javascript:alert(1))');
    expect(js.view.container.querySelector('a')).toBeNull();
    expect(js.view.container.textContent).toContain('点我');
    js.view.unmount();

    const data = renderMarkdown('[数据](data:text/html,<b>x</b>)');
    expect(data.view.container.querySelector('a')).toBeNull();
  });

  it('http/https 链接保留并加固外链属性', () => {
    const { view } = renderMarkdown('[官网](https://example.com/docs)');
    const link = view.container.querySelector('a');
    expect(link?.getAttribute('href')).toBe('https://example.com/docs');
    expect(link?.getAttribute('rel')).toBe('noopener noreferrer');
    expect(link?.getAttribute('target')).toBe('_blank');
  });
});

describe('parseMarkdown 结构解析', () => {
  it('提取二级与三级标题用于目录', () => {
    const { parsed } = renderMarkdown('## 一、流程\n\n### 子标题\n\n正文');
    expect(parsed.headings.length).toBe(2);
    expect(parsed.headings[0]).toMatchObject({ title: '一、流程', level: 2 });
    expect(parsed.headings[1]).toMatchObject({ title: '子标题', level: 3 });
  });

  it('渲染表格', () => {
    const { view } = renderMarkdown('| 阶段 | 动作 |\n| --- | --- |\n| 复现 | 固定输入 |');
    const table = view.container.querySelector('table');
    expect(table).not.toBeNull();
    expect(table?.querySelectorAll('thead th').length).toBe(2);
    expect(table?.querySelectorAll('tbody tr').length).toBe(1);
  });

  it('代码块保留原文且不解析内部标记', () => {
    const { view } = renderMarkdown('\u0060\u0060\u0060text\n**不是粗体**\n\u0060\u0060\u0060');
    const pre = view.container.querySelector('pre');
    expect(pre?.textContent).toContain('**不是粗体**');
    expect(view.container.querySelector('strong')).toBeNull();
  });

  it('引用块与列表分别渲染', () => {
    const { view } = renderMarkdown('> 引用一句话\n\n- 第一项\n- 第二项');
    expect(view.container.querySelector('blockquote')?.textContent).toContain('引用一句话');
    expect(view.container.querySelectorAll('li').length).toBe(2);
  });
});
