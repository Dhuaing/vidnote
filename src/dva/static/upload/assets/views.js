import {el,icon,button,link,pageHeader,emptyState,loading,errorState,titleFor,dateText,badge,isActive,steps,confirmAction} from './ui.js';

const failureText={JOB_FAILED:'视频或模型处理未完成。请确认媒体有效、部署的模型配置可用，再重新提交材料。',ATTEMPTS_EXHAUSTED:'多次尝试仍未完成，系统已停止重试。你可以检查材料后重新上传。',OWNER_UNAVAILABLE:'当前工作区不可用，请联系部署者。',TRANSIENT_FAILURE:'暂时无法完成处理，系统会按任务状态重试。'};
const match=(job,query)=>`${titleFor(job)} ${job.id} ${dateText(job.created_at)}`.toLowerCase().includes(query.toLowerCase());

function jobActions(ctx,job) {
  const actions=el('div',{class:'job-actions'}),busy=ctx.state.busyJobs.has(job.id);
  if(job.status==='succeeded'&&job.stage!=='deleting')actions.append(link('阅读笔记',`#/read/${job.id}`,'primary','book'));
  if(isActive(job))actions.append(button('取消',()=>ctx.jobAction(job,'cancel'),{disabled:busy}));
  if(job.stage!=='deleting')actions.append(button('删除',()=>ctx.jobAction(job,'delete'),{kind:'quiet',disabled:busy}));
  return actions;
}

function taskRow(ctx,job) {
  return el('li',{class:'job','data-job-id':job.id},el('div',{class:'job-main'},el('div',{class:'document-icon'},icon('file')),
    el('div',{class:'job-description'},el('a',{href:`#/tasks/${job.id}`,class:'job-title'},titleFor(job)),el('p',{class:'muted small'},el('time',{datetime:job.created_at},dateText(job.created_at)),job.stage==='deleting'?' · 正在停止任务并清理数据':' · 私有分析'))),
    badge(job),jobActions(ctx,job));
}

function listRegion(ctx,items,{emptyTitle='还没有分析记录',emptyText='上传第一段视频，开始整理你想学习的经验。',filtered=false}={}) {
  if(ctx.state.jobsState==='loading')return loading('正在加载分析记录…');
  if(ctx.state.jobsState==='error'&&!ctx.state.jobs.length)return errorState(ctx.state.jobsError,ctx.refreshJobs);
  if(!items.length)return emptyState(emptyTitle,emptyText,filtered?null:link('新建分析','#/new','primary','plus'));
  return el('ul',{class:'jobs',id:'jobs'},items.map(job=>taskRow(ctx,job)));
}

export function renderOverview(ctx) {
  const root=el('section'),body=el('div');
  root.append(pageHeader('让经验，成为你的知识。','从一段分享开始，留下能够复习的方法、解法与判断。',link('新建分析','#/new','primary','plus')),body);
  root.refresh=()=>{
    const jobs=ctx.state.jobs,done=jobs.filter(j=>j.status==='succeeded'&&j.stage!=='deleting'),active=jobs.filter(isActive);
    const metrics=el('div',{class:'metrics'},[['笔记已完成',done.length,'book','#/library'],['正在处理',active.length,'clock','#/tasks?status=active'],['最近分析',jobs.length,'tasks','#/tasks']].map(([label,count,symbol,href])=>el('a',{href,class:'metric'},el('span',{class:'metric-icon'},icon(symbol)),el('div',{},el('span',{class:'muted'},label),el('strong',{},ctx.state.jobsState==='loading'?'—':count)),icon('arrow'))));
    const guide=el('section',{class:'welcome-panel'},el('div',{},el('p',{class:'section-kicker'},'无需先选行业或学习目标'),el('h2',{},'把材料交给 DVA，按内容整理。'),el('p',{class:'muted'},'提取视频里的语音与画面文字，整理为学习笔记；每次复习，都能回到原文依据。')),link('上传一段视频','#/new','secondary','upload'));
    const recent=el('section',{class:'panel'},el('div',{class:'section-head'},el('h2',{},'最近分析'),el('a',{href:'#/tasks',class:'text-link'},'查看全部')),listRegion(ctx,jobs.slice(0,4)));
    const next=done.length?el('section',{class:'continue-panel'},el('div',{},el('p',{class:'section-kicker'},'继续阅读'),el('h2',{},titleFor(done[0])),el('p',{class:'muted'},'目录、学习笔记与原文依据，都在这篇笔记中。')),link('打开笔记',`#/read/${done[0].id}`,'secondary','arrow')):null;
    body.replaceChildren(metrics,guide,recent,...(next?[next]:[]));
  };root.refresh();return root;
}

