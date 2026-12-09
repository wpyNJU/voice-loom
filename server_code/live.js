const local=['127.0.0.1','localhost'].includes(location.hostname)&&location.port==='8783';
if(!local)await import('/device.js');
const el=id=>document.getElementById(id);
const models={gemini:'Gemini 4 Live',doubao:'豆包 Seeduplex',qwen:'Qwen3.8 Omni Flash Realtime'};
let selected=localStorage.getItem('loom-live-provider');
if(!Object.hasOwn(models,selected))selected='gemini';
const modelTitle=document.querySelector('h1 small');
modelTitle.textContent=models[selected];
document.title='Loom · '+models[selected];
const setStatus=text=>el('status').textContent=text;
let socket,connecting,voice=false,audio,micStream,processor,source,mute,nextPlay=0;
let tasks=[],chat=[],detailView='',pendingAck=null,stopping=false,lastState='',lastTry=0;
const sources=new Set();
let voiceAudioSeen=false;
function send(message){if(socket?.readyState===WebSocket.OPEN)socket.send(JSON.stringify(message));}
async function api(path,post=false,data){
  const headers={'X-Loom-Local':'1'};
  if(data!==undefined)headers['Content-Type']='application/json';
  const res=await fetch('/local/live/'+path,{method:post?'POST':'GET',headers,body:JSON.stringify(data),cache:'no-store'});
  if(!res.ok){const e=await res.json().catch(()=>({}));throw Error(e.error||'Loom 服务返回 HTTP '+res.status);}
  return res.json();
}
function append(parent,tag,txt,cls){
  const node=document.createElement(tag);node.textContent=txt;if(cls)node.className=cls;parent.append(node);return node;
}
function render(s){
  tasks=s.tasks||[];
  if(s.chat){
    const signature=JSON.stringify(s.chat);
    if(signature!==lastState){
      lastState=signature;chat=s.chat;
      const tl=el('timeline'),bottom=tl.scrollHeight-tl.clientHeight-tl.scrollTop<120;
      el('posts').replaceChildren();
      for(const row of chat){
        const bubble=append(el('posts'),'div',row.text,'bubble '+row.role);
        if(row.role==='assistant')bubble.dataset.model=models[row.provider||'gemini'];
      }
      if(bottom)tl.scrollTop=tl.scrollHeight;
    }
  }
  const active=tasks.filter(t=>!['completed','failed','cancelled'].includes(t.status)).length;
  el('tasks').textContent=active?'任务 · '+active:'任务';
  if(detailView==='tasks')showTasks();
}
const labels={queued:'等待 Being 回填',running:'执行中',update_requested:'已请求补充',cancel_requested:'已请求停止',completed:'已完成',failed:'执行失败',cancelled:'已停止'};
function showTasks(){
  const box=el('details');box.replaceChildren();
  if(!tasks.length)append(box,'p','暂无委托。');
  for(const t of tasks){
    const card=append(box,'article','');append(card,'strong',t.objective);
    append(card,'p',labels[t.status]||t.status);
    if(t.delivery==='unconfirmed'||t.delivery==='rejected')append(card,'small',t.delivery==='rejected'?'递交被 Being 拒绝':'递交尚未确认');
    if(t.detail)append(card,'p',t.detail);
    append(card,'small',t.id+' · 第 '+t.revision+' 版');
  }
}
function syncControls(box){
  const sharing=append(box,'details','');
  append(sharing,'summary','将近期对话同步给 Being');
  const entries=append(sharing,'div',''),message=append(sharing,'p','');
  const submit=append(sharing,'button','确认同步所选消息');
  let loading=false;
  async function preview(){
    submit.disabled=true;entries.replaceChildren();message.textContent='读取待同步对话…';
    try{
      const s=await api('share',true,{action:'preview'});
      for(const m of s.messages){
        const label=append(entries,'label','');label.style.display='block';
        const check=document.createElement('input');check.type='checkbox';check.checked=true;check.value=m.id;
        label.append(check);append(label,'span',(m.role==='user'?'你：':'Loom：')+m.text);
      }
      message.textContent=s.messages.length?'已列出最近 '+s.messages.length+' 条未同步消息。':'没有待同步的消息。';
      if(s.last?.state==='pending')message.textContent+=' 上批等待 Being 历史回读。';
      if(s.last?.state==='confirmed')message.textContent+=' 上批已在 Being 历史确认。';
      submit.disabled=!s.messages.length;
    }catch(e){message.textContent=e.message;}
  }
  sharing.ontoggle=()=>{if(sharing.open&&!loading)preview();};
  submit.onclick=async()=>{
    const ids=[...entries.querySelectorAll('input:checked')].map(n=>Number(n.value));
    if(!ids.length){message.textContent='请选择要同步的消息。';return;}
    loading=true;submit.disabled=true;
    try{
      const r=await api('share',true,{action:'confirm',ids});
      await preview();
      message.textContent=r.state==='confirmed'?'已在 Being 历史回读确认 '+r.count+' 条。':'已提交 '+r.count+' 条，等待 Being 历史回读。';
    }catch(e){message.textContent=e.message;submit.disabled=false;}
    finally{loading=false;}
  };
  const view=append(box,'details','');append(view,'summary','查看当前模型新会话的上下文');
  const pre=append(view,'pre','');pre.style.cssText='white-space:pre-wrap;overflow-wrap:anywhere';
  view.ontoggle=async()=>{
    if(!view.open)return;
    try{const r=await api('share',true,{action:'context_view',provider:selected});pre.textContent=(r.instructions||'Being 未导出角色提示词')+'\n\n'+JSON.stringify(r.context,null,2);}
    catch(e){pre.textContent=e.message;}
  };
}
function showPanel(view){
  detailView=view;el('title').textContent=view==='tasks'?'Being 任务':'设置';
  if(view==='tasks')showTasks();
  else{
    const box=el('details');box.replaceChildren();
    const modelLabel=append(box,'label','对话模型 ');
    const select=append(modelLabel,'select','');
    for(const [id,name] of Object.entries(models)){const option=append(select,'option',name);option.value=id;}
    select.value=selected;
    const modelNote=append(box,'small','');
    const updateNote=()=>{modelNote.textContent=selected==='doubao'?'键盘输入由豆包先合成语音再提问，会增加延迟。':'';};
    updateNote();
    select.onchange=async()=>{
      select.disabled=true;
      try{
        if(connecting)await connecting.catch(()=>{});
        stopAudio();
        const previous=socket;socket=null;previous?.close();
        el('stream').hidden=true;el('stream').textContent='';
        selected=select.value;localStorage.setItem('loom-live-provider',selected);
        modelTitle.textContent=models[selected];document.title='Loom · '+models[selected];updateNote();
        setStatus('已选择 '+models[selected]);
        if(voice)await connect();
      }catch(e){setStatus(e.message);}finally{select.disabled=false;}
    };
    const profile=append(box,'section','');
    const pull=append(box,'button','让 Being 导出上下文');
    const exported=append(box,'details','');
    append(exported,'summary','查看完整导出数据');
    const output=append(exported,'pre','');output.style.cssText='white-space:pre-wrap;overflow-wrap:anywhere';
    let poll;
    const showExport=async()=>{
      clearTimeout(poll);
      if(!pull.isConnected||detailView!=='settings')return;
      const result=await api('share',true,{action:'export_status'});
      if(!pull.isConnected||detailView!=='settings')return;
      pull.disabled=result.state==='waiting';
      if(result.export){
        const identity=result.export.identity||{}, persona=result.export.persona||{};
        profile.replaceChildren();
        append(profile,'strong','身份与设定');
        const fields=[['Being 名字',identity.being_name||persona.name],['用户名字',identity.human_name],
          ['角色与关系',persona.role],['对你的称呼',persona.user_address],['说话风格',persona.speaking_style],
          ['长期约定',persona.standing_rules]];
        for(const [label,value] of fields){
          const display=Array.isArray(value)?value.join('、'):value;
          append(profile,'p',label+' · '+(typeof display==='string'&&display.trim()?display:'尚未导出'));
        }
      }
      const labels={waiting:'Being 正在导出…',partial:'Being 返回了部分上下文',reported_complete:'Being 报告已完整导出',none:'尚未导出'};
      output.textContent=result.export?labels[result.state]+'\n\n'+JSON.stringify(result.export,null,2):result.error||labels[result.state]||'导出失败';
      pull.textContent=pull.disabled?labels.waiting:'让 Being 导出上下文';
      if(result.state==='waiting')poll=setTimeout(checkExport,5000);
    };
    const checkExport=()=>showExport().catch(e=>{output.textContent=e.message;pull.disabled=false;});
    checkExport();
    pull.onclick=async()=>{
      pull.disabled=true;
      try{clearTimeout(poll);await api('context',true);exported.open=true;await showExport();}
      catch(e){pull.textContent=e.message;}
      finally{if(pull.textContent!=='Being 正在导出…')pull.disabled=false;}
    };
    syncControls(box);
    const links=append(box,'div','','links');append(links,'a','Being 模型与连接设置').href='/settings?panel=1';
    if(local)append(links,'a','查看本机旧对话').href='/archive';
  }
  el('panel').showModal();
}
el('tasks').onclick=()=>showPanel('tasks');el('settings').onclick=()=>showPanel('settings');
el('close').onclick=()=>el('panel').close();el('panel').onclose=()=>detailView='';
function acknowledge(){
  if(pendingAck && !sources.size){
    send({type:'delivered',id:pendingAck});pendingAck=null;
  }
}
function stopAudio(){
  for(const src of sources){src.onended=null;try{src.stop();}catch{}}
  sources.clear();nextPlay=0;pendingAck=null;voiceAudioSeen=false;send({type:'playing',on:false});
}
function play(d){
  if(!voice||!audio||audio.state!=='running')return;
  const b=atob(d.data),len=b.length>>1,rate=Number(/rate=(\d+)/.exec(d.mime)?.[1])||24000;
  if(!len)return;
  const buf=audio.createBuffer(1,len,rate),arr=buf.getChannelData(0);
  for(let i=0;i<len;i++){let v=b.charCodeAt(i*2)|(b.charCodeAt(i*2+1)<<8);if(v>=32768)v-=65536;arr[i]=v/32768;}
  const src=audio.createBufferSource();src.buffer=buf;src.connect(audio.destination);
  nextPlay=Math.max(nextPlay,audio.currentTime+.025);src.start(nextPlay);nextPlay+=buf.duration;
  if(!sources.size)send({type:'playing',on:true});
  sources.add(src);voiceAudioSeen=true;
  src.onended=()=>{sources.delete(src);if(!sources.size){send({type:'playing',on:false});acknowledge();}};
}
async function refresh(){
  const s=await api('state');render(s);
  if(s.pending&&!connecting&&!socket&&!document.hidden&&Date.now()-lastTry>12000)connect().catch(e=>setStatus(e.message));
}
async function connect(){
  if(connecting)return connecting;
  if(socket?.readyState===WebSocket.OPEN)return;
  lastTry=Date.now();
  connecting=(async()=>{
    const boot=await api('share',true,{action:'connect',provider:selected});render(boot);
    await new Promise((resolve,reject)=>{
      const ws=socket=new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/live/socket?ticket='+encodeURIComponent(boot.ticket));
      let ready=false,reason='';
      const timeout=setTimeout(()=>{reason=models[selected]+' 连接超时';ws.close();},45000);
      ws.onmessage=evt=>{
        if(socket!==ws)return;
        const d=JSON.parse(evt.data);
        if(d.type==='ready'){
          ready=true;clearTimeout(timeout);if(voice)send({type:'voice',on:true});
          setStatus(voice?'通话中':models[selected]+' 已连接');resolve();
        }else if(d.type==='delta'){
          el('stream').hidden=false;el('stream').textContent+=d.text;
          el('timeline').scrollTop=el('timeline').scrollHeight;
        }else if(d.type==='tasks'){tasks=d.tasks;render({tasks});}
        else if(d.type==='reload_context'){reason='正在载入 Being 新导出的上下文';ws.close();if(!voice)setTimeout(()=>{if(!socket)connect().catch(e=>setStatus(e.message));},500);}
        else if(d.type==='audio')play(d);
        else if(d.type==='interrupted'){
          stopAudio();el('stream').hidden=true;el('stream').textContent='';
        }else if(d.type==='turn'){
          el('stream').hidden=true;el('stream').textContent='';
          const receipt=(!voice||voiceAudioSeen)?d.event:null;voiceAudioSeen=false;
          refresh().then(()=>{if(socket===ws&&receipt){pendingAck=receipt;acknowledge();}}).catch(e=>setStatus(e.message));
          setStatus(voice?'通话中':models[selected]+' 已连接');
        }else if(d.type==='error'){reason=d.text;setStatus(reason);}
      };
      ws.onerror=()=>{reason=reason||'实时连接失败';};
      ws.onclose=()=>{
        clearTimeout(timeout);if(socket!==ws)return;socket=null;
        stopAudio();el('stream').hidden=true;el('stream').textContent='';
        setStatus(reason||'连接已结束');if(!ready)reject(Error(reason||'连接失败'));
        if(voice&&!stopping)setTimeout(()=>{if(voice&&!socket)connect().catch(e=>setStatus(e.message));},1800);
      };
    });
  })();
  try{return await connecting;}finally{connecting=null;}
}
async function endVoice(){
  stopping=true;voice=false;stopAudio();
  processor?.disconnect();source?.disconnect();mute?.disconnect();
  for(const track of micStream?.getTracks()||[])track.stop();
  if(audio)await audio.close().catch(()=>{});
  audio=null;micStream=null;processor=null;source=null;mute=null;
  send({type:'voice',on:false});el('mic').textContent='语音';el('mic').setAttribute('aria-pressed','false');
  stopping=false;setStatus('语音已关闭');
}
el('mic').onclick=async()=>{
  const button=el('mic');button.disabled=true;
  try{
    if(voice){await endVoice();return;}
    if(!navigator.mediaDevices?.getUserMedia)throw Error('当前浏览器无法访问麦克风');
    audio=new AudioContext();await audio.resume();
    micStream=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true,noiseSuppression:true,autoGainControl:true}});
    await audio.audioWorklet.addModule('/live-pcm.js');
    await connect();voice=true;
    source=audio.createMediaStreamSource(micStream);processor=new AudioWorkletNode(audio,'loom-pcm');mute=audio.createGain();mute.gain.value=0;
    processor.port.onmessage=e=>{
      if(!voice||socket?.readyState!==WebSocket.OPEN||socket.bufferedAmount>256000)return;
      const bytes=new Uint8Array(e.data.pcm);
      send({type:'audio',data:btoa(String.fromCharCode(...bytes)),speaking:e.data.speaking});
    };
    send({type:'voice',on:true});source.connect(processor);processor.connect(mute);mute.connect(audio.destination);
    button.textContent='结束通话';button.setAttribute('aria-pressed','true');setStatus('通话中');
  }catch(e){await endVoice();setStatus(e.message);}
  finally{button.disabled=false;}
};
el('composer').onsubmit=async e=>{
  e.preventDefault();const q=el('question'),text=q.value.trim();if(!text)return;
  el('send').disabled=true;
  try{await connect();stopAudio();send({type:'text',text});q.value='';
    append(el('posts'),'div',text,'bubble user');setStatus(models[selected]+' 处理中…');
  }catch(err){setStatus(err.message);}
  finally{el('send').disabled=false;}
};
el('question').onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing&&e.keyCode!==229) {e.preventDefault();el('composer').requestSubmit();}};
refresh().then(()=>{if(!socket&&!connecting)setStatus('可以发消息或开始通话');}).catch(e=>setStatus(e.message));
setInterval(()=>{if(!document.hidden||voice)refresh().catch(e=>setStatus(e.message));},4000);

