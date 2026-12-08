import {el,icon,button,link,pageHeader,emptyState} from './ui.js';

function field(name,label,{type='text',autocomplete='',hint='',value='',required=true}={}) {
  const input=el('input',{id:`auth-${name}`,name,type,autocomplete,value,required});
  const wrapper=el('div',{class:'form-field'},el('label',{for:input.id},label));
  if(type==='password') {
    const reveal=button('显示',()=>{const show=input.type==='password';input.type=show?'text':'password';reveal.textContent=show?'隐藏':'显示';reveal.setAttribute('aria-pressed',String(show));},{kind:'quiet','aria-label':`显示或隐藏${label}`,'aria-pressed':'false'});
    wrapper.append(el('div',{class:'password-field'},input,reveal));
  } else wrapper.append(input);
  if(hint)wrapper.append(el('small',{class:'muted'},hint));
  return {wrapper,input};
}

export function renderAuth(ctx,kind,params) {
  const root=el('section',{class:'auth-page'});
  if(!ctx.state.session?.capabilities?.accounts) {
    root.append(pageHeader('本机私有空间','当前部署无需网站账号登录。'),emptyState('你正在使用自己的部署','已有的上传、分析和笔记功能可直接在学习空间使用。',link('进入学习空间','#/overview','primary'),'lock'),el('p',{class:'muted small centered'},'账号页面可在交互演示模式中查看。',el('a',{href:'?demo=1#/login',class:'text-link'},'打开账号演示')));
    return root;
  }
  const labels={login:['欢迎回来','继续整理值得留下的经验。'],register:['创建学习空间','使用邀请码，开始你的知识积累。'],forgot:['找回密码','通过邮箱申请密码恢复。'],reset:['设置新密码','使用恢复链接，为账户设置新密码。'],verify:['验证你的邮箱','验证完成后，进入个人学习空间。']};
  const [title,subtitle]=labels[kind] || labels.login;
  const card=el('div',{class:'auth-card panel'}),form=el('form',{novalidate:true}),error=el('p',{class:'field-error',role:'alert'}),fields={};
  const add=(name,label,options)=>{fields[name]=field(name,label,options);form.append(fields[name].wrapper);return fields[name].input;};
  card.append(el('p',{class:'section-kicker'},'DVA 个人学习空间'),el('h1',{tabindex:'-1'},title),el('p',{class:'muted'},subtitle));
  if(ctx.demo)card.append(el('p',{class:'inline-note'},'交互演示：不会创建真实账号或发送邮件。'));
  if(kind==='register')add('invite_code','邀请码',{hint:ctx.demo?'演示邀请码：DVA-DEMO':'由平台邀请提供。',autocomplete:'off'});
  if(['login','register','forgot'].includes(kind))add('email','邮箱',{type:'email',autocomplete:'email',value:ctx.state.authEmail || ''});
  if(['login','register','reset'].includes(kind)) {
    const password=add('password','密码',{type:'password',autocomplete:kind==='login'?'current-password':'new-password',hint:kind==='login'?'':'至少 8 位；真实服务端可要求更严格的密码规则。'});
    password.minLength=8;
  }
  if(['register','reset'].includes(kind))add('confirmation','确认密码',{type:'password',autocomplete:'new-password'});
  if(['reset','verify'].includes(kind)) {
    const token=params.get('token') || (ctx.demo?'DEMO-TOKEN':'');
    if(!token)card.append(el('p',{class:'inline-note'},'当前链接缺少验证信息，请使用邮箱中的完整链接。'));
    fields.token={input:{value:token}};
    if(kind==='verify')form.append(el('p',{class:'muted'},ctx.state.authEmail?`将验证 ${ctx.state.authEmail}。`:'点击下方按钮确认邮箱验证。'));
  }
  const submit=el('button',{type:'submit',class:'button primary full-width'}, {login:'登录',register:'创建账户',forgot:'申请恢复',reset:'保存新密码',verify:'确认验证'}[kind]);
  form.append(error,submit);
  for(const item of Object.values(fields))item.input.addEventListener?.('input',()=>{error.textContent='';fields.confirmation?.input.setCustomValidity('');});
  form.addEventListener('submit',async event=>{
    event.preventDefault();error.textContent='';
    if(!form.reportValidity())return;
    if(fields.confirmation&&fields.password.input.value!==fields.confirmation.input.value){fields.confirmation.input.setCustomValidity('两次密码不一致。');fields.confirmation.input.reportValidity();return;}
    if(fields.token&&!fields.token.input.value){error.textContent='请使用有效的邮箱验证或密码重置链接。';return;}
    submit.disabled=true;
    const values=Object.fromEntries(Object.entries(fields).filter(([name])=>name!=='confirmation').map(([name,item])=>[name,name==='email'?item.input.value.trim():item.input.value]));
    try {
      if(kind==='login'){await ctx.setSession(await ctx.api.login(values));ctx.navigate('/overview');ctx.notify('欢迎回来。');}
      if(kind==='register'){await ctx.api.register(values);ctx.state.authEmail=values.email;ctx.navigate('/verify');ctx.notify(ctx.demo?'演示注册已完成，请继续验证流程。':'请查看邮箱完成验证。');}
      if(kind==='forgot'){
        await ctx.api.forgot(values);ctx.state.authEmail=values.email;
        card.replaceChildren(el('div',{class:'auth-success'},icon('check'),el('h1',{tabindex:'-1'},'恢复申请已处理'),el('p',{class:'muted'},ctx.demo?'当前为演示，不会发送邮件。可以继续查看重置密码页面。':'如果该邮箱对应可恢复的账户，你将收到恢复邮件。'),ctx.demo?link('继续演示重置密码','#/reset?token=DEMO-TOKEN','primary'):link('返回登录','#/login','primary')));
      }
      if(kind==='reset'){await ctx.api.reset(values);ctx.navigate('/login',true);ctx.notify('密码已更新，请重新登录。');}
      if(kind==='verify'){await ctx.setSession(await ctx.api.verify(values));ctx.navigate('/overview',true);ctx.notify('邮箱验证流程已完成。');}
    }catch(problem){error.textContent=problem.message;}finally{submit.disabled=false;}
  });
  card.append(form);
  if(kind==='login')card.append(el('div',{class:'auth-links'},el('a',{href:'#/forgot'},'忘记密码？'),el('a',{href:'#/register'},'使用邀请注册')));
  else card.append(el('p',{class:'auth-links'},el('a',{href:'#/login'},'返回登录')));
  if(kind==='verify')card.append(button('重新发送验证邮件',async event=>{
    const control=event.currentTarget;control.disabled=true;
    try{await ctx.api.resend({email:ctx.state.authEmail});ctx.notify(ctx.demo?'演示请求已处理，不会发送真实邮件。':'验证邮件申请已处理，请检查邮箱。');}catch(problem){error.textContent=problem.message;}finally{control.disabled=false;}
  },{kind:'quiet'}));
  root.append(el('div',{class:'auth-intro'},el('p',{class:'section-kicker'},'从分享中，学习经验'),el('h2',{},'材料可能零散，',el('br'),'学习可以有条理。'),el('p',{class:'muted'},'整理方法，保留原文，让每一次复习都有依据。')),card);return root;
}