export function renderNew(ctx) {
  const root=el('section');
  const input=el('input',{id:'video',type:'file',accept:'.mp4,.mov,video/mp4,video/quicktime','aria-describedby':'file-name file-error'});
  const drop=el('label',{class:'dropzone',for:'video'},el('span',{class:'upload-symbol'},icon('upload')),el('strong',{},'拖入视频，或点击选择'),el('span',{class:'muted'},'一个 MP4 / MOV 文件，最大 200MiB'),input);
  const name=el('p',{id:'file-name',class:'file-name'},'尚未选择文件'),fileError=el('p',{id:'file-error',class:'field-error',role:'status'});
  const start=button('上传并分析',ctx.startUpload,{kind:'primary',symbol:'arrow',id:'start',disabled:true});
  const percent=el('span',{id:'percent'},'0%'),progress=el('progress',{id:'progress',max:'100',value:'0'});
  const transfer=el('div',{id:'upload-progress',class:'transfer',hidden:true},el('div',{class:'section-head'},el('span',{id:'transfer-label'},'正在上传'),percent),progress,button('停止上传',ctx.stopUpload,{kind:'quiet',id:'stop-upload'}));
  const provider=el('strong',{id:'model-provider'},ctx.state.session?.model_provider || '已配置的模型服务');
  root.append(pageHeader('新建分析','上传一段分享，把其中的经验整理成可回看的笔记。'),el('div',{class:'upload-layout'},el('section',{class:'panel upload-panel'},drop,name,fileError,start,transfer),el('aside',{class:'panel upload-guide'},el('p',{class:'section-kicker'},'接下来会发生什么'),el('ol',{class:'guide-list'},el('li',{},el('strong',{},'提取材料'),el('p',{},'读取视频语音与画面文字。')),el('li',{},el('strong',{},'整理经验'),el('p',{},'归纳方法、问题解法与判断依据。')),el('li',{},el('strong',{},'回到原文'),el('p',{},'保留引用和可可靠定位的时间点。'))),el('div',{class:'privacy-note'},icon('lock'),el('p',{},'转写和画面文字会发送给 ',provider,' 进行整理。原始视频在内容提取成功后进入 24 小时自动清理，笔记保留至你删除任务。')))));
  input.addEventListener('change',()=>ctx.chooseFile(input.files[0] || null));
  for(const event of ['dragenter','dragover'])drop.addEventListener(event,e=>{e.preventDefault();if(!ctx.state.uploadBusy)drop.classList.add('dragging');});
  drop.addEventListener('dragleave',()=>drop.classList.remove('dragging'));
  drop.addEventListener('drop',event=>{event.preventDefault();drop.classList.remove('dragging');if(ctx.state.uploadBusy)return;const files=event.dataTransfer.files;if(files.length!==1){ctx.notify('一次请选择一个视频文件。','error');return;}ctx.chooseFile(files[0]);});
  root.refresh=()=>{
    const file=ctx.state.file,upload=ctx.state.upload;
    input.disabled=ctx.state.uploadBusy;
    if(!file)input.value='';
    name.textContent=file?`${file.name} · ${(file.size/1024/1024).toFixed(1)} MiB`:'尚未选择文件';
    const problem=ctx.fileProblem(file);fileError.textContent=file?problem:'';
    start.disabled=!file||!!problem||ctx.state.uploadBusy||!ctx.state.session||ctx.state.expired;
    start.replaceChildren(icon('arrow'),upload.phase==='error'?'重试上传':'上传并分析');
    transfer.hidden=!ctx.state.uploadBusy;
    progress.value=upload.percent || 0;percent.textContent=`${upload.percent || 0}%`;
    root.querySelector('#transfer-label').textContent=upload.percent===100?'正在确认接收，请稍候':'正在上传';
  };root.refresh();return root;
}

