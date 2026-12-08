import {el,icon,button,link,pageHeader,loading,errorState,emptyState} from './ui.js';
import {renderMarkdown} from './markdown.js';

export function renderReader(ctx, id) {
  const root=el('section', {class:'reader-page'}), abort=new AbortController();
  root.append(pageHeader('学习笔记','按章节阅读，需要时核对原文。',link('返回知识库','#/library','quiet','back')),loading('正在打开笔记…'));
  root.dispose=()=>abort.abort();
  async function load() {
    root.replaceChildren(pageHeader('学习笔记','按章节阅读，需要时核对原文。',link('返回知识库','#/library','quiet','back')),loading('正在打开笔记…'));
    try {
      const data=await ctx.api.getResult(id,abort.signal);
      if (abort.signal.aborted || !root.isConnected) return;
      const rendered=renderMarkdown(data.markdown), toolbar=el('div',{class:'reader-toolbar'});
      const copy=button('复制 Markdown',async()=>{
        try{await navigator.clipboard.writeText(data.markdown);ctx.notify('笔记已复制。');}
        catch{ctx.notify('未能访问剪贴板，请选中文字手动复制。','error');}
      },{symbol:'copy'});
      const download=button('导出 Markdown',async()=>{
        download.disabled=true;
        try{
          const blob=await ctx.api.export(id); const url=URL.createObjectURL(blob);
          const a=el('a',{href:url,download:'learning-manual.md'});document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),30000);
          ctx.notify('已开始下载笔记。');
        }catch(error){ctx.notify(error.message,'error');}finally{download.disabled=false;}
      },{symbol:'download',id:'download'});
      const sourceToggle=button('原文依据',()=>{ const open=!root.classList.contains('sources-open');root.classList.toggle('sources-open',open);sourceToggle.setAttribute('aria-expanded',String(open)); },{symbol:'source','aria-expanded':'false','aria-controls':'source-panel'});
      toolbar.append(copy,download,sourceToggle);
      const heading=pageHeader(rendered.title,'由视频材料整理；原文依据用于核对，时间点仅在可靠定位时显示。',toolbar);
      const toc=el('nav',{class:'reader-toc','aria-label':'笔记目录'},el('p',{class:'section-kicker'},'本篇目录'));
      if(!rendered.headings.length)toc.append(el('p',{class:'muted small'},'这篇笔记暂无章节标题。'));
      for(const item of rendered.headings)toc.append(el('a',{href:`#/read/${encodeURIComponent(id)}`,class:item.level>2?'subheading':'',onclick:event=>{
        event.preventDefault();const target=root.querySelector(`#${item.id}`);target?.scrollIntoView({behavior:'auto',block:'start'});target?.focus({preventScroll:true});
      }},item.title));
      const sources=el('aside',{class:'source-panel',id:'source-panel','aria-labelledby':'source-heading'},el('div',{class:'section-head'},el('h2',{id:'source-heading'},'原文依据'),button('收起',()=>{root.classList.remove('sources-open');sourceToggle.setAttribute('aria-expanded','false');},{kind:'quiet'})));
      const sourceList=el('ul',{class:'sources',id:'sources'});
      for(const point of data.points || []) {
        const seconds=Number.isFinite(point.source_t)&&point.source_t>=0?point.source_t:null;
        const stamp=seconds===null?'视频级来源':`${Math.floor(seconds/60).toString().padStart(2,'0')}:${Math.floor(seconds%60).toString().padStart(2,'0')}`;
        sourceList.append(el('li',{},el('strong',{},point.content),el('small',{},`${point.source_label || '视频'} · ${stamp}`),point.quote?el('blockquote',{},point.quote):el('p',{class:'muted'},'材料未提供可定位的引句。')));
      }
      if(!data.points?.length)sourceList.append(emptyState('暂无可展示的原文条目','这次分析未提取到具有可靠依据的条目。',null,'source'));
      sources.append(sourceList);
      const articleWrap=el('div',{class:'reading-surface'},rendered.content);
      if(!data.markdown?.trim())articleWrap.append(emptyState('笔记内容为空','可以返回任务页面查看状态，或重新选择材料。',link('查看任务',`#/tasks/${encodeURIComponent(id)}`)));
      root.replaceChildren(heading,el('div',{class:'reader-layout'},toc,articleWrap,sources));
    }catch(error){if(!abort.signal.aborted)root.replaceChildren(pageHeader('学习笔记','结果未能打开。'),errorState(error.message,load));}
  }
  queueMicrotask(load); return root;
}
