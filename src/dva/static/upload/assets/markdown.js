import {el} from './ui.js';

function safeLink(value) {
  try { const url = new URL(value); return ['https:','http:'].includes(url.protocol) ? url.href : null; }
  catch { return null; }
}

function inline(value, depth = 0) {
  const fragment = document.createDocumentFragment();
  if (depth > 4) { fragment.append(document.createTextNode(value)); return fragment; }
  const pattern = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\n]+\*|\[[^\]\n]+\]\([^\s)]+\))/g;
  let offset = 0;
  for (const match of value.matchAll(pattern)) {
    fragment.append(document.createTextNode(value.slice(offset, match.index)));
    const token = match[0];
    if (token.startsWith('`')) fragment.append(el('code', {}, token.slice(1,-1)));
    else if (token.startsWith('**')) fragment.append(el('strong', {}, inline(token.slice(2,-2), depth+1)));
    else if (token.startsWith('*')) fragment.append(el('em', {}, inline(token.slice(1,-1), depth+1)));
    else {
      const parts = token.match(/^\[([^\]]+)\]\((.+)\)$/); const href = parts && safeLink(parts[2]);
      fragment.append(href ? el('a', {href,target:'_blank',rel:'noopener noreferrer'}, parts[1]) : document.createTextNode(token));
    }
    offset = match.index + token.length;
  }
  fragment.append(document.createTextNode(value.slice(offset))); return fragment;
}

export function renderMarkdown(value) {
  const content = el('article', {class:'markdown', id:'manual'}), headings = [];
  const lines = String(value || '').replace(/\r\n/g,'\n').split('\n');
  const titleLine = lines.find(line => /^# /.test(line));
  let list = null, paragraph = [], titleSkipped = false;
  const flush = () => { if (paragraph.length) { content.append(el('p', {}, inline(paragraph.join(' ')))); paragraph=[]; } list=null; };
  for (let i=0; i<lines.length; i++) {
    const line = lines[i];
    if (line.startsWith('```')) {
      flush(); const code=[];
      while (++i<lines.length && !lines[i].startsWith('```')) code.push(lines[i]);
      content.append(el('pre', {}, el('code', {}, code.join('\n')))); continue;
    }
    const heading = line.match(/^(#{1,6})\s+(.+)$/);
    if (heading) {
      flush();
      if (heading[1].length===1 && !titleSkipped) { titleSkipped=true; continue; }
      const level = Math.min(4, Math.max(2, heading[1].length)); const anchor=`chapter-${headings.length+1}`;
      content.append(el(`h${level}`, {id:anchor,tabindex:'-1'}, inline(heading[2])));
      headings.push({id:anchor,title:heading[2],level}); continue;
    }
    if (/^\s*\|/.test(line) && /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(lines[i+1] || '')) {
      flush(); const cells = row => row.trim().replace(/^\||\|$/g,'').split('|').map(cell=>cell.trim());
      const table=el('table', {}, el('thead', {}, el('tr', {}, cells(line).map(cell=>el('th',{scope:'col'},inline(cell))))));
      const body=el('tbody'); i++;
      while (/^\s*\|/.test(lines[i+1] || '')) body.append(el('tr', {}, cells(lines[++i]).map(cell=>el('td',{},inline(cell)))));
      table.append(body); content.append(el('div', {class:'table-scroll',tabindex:'0','aria-label':'笔记表格，可横向滚动'},table)); continue;
    }
    const item = line.match(/^\s*(?:([-+*])|\d+\.)\s+(.+)$/);
    if (item) {
      if (paragraph.length) flush(); const tag=item[1]?'ul':'ol';
      if (!list || list.tagName.toLowerCase()!==tag) { list=el(tag);content.append(list); }
      list.append(el('li',{},inline(item[2]))); continue;
    }
    if (/^>\s?/.test(line)) { flush();content.append(el('blockquote',{},inline(line.replace(/^>\s?/,''))));continue; }
    if (/^\s*([-*_])\1\1+\s*$/.test(line)) {flush();content.append(el('hr'));continue;}
    if (!line.trim()) {flush();continue;}
    list=null; paragraph.push(line);
  }
  flush();
  return {content,headings,title:titleLine ? titleLine.replace(/^#\s+/,'') : '创作者经验学习笔记'};
}