export function renderTasks(ctx,params=new URLSearchParams()) {
  const root=el('section'),list=el('div'),filter=ctx.state.taskFilter;
  if(params.has('status'))filter.status=params.get('status');
  const search=el('input',{type:'search',placeholder:'搜索笔记标题、时间或任务编号',value:filter.query,'aria-label':'搜索分析任务'});
  const select=el('select',{'aria-label':'按任务状态筛选'},[['all','全部状态'],['active','处理中'],['succeeded','已完成'],['failed','失败'],['cancelled','已取消'],['deleting','删除中']].map(([value,label])=>el('option',{value},label)));
  select.value=['all','active','succeeded','failed','cancelled','deleting'].includes(filter.status)?filter.status:'all';filter.status=select.value;
  const refresh=button('刷新',ctx.refreshJobs,{kind:'quiet',symbol:'clock',id:'refresh'});
  root.append(pageHeader('分析任务','查看处理阶段，或管理不再需要的材料。',link('新建分析','#/new','primary','plus')),el('section',{class:'panel'},el('div',{class:'filter-bar'},el('div',{class:'search-field'},icon('search'),search),select,refresh),list,el('p',{class:'list-note muted small'},'当前列表最多显示最近 50 条分析。')));
  root.refresh=()=>{
    const jobs=ctx.state.jobs.filter(job=>match(job,filter.query)&& (filter.status==='all'||(filter.status==='active'?isActive(job):filter.status==='deleting'?job.stage==='deleting':job.status===filter.status&&job.stage!=='deleting')));
    list.replaceChildren(listRegion(ctx,jobs,{filtered:!!filter.query||filter.status!=='all',emptyTitle:ctx.state.jobs.length?'没有匹配的任务':'还没有分析记录',emptyText:ctx.state.jobs.length?'试试其他关键词或状态筛选。':'从新建分析开始上传材料。'}));
    refresh.disabled=ctx.state.jobsRefreshing;
  };
  search.addEventListener('input',()=>{filter.query=search.value;root.refresh();});select.addEventListener('change',()=>{filter.status=select.value;root.refresh();});root.refresh();return root;
}

export function renderDetail(ctx,id) {
  const root=el('section'),body=el('div'),abort=new AbortController();let fetched=null,error=null,fetching=false;
  root.append(pageHeader('任务详情','处理状态来自后台任务，完成后即可阅读笔记。',link('返回任务列表','#/tasks','quiet','back')),body);
  async function fetchJob(){fetching=true;error=null;root.refresh();try{fetched=await ctx.api.getJob(id,abort.signal);}catch(e){if(!abort.signal.aborted)error=e.message;}finally{fetching=false;if(root.isConnected)root.refresh();}}
  root.refresh=()=>{
    const job=ctx.state.jobs.find(j=>j.id===id)||fetched;
    if(!job){body.replaceChildren(error?errorState(error,fetchJob):loading('正在查询任务…'));if(!fetching&&!error)queueMicrotask(fetchJob);return;}
    const explanation=job.stage==='deleting'?'正在停止处理并清理文件，完成后任务会从列表移除。':job.status==='failed'?(failureText[job.error_code]||failureText.JOB_FAILED):job.status==='cancelled'?'任务已取消。你可以删除材料，或重新选择视频。':job.status==='retrying'?'暂时未能完成处理，后台会按重试策略继续。':job.status==='succeeded'?'笔记已整理完成，可以开始阅读并核对原文。':'你可以离开此页面，任务会在后台继续处理。';
    body.replaceChildren(el('section',{class:'panel task-detail'},el('div',{class:'section-head'},el('h2',{},titleFor(job)),badge(job)),el('p',{class:'muted small'},`提交于 ${dateText(job.created_at)}`),steps(job),el('p',{class:'status-explanation'},explanation),jobActions(ctx,job)));
  };root.dispose=()=>abort.abort();root.refresh();return root;
}

