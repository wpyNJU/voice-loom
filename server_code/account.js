async function loadAccountPanel() {
  const models = document.getElementById('used-models');
  const devices = document.getElementById('trusted-devices');
  function row(parent,title,detail,action,click) {
    const item=document.createElement('div'), copy=document.createElement('div');
    const name=document.createElement('strong'),meta=document.createElement('small');
    item.className='account-row'; name.textContent=title;meta.textContent=detail;copy.append(name,meta);item.append(copy);
    parent.append(item);
    if (!action) return;
    const button=document.createElement('button');
    button.type='button';button.className='btn-sm';button.textContent=action;
    button.onclick=async()=>{
      button.disabled=true;
      try {await click();} catch(err){setConfigStatus(err.message,'error');} finally{button.disabled=false;}
    };
    item.append(button);
  }
  async function read(url, options) {
    const res=await fetch(url,options);
    const data=await res.json();
    if (!res.ok || data.ok===false || data.rolled_back) throw Error(data.error||'操作失败');
    return data;
  }
  try {
    const [history,bound]=await Promise.all([read('/local/models'),read('/local/devices')]);
    models.replaceChildren();devices.replaceChildren();
    if(!history.length) models.textContent='模型首次完整回复后会出现在这里。';
    for(const entry of history) {
      row(models,entry.model,[entry.provider,entry.base].filter(Boolean).join(' · '),'切换',async()=>{
        const data=await read('/local/models/'+entry.id,{method:'POST'});
        if(data.config) applyLlmConfigView(data.config);
        await loadLlmConfig();setConfigStatus('✓ 已切换模型','success');
      });
    }
    for(const dev of bound) {
      row(devices,dev.label,dev.current?'当前设备':'已信任');
    }
  }catch(err){models.textContent=err.message;}
}
