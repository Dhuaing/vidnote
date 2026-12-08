'use strict';
const $ = id => document.getElementById(id);
let csrf = '', timer, refreshing = false, xhr = null, requestKey = '', selected = null, expired = false;
const labels = {queued:'等待分析',running:'分析中',retrying:'稍后重试',succeeded:'已完成',failed:'分析失败',cancelled:'已取消'};
const failureMessages = {JOB_FAILED:'视频处理失败，请确认文件有效及模型配置可用。',OWNER_UNAVAILABLE:'当前工作区不可用。',ATTEMPTS_EXHAUSTED:'多次处理失败，已停止重试。',TRANSIENT_FAILURE:'暂时未能完成处理。'};
function notify(text, error=false) { $('notice').hidden=!text; $('notice').textContent=text; $('notice').classList.toggle('error',error); }
async function api(path, options={}) {
  const response=await fetch(path,{...options,headers:{'X-CSRF-Token':csrf,...options.headers}});
  if (!response.ok) {
    if(response.status===401) expired=true;
    const body=await response.json().catch(()=>({}));
    throw new Error(body.error?.message||'请求未完成，请稍后重试');
  }
  return response.status===204 ? null : response.json();
}
function text(tag, value, className='') { const el=document.createElement(tag); el.textContent=value; el.className=className; return el; }
function action(label, fn) { const b=text('button',label); b.type='button'; b.addEventListener('click',async()=>{ b.disabled=true; try{await fn();}catch(e){notify(e.message,true);}finally{b.disabled=false;} }); return b; }
function renderJobs(jobs) {
  $('jobs').replaceChildren(); $('empty').hidden=jobs.length>0;
  if(selected&&!jobs.some(j=>j.id===selected&&j.stage!=='deleting')) { selected=null; $('result').hidden=true; $('manual').replaceChildren(); $('sources').replaceChildren(); }
  for(const job of jobs) {
    const li=text('li','','job'), row=text('div','','job-top'), name=text('div','');
    name.append(text('span','视频学习笔记','job-title'),text('time',new Date(job.created_at).toLocaleString('zh-CN')));
    const state=job.stage==='deleting'?'删除中':job.status==='running'?({extract:'提取视频内容',knowledge:'整理知识'}[job.stage]||'分析中'):labels[job.status]||'处理中';
    row.append(name,text('span',state,'badge '+job.status)); li.append(row);
    if(job.status==='failed') li.append(text('p',failureMessages[job.error_code]||'分析未完成，请检查视频与模型配置。','muted'));
    const actions=text('div','','job-actions');
    if(job.status==='succeeded') actions.append(action('查看结果',()=>showResult(job.id)));
    if(['queued','running','retrying'].includes(job.status)) actions.append(action('取消',async()=>{await api(`/api/jobs/${job.id}/cancel`,{method:'POST'});await refresh();}));
    if(job.stage!=='deleting') actions.append(action('删除',async()=>{
      if(!window.confirm('删除此任务及其视频和分析结果？')) return;
      const response=await api(`/api/jobs/${job.id}`,{method:'DELETE'});
      notify(response?'正在停止任务并清理文件，完成后会从列表移除。':'任务与文件已删除。');
      if(selected===job.id){selected=null;$('result').hidden=true;$('manual').replaceChildren();$('sources').replaceChildren();}
      await refresh();
    }));
    li.append(actions); $('jobs').append(li);
  }
}
async function refresh() {
  if(refreshing||expired)return;
  refreshing=true;
  try{renderJobs((await api('/api/jobs')).jobs);}catch(e){notify(e.message,true);}finally{refreshing=false;}
}
async function poll(){await refresh();if(!expired)timer=setTimeout(poll,2500);}
function markdown(value) {
  const root=document.createDocumentFragment(); let list=null;
  for(const line of value.split('\n')) {
    if(!line.trim()){list=null;continue;}
    const heading=line.match(/^(#{1,3}) (.*)$/);
    if(heading){root.append(text('h'+heading[1].length,heading[2]));list=null;}
    else if(line.startsWith('- ')){if(!list){list=document.createElement('ul');root.append(list);}list.append(text('li',line.slice(2)));}
    else {root.append(text('p',line));list=null;}
  }
  return root;
}
async function showResult(id) {
  selected=id;
  const result=await api(`/api/jobs/${id}/result`);
  if(selected!==id)return;
  $('manual').replaceChildren(markdown(result.markdown)); $('sources').replaceChildren();
  for(const p of result.points) {
    const li=document.createElement('li'); li.append(text('span',p.content));
    const seconds=p.source_t;
    const stamp=seconds===null?'视频级来源':`${Math.floor(seconds/60).toString().padStart(2,'0')}:${Math.floor(seconds%60).toString().padStart(2,'0')}`;
    li.append(text('small',`${p.source_label} · ${stamp}`)); if(p.quote)li.append(text('blockquote',p.quote)); $('sources').append(li);
  }
  if(!result.points.length)$('sources').append(text('li','本次未提取到可展示的知识条目。'));
  $('download').href=`/api/jobs/${id}/export`; $('result').hidden=false; $('result').scrollIntoView({behavior:'auto',block:'start'});
}
$('video').addEventListener('change',()=>{
  const file=$('video').files[0]; requestKey=crypto.randomUUID();
  $('file-name').textContent=file?`${file.name} · ${(file.size/1024/1024).toFixed(1)} MB`:'尚未选择文件';
  const extension=file?.name.split('.').pop().toLowerCase();
  const valid=file&&['mp4','mov'].includes(extension)&&file.size<=200*1024*1024&&file.size>0;
  $('start').disabled=!valid||!csrf;
  notify(file&&!valid?'请选择不超过 200MB 的 MP4 或 MOV 视频。':'',!!file&&!valid);
});
$('start').addEventListener('click',()=>{
  const file=$('video').files[0]; if(!file||xhr||!csrf)return;
  const extension=file.name.split('.').pop().toLowerCase();
  xhr=new XMLHttpRequest(); xhr.open('POST','/api/uploads');
  xhr.setRequestHeader('Content-Type',extension==='mov'?'video/quicktime':'video/mp4');
  xhr.setRequestHeader('X-File-Extension',extension); xhr.setRequestHeader('Idempotency-Key',requestKey); xhr.setRequestHeader('X-CSRF-Token',csrf);
  $('start').disabled=true;$('video').disabled=true;$('upload-progress').hidden=false;$('progress').value=0;$('percent').textContent='0%';
  xhr.upload.onprogress=e=>{if(e.lengthComputable){const n=Math.round(e.loaded/e.total*100);$('progress').value=n;$('percent').textContent=n+'%';}};
  xhr.onload=()=>{if(xhr.status>=200&&xhr.status<300){notify('视频已接收，分析会在后台继续。');$('video').value='';$('file-name').textContent='尚未选择文件';}else{let b;try{b=JSON.parse(xhr.responseText);}catch{}notify(b?.error?.message||'上传未完成，请重试。',true);}};
  xhr.onerror=()=>notify('上传未确认，请刷新任务列表后重试。重复提交不会创建相同任务。',true);
  xhr.onabort=()=>notify('已停止上传；已接收的任务可在列表中取消。');
  xhr.onloadend=()=>{xhr=null;$('video').disabled=false;$('start').disabled=!$('video').files.length;$('upload-progress').hidden=true;refresh();};
  xhr.send(file);
});
$('stop-upload').addEventListener('click',()=>xhr?.abort());
$('refresh').addEventListener('click',()=>expired?location.reload():refresh());
window.addEventListener('pagehide',()=>clearTimeout(timer));
(async()=>{try{const session=await api('/api/session');csrf=session.csrf_token;$('model-provider').textContent=session.model_provider;if($('video').files.length)$('video').dispatchEvent(new Event('change'));await poll();}catch(e){notify(e.message,true);}})();