export function renderLibrary(ctx) {
  const root=el('section'),body=el('div'),search=el('input',{type:'search',placeholder:'搜索笔记标题或时间','aria-label':'搜索知识笔记',value:ctx.state.libraryQuery});
  root.append(pageHeader('我的知识库','经验值得反复阅读，也值得回到原文核对。',link('添加视频','#/new','primary','plus')),el('div',{class:'filter-bar library-search'},el('div',{class:'search-field'},icon('search'),search)),body);
  root.refresh=()=>{
    const notes=ctx.state.jobs.filter(j=>j.status==='succeeded'&&j.stage!=='deleting'&&match(j,ctx.state.libraryQuery));
    if(ctx.state.jobsState==='loading'){body.replaceChildren(loading('正在加载知识笔记…'));return;}
    if(ctx.state.jobsState==='error'&&!ctx.state.jobs.length){body.replaceChildren(errorState(ctx.state.jobsError,ctx.refreshJobs));return;}
    if(!notes.length){body.replaceChildren(emptyState(ctx.state.libraryQuery?'没有找到相关笔记':'你的知识库，等待第一段经验。',ctx.state.libraryQuery?'换个关键词再试一次。':'分析完成的笔记会保存在这里。',ctx.state.libraryQuery?null:link('新建分析','#/new','primary','plus')));return;}
    body.replaceChildren(el('div',{class:'notebook-list'},notes.map(job=>el('article',{class:'notebook'},el('div',{class:'document-icon'},icon('book')),el('div',{},el('p',{class:'section-kicker'},'私有学习笔记'),el('h2',{},el('a',{href:`#/read/${job.id}`},titleFor(job))),el('p',{class:'muted small'},`${dateText(job.created_at)} · 包含可核对的原文依据`)),link('开始阅读',`#/read/${job.id}`,'secondary','arrow')))));
  };search.addEventListener('input',()=>{ctx.state.libraryQuery=search.value;root.refresh();});root.refresh();return root;
}

export function renderUsage(ctx) {
  const root=el('section'),body=el('div'),abort=new AbortController();
  root.append(pageHeader('使用额度','了解媒体处理用量，合理安排下一次学习。'),body);
  if(!ctx.state.session?.capabilities?.usage){body.append(el('section',{class:'panel mode-explanation'},icon('usage'),el('h2',{},'当前使用自己的模型账户'),el('p',{class:'muted'},'本机模式尚未提供站内费用与额度账本。实际模型费用请在你配置的供应商账户中查看。'),link('查看模型与数据说明','#/settings')));return root;}
  async function load(){body.replaceChildren(loading('正在加载使用记录…'));try{
    const data=await ctx.api.usage(abort.signal);if(abort.signal.aborted)return;
    const used=Number(data.used_minutes),limit=Number(data.limit_minutes),valid=Number.isFinite(used)&&Number.isFinite(limit)&&limit>0;
    const meter=el('progress',{max:valid?limit:1,value:valid?Math.min(used,limit):0,'aria-label':'媒体分钟使用额度'});
    body.replaceChildren(el('section',{class:'panel quota-panel'},el('p',{class:'section-kicker'},`${data.period || '当前周期'}媒体处理额度`),el('p',{class:'quota-number'},valid?used:'—',el('span',{},valid?` / ${limit} 分钟`:' 分钟')),meter,el('p',{class:'muted'},valid?`剩余 ${Math.max(0,limit-used)} 分钟。删除笔记不会退还已处理的用量。`:'服务未返回可展示的额度信息。')),
      el('section',{class:'panel'},el('h2',{},'最近使用记录'),data.records?.length?el('div',{class:'table-scroll'},el('table',{},el('thead',{},el('tr',{},['日期','分析','媒体分钟','状态'].map(t=>el('th',{scope:'col'},t)))),el('tbody',{},data.records.map(r=>el('tr',{},el('td',{},r.date),el('td',{},r.title),el('td',{},r.minutes),el('td',{},r.status)))))):emptyState('暂时没有用量记录','开始一次分析后，用量会在这里更新。')));
  }catch(error){if(!abort.signal.aborted)body.replaceChildren(errorState(error.message,load));}}
  root.dispose=()=>abort.abort();queueMicrotask(load);return root;
}

