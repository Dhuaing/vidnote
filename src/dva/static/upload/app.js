import {HttpApi} from './assets/api.js';
import {DemoApi} from './assets/demo.js';
import {el,icon,button,emptyState,errorState,confirmAction} from './assets/ui.js';
import {renderOverview,renderNew,renderTasks,renderDetail,renderLibrary,renderUsage,renderSettings} from './assets/views.js';
import {renderReader} from './assets/reader.js';
import {renderAuth} from './assets/auth.js';

const demo=new URLSearchParams(location.search).get('demo')==='1';
const api=demo?new DemoApi():new HttpApi();
const state={session:null,jobs:[],jobsState:'loading',jobsError:'',jobsRefreshing:false,expired:false,file:null,requestKey:'',uploadBusy:false,upload:{phase:'idle',percent:0},taskFilter:{query:'',status:'all'},libraryQuery:'',busyJobs:new Set(),authEmail:'',preferences:{theme:'system',size:'normal'}};
let activeView=null,pollTimer=null,noticeTimer=null,jobsPromise=null,refreshQueued=false,jobsEpoch=0,uploadController=null,route='';

function readPreferences(){try{const theme=localStorage.getItem('dva.ui.theme'),size=localStorage.getItem('dva.ui.size');if(['system','light','dark'].includes(theme))state.preferences.theme=theme;if(['compact','normal','large'].includes(size))state.preferences.size=size;}catch{}}
function applyPreferences(){
  document.documentElement.dataset.theme=state.preferences.theme==='system'?(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light'):state.preferences.theme;
  document.documentElement.dataset.readingSize=state.preferences.size;
  document.querySelector('#theme-toggle').setAttribute('aria-label',`当前${{system:'跟随系统',light:'浅色',dark:'深色'}[state.preferences.theme]}主题，点击切换`);
  document.querySelectorAll('input[name="theme"]').forEach(input=>{input.checked=input.value===state.preferences.theme;});
}
function notify(message,kind='success'){
  clearTimeout(noticeTimer);const node=document.querySelector('#notice');node.textContent=message;node.className=`toast ${kind}`;node.hidden=false;
  noticeTimer=setTimeout(()=>{node.hidden=true;},kind==='error'?10000:5500);
}
function navigate(path,replace=false){const hash=`#${path.startsWith('/')?path:`/${path}`}`;if(replace){history.replaceState(null,'',hash);mountRoute();}else if(location.hash===hash)mountRoute();else location.hash=hash;}
function refreshView(){activeView?.refresh?.();updateChrome();}
function updateChrome(){
  document.querySelector('#mode-label').textContent=demo?'独立交互演示':state.session?.mode==='hosted'?'托管学习空间':'自部署 · 本机私有空间';
  document.querySelector('#account-label').textContent=state.session?.user?.display_name||state.session?.user?.email||'本机空间';
  const chip=document.querySelector('#upload-chip');chip.hidden=!state.uploadBusy;chip.textContent=state.upload.percent===100?'正在确认接收…':`上传中 ${state.upload.percent || 0}%`;
  document.querySelector('#connection-banner').hidden=state.jobsState!=='error'||state.expired;
  document.querySelector('#connection-retry').disabled=state.jobsRefreshing;
}
function parsedRoute(){const value=location.hash.replace(/^#\/?/,'')||'overview';const index=value.indexOf('?');return {path:index<0?value:value.slice(0,index),params:new URLSearchParams(index<0?'':value.slice(index+1))};}
const navItems=[['overview','学习工作台','overview'],['new','新建分析','plus'],['tasks','分析任务','tasks'],['library','我的知识库','book'],['usage','使用额度','usage'],['settings','设置','settings']];
const mobileNav=matchMedia('(max-width:760px)');
function syncNav(){const open=document.body.classList.contains('nav-open');document.querySelector('#sidebar').inert=mobileNav.matches&&!open;document.querySelector('.workspace').inert=mobileNav.matches&&open;}
function closeNav(){document.body.classList.remove('nav-open');document.querySelector('#menu-toggle').setAttribute('aria-expanded','false');document.querySelector('#nav-backdrop').hidden=true;syncNav();}

const ctx={state,api,demo,notify,navigate,refreshJobs:()=>reloadJobs(),
  setPreferences(values){Object.assign(state.preferences,values);try{for(const [key,value] of Object.entries(values))localStorage.setItem(`dva.ui.${key}`,value);}catch{}applyPreferences();notify('阅读偏好已更新。');},
  async setSession(session){jobsEpoch++;state.session=session;if(session.csrf_token)api.csrf=session.csrf_token;state.expired=false;state.jobs=[];state.jobsState='loading';state.authEmail=session.user?.email||state.authEmail;await reloadJobs();updateChrome();},
  async logout(){try{await api.logout();jobsEpoch++;state.jobs=[];state.session={...state.session,user:null};navigate('/login');notify('已退出登录。');}catch(error){notify(error.message,'error');}},
  fileProblem(file){if(!file)return '请选择一个视频。';if(!['mp4','mov'].includes(file.name.split('.').pop().toLowerCase()))return '仅支持 MP4 或 MOV 视频。';if(file.size===0)return '文件为空，请重新选择。';if(file.size>200*1024*1024)return '文件超过 200MiB，请选择更小的视频。';return '';},
  chooseFile(file){if(state.uploadBusy)return;state.file=file;state.requestKey=crypto.randomUUID();state.upload={phase:'idle',percent:0};refreshView();},
  stopUpload(){uploadController?.abort();},
  async startUpload(){
    if(state.uploadBusy||state.expired)return;const problem=ctx.fileProblem(state.file);if(problem){notify(problem,'error');return;}
    state.uploadBusy=true;state.upload={phase:'transferring',percent:0};uploadController=new AbortController();refreshView();
    try{
      const job=await api.upload(state.file,state.requestKey,progress=>{state.upload={phase:progress.percent===100?'confirming':'transferring',...progress};refreshView();},uploadController.signal);
      state.file=null;state.upload={phase:'done',percent:100};jobsEpoch++;refreshQueued=true;await reloadJobs();navigate(`/tasks/${job.id}`);notify(demo?'演示任务已提交，没有发送真实文件。':'视频已接收，分析会在后台继续。');
    }catch(error){state.upload.phase=error.name==='AbortError'?'idle':'error';notify(error.name==='AbortError'?'已停止上传；已接收的任务可在列表中取消。':error.message,error.name==='AbortError'?'info':'error');await reloadJobs();}
    finally{state.uploadBusy=false;uploadController=null;refreshView();}
  },
  async jobAction(job,action){
    if(state.busyJobs.has(job.id))return;
    if(action==='delete'&&!await confirmAction({title:'删除这次分析？',message:'视频、转写、中间文件和学习笔记会一并清理。运行中的任务会先停止，再完成删除。',confirmLabel:'删除任务',danger:true}))return;
    if(action==='cancel'&&!await confirmAction({title:'取消这次分析？',message:'后台会停止继续处理，已有用量不一定能够退还。材料仍会保留，直到到期或删除。',confirmLabel:'取消分析'}))return;
    state.busyJobs.add(job.id);refreshView();
    try{
      const result=action==='cancel'?await api.cancel(job.id):await api.remove(job.id);jobsEpoch++;
      if(action==='cancel')state.jobs=state.jobs.map(j=>j.id===job.id?{...j,...result}:j);
      else if(result)state.jobs=state.jobs.map(j=>j.id===job.id?{...j,status:'cancelled',stage:'deleting'}:j);
      else state.jobs=state.jobs.filter(j=>j.id!==job.id);
      notify(action==='cancel'?'已请求取消分析。':result?'正在停止任务并清理文件，完成后会从列表移除。':'任务和文件已删除。');
      if(action==='delete'&&route===`tasks/${job.id}`)navigate('/tasks');
      refreshQueued=true;await reloadJobs();
    }catch(error){notify(error.message,'error');}finally{state.busyJobs.delete(job.id);refreshView();}
  },
};

async function reloadJobs(){
  if(!state.session||state.expired||(state.session.capabilities?.accounts&&!state.session.user))return;
  if(jobsPromise){refreshQueued=true;return jobsPromise;}
  state.jobsRefreshing=true;refreshView();
  jobsPromise=(async()=>{
    do{
      refreshQueued=false;const epoch=jobsEpoch;
      try{const jobs=await api.listJobs();if(epoch===jobsEpoch&&!state.expired){state.jobs=jobs;state.jobsState='ready';state.jobsError='';}}
      catch(error){if(epoch===jobsEpoch&&!state.expired){if(state.jobsState!=='error')notify('暂时无法更新任务，已保留最近一次读取的记录。','error');state.jobsState='error';state.jobsError=error.message;}}
      refreshView();
    }while(refreshQueued&&!state.expired);
  })();
  try{await jobsPromise;}finally{jobsPromise=null;state.jobsRefreshing=false;refreshView();}
}
async function poll(){clearTimeout(pollTimer);if(document.hidden||state.expired)return;await reloadJobs();pollTimer=setTimeout(poll,state.jobs.some(job=>['queued','running','retrying'].includes(job.status)||job.stage==='deleting')?2500:10000);}

function mountRoute(){
  activeView?.dispose?.();closeNav();
  let parsed;try{parsed=parsedRoute();}catch{parsed={path:'not-found',params:new URLSearchParams()};}route=parsed.path;
  const authRoutes=['login','register','forgot','reset','verify'];
  document.body.classList.toggle('auth-layout',authRoutes.includes(route)||(state.session?.capabilities?.accounts&&!state.session.user));
  const current=route.startsWith('read/')?'library':route.split('/')[0];
  document.querySelectorAll('#main-nav a').forEach(a=>{const selected=a.dataset.route===current;a.classList.toggle('selected',selected);if(selected)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current');});
  document.querySelector('#breadcrumb').textContent=authRoutes.includes(route)?'账户与验证':(navItems.find(([key])=>key===current)?.[1]||'学习空间');
  if(state.expired)activeView=emptyState('页面会话已过期','刷新页面重新连接，已经提交的任务会继续保存在服务端。',button('刷新页面',()=>location.reload(),{kind:'primary'}),'lock');
  else if(authRoutes.includes(route))activeView=renderAuth(ctx,route,parsed.params);
  else if(state.session?.capabilities?.accounts&&!state.session.user)activeView=renderAuth(ctx,'login',parsed.params);
  else if(route==='overview')activeView=renderOverview(ctx);
  else if(route==='new')activeView=renderNew(ctx);
  else if(route==='tasks')activeView=renderTasks(ctx,parsed.params);
  else if(/^tasks\/[^/]+$/.test(route))activeView=renderDetail(ctx,route.slice(6));
  else if(route==='library')activeView=renderLibrary(ctx);
  else if(/^read\/[^/]+$/.test(route))activeView=renderReader(ctx,route.slice(5));
  else if(route==='usage')activeView=renderUsage(ctx);
  else if(route==='settings')activeView=renderSettings(ctx);
  else activeView=emptyState('没有这个页面','可以回到工作台，继续浏览已有任务和笔记。',button('返回工作台',()=>navigate('/overview'),{kind:'primary'}));
  document.querySelector('#content').replaceChildren(activeView);
  document.title=`${activeView.querySelector('h1')?.textContent||'学习空间'} · DVA`;
  activeView.querySelector('h1')?.focus({preventScroll:true});window.scrollTo(0,0);updateChrome();
}

api.onExpired=()=>{if(state.expired)return;state.expired=true;jobsEpoch++;state.jobs=[];clearTimeout(pollTimer);uploadController?.abort();mountRoute();};
document.querySelector('#main-nav').append(...navItems.map(([path,label,symbol])=>el('a',{href:`#/${path}`,'data-route':path},icon(symbol),label)));
document.querySelector('#theme-toggle').append(icon('sun'));
document.querySelector('#theme-toggle').addEventListener('click',()=>{const choices=['system','light','dark'];ctx.setPreferences({theme:choices[(choices.indexOf(state.preferences.theme)+1)%choices.length]});});
document.querySelector('#menu-toggle').append(icon('menu'));
document.querySelector('#menu-toggle').addEventListener('click',()=>{const open=!document.body.classList.contains('nav-open');document.body.classList.toggle('nav-open',open);document.querySelector('#menu-toggle').setAttribute('aria-expanded',String(open));document.querySelector('#nav-backdrop').hidden=!open;syncNav();if(open)document.querySelector('#main-nav a').focus();});
document.querySelector('#sidebar').prepend(button('',()=>{closeNav();document.querySelector('#menu-toggle').focus();},{kind:'quiet',symbol:'close',class:'icon-button nav-close','aria-label':'关闭导航'}));
document.querySelector('#nav-backdrop').addEventListener('click',closeNav);
document.querySelector('#connection-retry').addEventListener('click',()=>reloadJobs());
document.addEventListener('keydown',event=>{if(event.key==='Escape'&&document.body.classList.contains('nav-open')){closeNav();document.querySelector('#menu-toggle').focus();}});
mobileNav.addEventListener('change',()=>{closeNav();syncNav();});syncNav();
document.addEventListener('visibilitychange',()=>{clearTimeout(pollTimer);if(!document.hidden)poll();});
window.addEventListener('hashchange',mountRoute);
window.addEventListener('beforeunload',event=>{if(state.uploadBusy){event.preventDefault();event.returnValue='';}});
window.addEventListener('pagehide',()=>{clearTimeout(pollTimer);activeView?.dispose?.();});
matchMedia('(prefers-color-scheme: dark)').addEventListener('change',()=>{if(state.preferences.theme==='system')applyPreferences();});
readPreferences();applyPreferences();document.querySelector('#demo-banner').hidden=!demo;
async function start(){try{state.session=await api.session();mountRoute();poll();}catch(error){document.querySelector('#content').replaceChildren(errorState(error.message,()=>location.reload()));}}
start();
