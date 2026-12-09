(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const panel=$('fast-panel'), input=$('fast-input'), list=$('fast-turns'), note=$('fast-notice');
  let snapshot=null,loading=null,working=false,fast=false,draftRequest=null,lastRender='';
  function notice(text){note.textContent=text;}
  async function call(path,body) {
    const response=await fetch('/local/fast'+path,body===undefined ? {} : {
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)
    });
    const data=await response.json().catch(()=>({}));
    if(!response.ok) throw Error(data.error||'连接失败，请稍后重试');
    return data;
  }
  function bubble(role,text) {
    const el=document.createElement('div'), label=document.createElement('small'), content=document.createElement('div');
    el.className='fast-bubble '+role;label.textContent=role==='user'?'你':'Qwen · 快思考';
    content.textContent=text;el.append(label,content);return el;
  }
  function render(data) {
    snapshot=data;
    const stamp=data.updated?new Date(data.updated*1000).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'}):'尚未拉取';
    $('fast-stamp').textContent=data.history_count+' 条 Being 历史 · '+stamp;
    $('fast-stamp').title=data.coverage;
    $('fast-coverage').textContent=data.coverage+' · 发言时将可见历史和状态发送至 OpenRouter';
    const sig=data.turns.map(row=>row.id).join(',');
    if(sig!==lastRender || !list.childElementCount){
      lastRender=sig;
      const atEnd=list.scrollHeight-list.scrollTop-list.clientHeight<60;
      list.replaceChildren();
      if(!data.turns.length) {
        const p=document.createElement('p');p.className='fast-empty';
        p.textContent='可以接着 Being 的对话提问。快聊内容由你决定何时同步给 Being。';list.append(p);
      }
      for(const row of data.turns) list.append(bubble('user',row.question),bubble('assistant',row.answer));
      if(atEnd || working) list.scrollTop=list.scrollHeight;
    }
    const btn=$('fast-sync');
    btn.disabled=working || !data.pending.length;
    btn.textContent=data.pending.length?'同步给 Being · '+data.pending.length:data.unconfirmed?'等待 Being 确认':'同步给 Being';
    $('fast-send').disabled=working||!data.configured;
  }
  function refresh() {
    if(loading) return loading;
    loading=(async()=>{
      try {
        if(!snapshot) render(await call(''));
        render(await call('/refresh',{}));
      }catch(e){notice(e.message);}finally{loading=null;}
    })();
    return loading;
  }
  function mode(on) {
    fast=on;
    $('app').classList.toggle('fast-mode',on);
    panel.hidden=!on;
    $('slow-tab').setAttribute('aria-pressed',String(!on));
    $('fast-tab').setAttribute('aria-pressed',String(on));
    if(on) refresh();
    else if(typeof reconcileHistory==='function') reconcileHistory();
  }
  $('fast-tab').onclick=()=>mode(true);
  $('slow-tab').onclick=()=>mode(false);
  $('fast-refresh').onclick=()=>refresh();
  input.oninput=()=>{draftRequest=null;};
  $('fast-form').onsubmit=async e=>{
    e.preventDefault();
    const question=input.value.trim();
    if(!question||working) return;
    working=true;input.readOnly=true;
    if(snapshot) render(snapshot);
    draftRequest=draftRequest||crypto.randomUUID();
    notice('正在读取最新上下文并询问 Qwen…');
    try {
      const result=await call('/ask',{message:question,request_id:draftRequest});
      input.value='';draftRequest=null;
      notice(result.clipped?'本轮输入已按模型窗口保留最近记录。':'');
      render(await call(''));
    }catch(err){notice(err.message);}
    finally{working=false;input.readOnly=false;if(snapshot)render(snapshot);}
  };
  const dialog=$('fast-preview');
  $('fast-sync').onclick=()=>{
    if(!snapshot||working)return;
    const selected=snapshot.pending.slice();
    $('fast-transcript').textContent=selected.map(r=>'你：'+r.question+'\nQwen：'+r.answer).join('\n\n');
    $('fast-confirm').onclick=async()=>{
      if(working)return;
      working=true;dialog.close();render(snapshot);notice('正在提交给 Being…');
      try {
        const result=await call('/sync',{ids:selected.map(r=>r.id)});
        notice(result.sent?'Being 已确认收到 '+result.sent+' 轮对话。':'已提交，等待 Being 历史确认。');
      }catch(err){notice(err.message);}
      finally{working=false;try{render(await call(''));}catch(err){notice(err.message);}}
    };
    dialog.showModal();
  };
  $('fast-cancel').onclick=()=>dialog.close();
  const periodic=()=>{if(!document.hidden && fast && !working) refresh();};
  document.addEventListener('visibilitychange',periodic);
  setInterval(periodic,60000);
  // 首次打开已登录页面即预取；向 OpenRouter 发送内容只发生在快聊提问时。
  refresh();
})();
