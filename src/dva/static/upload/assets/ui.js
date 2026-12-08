export function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (value === null || value === undefined || value === false) continue;
    if (name.startsWith('on') && typeof value === 'function') node.addEventListener(name.slice(2), value);
    else if (name === 'class') node.className = value;
    else if (name === 'checked' || name === 'disabled' || name === 'hidden') node[name] = Boolean(value);
    else node.setAttribute(name, String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child !== null && child !== undefined && child !== false) node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

const paths = {
  overview: 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
  plus: 'M12 5v14 M5 12h14', tasks: 'M9 6h12 M9 12h12 M9 18h12 M3 6h1 M3 12h1 M3 18h1',
  book: 'M12 5c-3-2-6-2-9-1v15c3-1 6-1 9 1 3-2 6-2 9-1V4c-3-1-6-1-9 1z M12 5v15',
  usage: 'M4 20h16 M7 16v-5 M12 16V4 M17 16V8', settings: 'M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8 M12 2v3 M12 19v3 M2 12h3 M19 12h3 M5 5l2 2 M17 17l2 2 M5 19l2-2 M17 7l2-2',
  arrow: 'M5 12h14 M13 6l6 6-6 6', back: 'M19 12H5 M11 6l-6 6 6 6', upload: 'M12 16V3 M7 8l5-5 5 5 M4 15v5h16v-5',
  file: 'M14 2H5v20h14V7z M14 2v5h5 M8 12h8 M8 16h8', check: 'M5 12l4 4L19 6', close: 'M6 6l12 12 M6 18L18 6',
  search: 'M10 3a7 7 0 1 0 0 14 7 7 0 0 0 0-14 M15 15l6 6', clock: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18 M12 7v5l3 2',
  source: 'M8 7H4v13h13v-4 M10 4h10v10H10z', download: 'M12 3v13 M7 11l5 5 5-5 M4 18v3h16v-3', copy: 'M8 8h13v13H8z M16 8V3H3v13h5',
  menu: 'M4 6h16 M4 12h16 M4 18h16', sun: 'M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8 M12 2v2 M12 20v2 M2 12h2 M20 12h2 M5 5l1 1 M18 18l1 1 M5 19l1-1 M18 6l1-1',
  lock: 'M6 10h12v11H6z M8 10V6a4 4 0 0 1 8 0v4 M12 14v3', eye: 'M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12 M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6',
};
export function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  for (const [key, value] of Object.entries({viewBox:'0 0 24 24', fill:'none', stroke:'currentColor', 'stroke-width':'1.6', 'stroke-linecap':'round', 'stroke-linejoin':'round', 'aria-hidden':'true', class:'icon'})) svg.setAttribute(key, value);
  const path = document.createElementNS(svg.namespaceURI, 'path'); path.setAttribute('d', paths[name] || paths.file); svg.append(path); return svg;
}
export function button(label, onClick, {kind = 'secondary', symbol, ...attrs} = {}) {
  const control = el('button', {type:'button', class:`button ${kind}`, ...attrs}, symbol && icon(symbol), label);
  if (onClick) control.addEventListener('click', onClick);
  return control;
}
export const link = (label, href, kind = 'secondary', symbol) => el('a', {href, class:`button ${kind}`}, symbol && icon(symbol), label);
export function pageHeader(title, description, action) {
  return el('header', {class:'page-heading'}, el('div', {}, el('h1', {tabindex:'-1'}, title), description && el('p', {class:'muted'}, description)), action);
}
export function emptyState(title, description, action, symbol = 'book') {
  return el('div', {class:'empty-state'}, icon(symbol), el('h3', {}, title), el('p', {}, description), action);
}
export const loading = (label = '正在加载…') => el('div', {class:'loading-state', role:'status'}, el('span', {class:'spinner', 'aria-hidden':'true'}), label);
export function errorState(message, retry) {
  return emptyState('暂时无法加载', message, button('重试', retry, {kind:'primary'}), 'clock');
}
export function dateText(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '时间未知' : date.toLocaleString('zh-CN', {month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'});
}
export function titleFor(job) { return job.title || `视频学习笔记 · ${dateText(job.created_at)}`; }
export function stateText(job) {
  if (job.stage === 'deleting') return '删除中';
  if (job.status === 'running') return {extract:'提取视频内容', knowledge:'整理知识'}[job.stage] || '分析中';
  return {queued:'等待分析', retrying:'等待重试', succeeded:'已完成', failed:'分析失败', cancelled:'已取消'}[job.status] || '状态待更新';
}
export const isActive = job => ['queued','running','retrying'].includes(job.status) && job.stage !== 'deleting';
export const badge = job => el('span', {class:`badge ${job.stage === 'deleting' ? 'deleting' : job.status}`}, stateText(job));
export function steps(job) {
  const completed = new Set(job.completed_stages || []);
  const items = [['queued','等待处理'],['extract','提取内容'],['knowledge','整理知识'],['done','完成笔记']];
  return el('ol', {class:'steps', 'aria-label':'分析阶段'}, items.map(([key, name], i) => {
    const done = job.status === 'succeeded' || completed.has(key) || (key === 'queued' && job.status !== 'queued');
    const active = !done && (job.stage === key || (key === 'done' && job.stage === 'knowledge' && completed.has('knowledge')));
    return el('li', {class:done ? 'done' : active ? 'current' : '', 'aria-current':active ? 'step' : null}, el('span', {class:'step-dot'}, done ? icon('check') : i + 1), el('span', {}, name));
  }));
}
export async function confirmAction({title, message, confirmLabel = '确认', match = '', danger = false}) {
  const previous = document.activeElement;
  const dialog = el('dialog', {class:'confirm-dialog', 'aria-labelledby':'confirm-title'});
  const input = match ? el('input', {type:'text', autocomplete:'off', placeholder:match, 'aria-label':`输入 ${match} 确认`}) : null;
  const cancel = button('返回', () => { dialog.returnValue = 'cancel'; dialog.close(); });
  const confirm = button(confirmLabel, () => { dialog.returnValue = 'confirm'; dialog.close(); }, {kind:danger ? 'danger' : 'primary', disabled:!!match});
  if (input) input.addEventListener('input', () => { confirm.disabled = input.value !== match; });
  dialog.append(el('h2', {id:'confirm-title'}, title), el('p', {class:'muted'}, message), input, el('div', {class:'dialog-actions'}, cancel, confirm));
  document.body.append(dialog); dialog.showModal(); (input || cancel).focus();
  return new Promise(resolve => dialog.addEventListener('close', () => { const ok = dialog.returnValue === 'confirm'; dialog.remove(); if (previous?.isConnected) previous.focus(); resolve(ok); }, {once:true}));
}