export function renderSettings(ctx) {
  const root=el('section');root.append(pageHeader('设置','让阅读更舒适，也了解材料如何被处理。'));
  const themes=el('fieldset',{class:'preference-options'},el('legend',{},'颜色主题'));
  for(const [value,label] of [['system','跟随系统'],['light','浅色'],['dark','深色']])themes.append(el('label',{class:'radio-option'},el('input',{type:'radio',name:'theme',value,checked:ctx.state.preferences.theme===value,onchange:()=>ctx.setPreferences({theme:value})}),label));
  const size=el('select',{id:'reading-size',onchange:event=>ctx.setPreferences({size:event.target.value})},[['compact','紧凑'],['normal','标准'],['large','大字号']].map(([value,label])=>el('option',{value},label)));size.value=ctx.state.preferences.size;
  root.append(el('section',{class:'panel settings-section'},el('div',{},el('h2',{},'阅读与外观'),el('p',{class:'muted'},'这些偏好只保存在当前浏览器。')),themes,el('label',{class:'field-label',for:'reading-size'},'笔记字号'),size));
  root.append(el('section',{class:'panel settings-section'},el('h2',{},'模型与数据'),el('dl',{class:'settings-details'},el('dt',{},'当前模型服务'),el('dd',{},ctx.state.session?.model_provider || '尚未读取配置'),el('dt',{},'处理范围'),el('dd',{},'转写文本与画面文字发送给模型服务，原始媒体保存在当前部署中。'),el('dt',{},'媒体留存'),el('dd',{},'提取成功后的原始媒体进入 24 小时清理；尚未成功提取的上传默认保留最多 7 天用于处理或重试。'),el('dt',{},'笔记与删除'),el('dd',{},'笔记保持私有，直到你显式删除任务。删除仍在清理时，页面会保留“删除中”。'),el('dt',{},'模型 Key'),el('dd',{},ctx.state.session?.mode==='selfhosted'?'由部署者通过服务端环境配置，网页不读取或保存密钥。':'由托管服务管理，网页不会返回平台密钥。'))));
  const account=el('section',{class:'panel settings-section'},el('h2',{},'账户与空间'));
  if(ctx.state.session?.capabilities?.accounts&&ctx.state.session.user){
    const user=ctx.state.session.user;account.append(el('p',{},user.email),el('p',{class:'muted'},user.email_verified?'邮箱已验证':'邮箱尚未验证'),button('退出登录',ctx.logout),button('删除账户',async()=>{
      const confirmed=await confirmAction({title:'删除账户及其私有数据',message:`这会提交账户删除请求。请输入 ${user.email} 确认。`,match:user.email,confirmLabel:'确认删除账户',danger:true});
      if(!confirmed)return;
      try{await ctx.api.deleteAccount(user.email);await ctx.setSession({...ctx.state.session,user:null});ctx.navigate('/login');ctx.notify(ctx.demo?'演示账户数据已清空，没有影响真实数据。':'账户删除请求已提交。');}catch(error){ctx.notify(error.message,'error');}
    },{kind:'danger'}));
  }else account.append(el('p',{class:'muted'},'当前是本机单用户空间，无需网站账号登录。任务和笔记可在分析任务中逐项删除。'),link('管理分析任务','#/tasks'));
  root.append(account);return root;
}
