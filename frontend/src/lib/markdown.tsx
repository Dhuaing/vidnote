import React from 'react';

export interface MarkdownHeading {
  id: string;
  title: string;
  level: number;
}

export interface ParsedMarkdown {
  title: string;
  headings: MarkdownHeading[];
  nodes: React.ReactNode[];
}

function safeLink(value: string): string | null {
  try {
    const url = new URL(value);
    return url.protocol === 'https:' || url.protocol === 'http:' ? url.href : null;
  } catch {
    return null;
  }
}

function renderInline(value: string, keyPrefix: string, depth = 0): React.ReactNode[] {
  if (depth > 4) return [value];
  const pattern = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\n]+\*|\[[^\]\n]+\]\([^\s)]+\))/g;
  const out: React.ReactNode[] = [];
  let offset = 0;
  let idx = 0;
  for (const match of value.matchAll(pattern)) {
    const start = match.index ?? 0;
    if (start > offset) out.push(value.slice(offset, start));
    const token = match[0];
    const k = `${keyPrefix}-${idx++}`;
    if (token.startsWith('`')) {
      out.push(<code key={k}>{token.slice(1, -1)}</code>);
    } else if (token.startsWith('**')) {
      out.push(<strong key={k}>{renderInline(token.slice(2, -2), k, depth + 1)}</strong>);
    } else if (token.startsWith('*')) {
      out.push(<em key={k}>{renderInline(token.slice(1, -1), k, depth + 1)}</em>);
    } else {
      const parts = token.match(/^\[([^\]]+)\]\((.+)\)$/);
      const href = parts ? safeLink(parts[2]) : null;
      if (href && parts) {
        out.push(
          <a key={k} href={href} target="_blank" rel="noopener noreferrer">
            {parts[1]}
          </a>,
        );
      } else {
        out.push(token);
      }
    }
    offset = start + token.length;
  }
  if (offset < value.length) out.push(value.slice(offset));
  return out;
}

/**
 * Pure React Markdown renderer: never uses dangerouslySetInnerHTML.
 * Untrusted model text (including `<script>`) is always rendered as literal text.
 */
export function parseMarkdown(raw: string): ParsedMarkdown {
  const lines = String(raw || '')
    .replace(/\r\n/g, '\n')
    .split('\n');
  const titleLine = lines.find((line) => /^#\s+/.test(line));
  const title = titleLine ? titleLine.replace(/^#\s+/, '').trim() : '创作者经验学习笔记';

  const headings: MarkdownHeading[] = [];
  const nodes: React.ReactNode[] = [];
  let paragraph: string[] = [];
  let listType: 'ul' | 'ol' | null = null;
  let listItems: React.ReactNode[] = [];
  let titleSkipped = false;
  let blockIndex = 0;

  const flushParagraph = () => {
    if (!paragraph.length) return;
    const k = `p-${blockIndex++}`;
    nodes.push(<p key={k}>{renderInline(paragraph.join(' '), k)}</p>);
    paragraph = [];
  };

  const flushList = () => {
    if (!listType || !listItems.length) {
      listType = null;
      listItems = [];
      return;
    }
    const k = `l-${blockIndex++}`;
    nodes.push(listType === 'ul' ? <ul key={k}>{listItems}</ul> : <ol key={k}>{listItems}</ol>);
    listType = null;
    listItems = [];
  };

  const flushAll = () => {
    flushParagraph();
    flushList();
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];

    if (line.startsWith('```')) {
      flushAll();
      const codeLines: string[] = [];
      while (++i < lines.length && !lines[i].startsWith('```')) {
        codeLines.push(lines[i]);
      }
      nodes.push(
        <pre key={`code-${blockIndex++}`}>
          <code>{codeLines.join('\n')}</code>
        </pre>,
      );
      continue;
    }

    const heading = line.match(/^(#{1,6})\s+(.+)$/);
    if (heading) {
      flushAll();
      if (heading[1].length === 1 && !titleSkipped) {
        titleSkipped = true;
        continue;
      }
      const level = Math.min(4, Math.max(2, heading[1].length));
      const anchor = `chapter-${headings.length + 1}`;
      const text = heading[2].trim();
      headings.push({ id: anchor, title: text, level });
      const content = renderInline(text, anchor);
      if (level === 2) {
        nodes.push(
          <h2 key={anchor} id={anchor} tabIndex={-1}>
            {content}
          </h2>,
        );
      } else if (level === 3) {
        nodes.push(
          <h3 key={anchor} id={anchor} tabIndex={-1}>
            {content}
          </h3>,
        );
      } else {
        nodes.push(
          <h4 key={anchor} id={anchor} tabIndex={-1}>
            {content}
          </h4>,
        );
      }
      continue;
    }

    if (/^\s*\|/.test(line) && /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(lines[i + 1] || '')) {
      flushAll();
      const parseCells = (row: string) =>
        row
          .trim()
          .replace(/^\||\|$/g, '')
          .split('|')
          .map((cell) => cell.trim());
      const headerCells = parseCells(line);
      i += 1;
      const bodyRows: string[][] = [];
      while (/^\s*\|/.test(lines[i + 1] || '')) {
        bodyRows.push(parseCells(lines[++i]));
      }
      const k = `tbl-${blockIndex++}`;
      nodes.push(
        <div key={k} className="table-scroll" tabIndex={0} aria-label="笔记表格，可横向滚动">
          <table>
            <thead>
              <tr>
                {headerCells.map((cell, ci) => (
                  <th key={`${k}-h-${ci}`} scope="col">
                    {renderInline(cell, `${k}-h-${ci}`)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {bodyRows.map((row, ri) => (
                <tr key={`${k}-r-${ri}`}>
                  {row.map((cell, ci) => (
                    <td key={`${k}-r-${ri}-c-${ci}`}>
                      {renderInline(cell, `${k}-r-${ri}-c-${ci}`)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }

    const item = line.match(/^\s*(?:([-+*])|\d+\.)\s+(.+)$/);
    if (item) {
      flushParagraph();
      const nextType: 'ul' | 'ol' = item[1] ? 'ul' : 'ol';
      if (listType && listType !== nextType) flushList();
      listType = nextType;
      const liKey = `li-${blockIndex}-${listItems.length}`;
      listItems.push(<li key={liKey}>{renderInline(item[2], liKey)}</li>);
      continue;
    }

    if (/^>\s?/.test(line)) {
      flushAll();
      const k = `q-${blockIndex++}`;
      nodes.push(<blockquote key={k}>{renderInline(line.replace(/^>\s?/, ''), k)}</blockquote>);
      continue;
    }

    if (/^\s*([-*_])\1\1+\s*$/.test(line)) {
      flushAll();
      nodes.push(<hr key={`hr-${blockIndex++}`} />);
      continue;
    }

    if (!line.trim()) {
      flushAll();
      continue;
    }

    flushList();
    paragraph.push(line);
  }

  flushAll();
  return { title, headings, nodes };
}
