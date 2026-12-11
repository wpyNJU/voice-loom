const el = id => document.getElementById(id);

const MODEL_LABELS = {
  gemini: 'Gemini 4 Live',
  qwen: 'Qwen3.8 Omni Flash',
  doubao: '豆包 Seeduplex',
  boson: 'Boson Higgs',
  grok: 'Grok Voice',
  cascade: '标准管线 (百炼 Qwen4 + 豆包)',
  being: 'Being (后台直连)',
};

const TASK_LABELS = {
  queued: '等待 Being 回填',
  running: '执行中',
  update_requested: '已请求补充',
  cancel_requested: '已请求停止',
  completed: '已完成',
  failed: '执行失败',
  cancelled: '已停止',
};

let selectedProvider = localStorage.getItem('loom-desktop-provider') || 'gemini';
if (!MODEL_LABELS[selectedProvider]) selectedProvider = 'gemini';
el('provider-select').value = selectedProvider;

let selectedAudioIn = localStorage.getItem('loom-audio-in') || '';
let selectedAudioOut = localStorage.getItem('loom-audio-out') || '';

async function applyAudioSink(target) {
  if (!selectedAudioOut || !target || typeof target.setSinkId !== 'function') return;
  try {
    await target.setSinkId(selectedAudioOut);
  } catch (err) {
    console.warn('setSinkId failed:', err);
  }
}

function getMicConstraints() {
  const base = { echoCancellation: true, noiseSuppression: true, autoGainControl: true };
  if (selectedAudioIn) base.deviceId = { ideal: selectedAudioIn };
  return { audio: base };
}

async function populateAudioDevices(requestPerm = false) {
  if (!navigator.mediaDevices?.enumerateDevices) return;
  if (requestPerm && navigator.mediaDevices.getUserMedia) {
    try {
      const tmp = await navigator.mediaDevices.getUserMedia({ audio: true });
      for (const t of tmp.getTracks()) t.stop();
    } catch {}
  }
  const devices = await navigator.mediaDevices.enumerateDevices();
  const inSel = el('cfg-audio-in');
  const outSel = el('cfg-audio-out');
  if (!inSel || !outSel) return;
  inSel.replaceChildren(new Option('系统默认麦克风', ''));
  outSel.replaceChildren(new Option('系统默认扬声器', ''));
  for (const d of devices) {
    if (d.kind === 'audioinput' && d.deviceId !== 'default') {
      inSel.add(new Option(d.label || `麦克风 (${d.deviceId.slice(0, 6)})`, d.deviceId));
    } else if (d.kind === 'audiooutput' && d.deviceId !== 'default') {
      outSel.add(new Option(d.label || `扬声器 (${d.deviceId.slice(0, 6)})`, d.deviceId));
    }
  }
  inSel.value = selectedAudioIn;
  outSel.value = selectedAudioOut;
}

// 实时语音 / 文本连接状态
let socket = null;
let connecting = null;
let voiceActive = false;
let audioCtx = null;
let micStream = null;
let pcmNode = null;
let micSource = null;
let muteGain = null;
let nextPlay = 0;
let pendingAck = null;
let voiceAudioSeen = false;
let stoppingVoice = false;
let callEpoch = 0;
let callInFlight = false;
let callAbortController = null;
let chatAbortController = null;
let chatStreaming = false;
let voiceStartAt = 0;
let voiceTimerId = null;
const audioSources = new Set();

function notifyRuntimeState() {
  window.dispatchEvent(
    new CustomEvent('loom:runtime-state', {
      detail: {
        voiceActive,
        viduActive,
        callInFlight: Boolean(callInFlight || connecting),
        chatStreaming,
      },
    })
  );
}

// 上下文与状态缓存
let ctxData = null;
let lastChatSig = '';
let selectedFeedScene = '';
const expandedFeedKeys = new Set();
let syncCardOpen = false;

// Vidu 视频通话状态
let viduActive = false;
let viduLiveId = '';
let viduWs = null;
let viduSeq = 0;
let viduRtc = null;
let viduLocalStream = null;
let viduMicOn = true;
let viduCamOn = false;
let viduStartAt = 0;
let viduTimerId = null;
let viduConfig = null;

function setStatus(text, online = null) {
  el('status-text').textContent = text;
  if (online !== null) {
    el('conn-dot').classList.toggle('online', online);
  }
}

function fmtDuration(ms) {
  const sec = Math.max(0, Math.floor(ms / 1000));
  const m = String(Math.floor(sec / 60)).padStart(2, '0');
  const s = String(sec % 60).padStart(2, '0');
  return `${m}:${s}`;
}

async function apiJson(url, opts = {}) {
  const res = await fetch(url, {
    ...opts,
    headers: {
      ...(opts.body ? { 'Content-Type': 'application/json' } : {}),
      ...(opts.headers || {}),
    },
    cache: 'no-store',
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function sendWs(payload) {
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify(payload));
  }
}

// ==================== 1. 上下文检视面板 ====================

function renderPersonaTab(data, query) {
  const box = el('tab-persona');
  box.replaceChildren();

  const identity = data.identity || {};
  const persona = data.persona || {};
  const fields = [
    ['Being 名字', identity.being_name || persona.name || '未导出'],
    ['用户名字', identity.human_name || '未导出'],
    ['Being ID', identity.being_id || '—'],
    ['角色与关系', persona.role || '未导出'],
    ['对你的称呼', persona.user_address || '未导出'],
    ['说话风格', persona.speaking_style || '未导出'],
    ['长期约定', Array.isArray(persona.standing_rules) ? persona.standing_rules.join('\n') : (persona.standing_rules || '未导出')],
  ];

  const card = document.createElement('div');
  card.className = 'ctx-card';
  const h3 = document.createElement('h3');
  h3.textContent = `身份与设定（导出状态：${data.export_state || 'none'}）`;
  card.append(h3);

  for (const [k, v] of fields) {
    const text = String(v);
    if (query && !k.toLowerCase().includes(query) && !text.toLowerCase().includes(query)) continue;
    const row = document.createElement('div');
    row.className = 'kv-row';
    row.innerHTML = `<div class="kv-label"></div><div class="kv-value"></div>`;
    row.querySelector('.kv-label').textContent = k;
    row.querySelector('.kv-value').textContent = text;
    card.append(row);
  }
  box.append(card);

  const instCard = document.createElement('div');
  instCard.className = 'ctx-card';
  instCard.innerHTML = `<h3>系统提示词 / Instructions</h3><pre class="code-box small"></pre>`;
  instCard.querySelector('pre').textContent = data.instructions || '（空）';
  box.append(instCard);
}

function renderHistoryTab(data, query) {
  const box = el('tab-history');
  box.replaceChildren();
  const being = data.being_context || {};
  const items = being['近期历史'] || [];

  const meta = document.createElement('div');
  meta.className = 'ctx-card';
  const syncTime = being['同步时间'] ? new Date(being['同步时间'] * 1000).toLocaleString() : '尚未同步';
  meta.innerHTML = `<h3>Being 历史快照</h3><div class="muted">同步时间：${syncTime} · 条目：${items.length} · 范围：${being['历史范围'] || '—'}</div>`;
  box.append(meta);

  let shown = 0;
  for (const [role, content] of [...items].reverse()) {
    const txt = String(content || '');
    if (query && !txt.toLowerCase().includes(query) && !String(role).toLowerCase().includes(query)) continue;
    const div = document.createElement('div');
    div.className = 'hist-item';
    div.innerHTML = `<div class="hist-role ${role === 'user' ? 'user' : ''}"></div><div class="hist-text"></div>`;
    div.querySelector('.hist-role').textContent = role || 'unknown';
    div.querySelector('.hist-text').textContent = txt;
    box.append(div);
    shown++;
  }
  if (!shown) {
    const empty = document.createElement('div');
    empty.className = 'muted';
    empty.textContent = query ? '没有匹配的历史记录。' : '暂无 Being 历史记录。';
    box.append(empty);
  }
}

function renderBeingStatusPill(st) {
  const pill = el('relay-pill');
  if (!pill || !st) return;
  pill.classList.remove('connected', 'warn');
  if (!st.has_token) {
    pill.classList.add('warn');
    pill.textContent = 'Being: 待填 Token';
    pill.title = '点击填写 Being Token 开启全场景实时监视';
  } else if (st.last_error && st.last_error.includes('403')) {
    pill.classList.add('warn');
    pill.textContent = 'Being: Token 无效';
    pill.title = st.last_error;
  } else if (st.active) {
    pill.classList.add('warn');
    pill.textContent = st.detail || 'Being 思考中…';
    pill.title = st.query ? `正在处理：${st.query}` : 'Being 正在执行';
  } else {
    pill.classList.add('connected');
    pill.textContent = 'Being 全场景已连';
    pill.title = '实时监控 Being 全场景动态与输出流';
  }
}

el('relay-pill').onclick = () => {
  if (!ctxData?.has_being_token || (ctxData?.being_status?.last_error || '').includes('403')) {
    openConfigModal('填写 Being Token（或粘贴完整 Loom 链接）即可实时监控 Being 全场景会话流。');
    return;
  }
  loadContext();
};

function renderFeedTab(data, query) {
  const box = el('tab-tasks');
  box.replaceChildren();

  const st = data.being_status || {};
  const feed = data.being_feed || { items: [], scenes: [] };

  // 1. Being 实时状态 + 直连查询卡片
  const liveCard = document.createElement('div');
  liveCard.className = 'ctx-card';
  liveCard.innerHTML = `
    <h3>Being 实时状态 · ${st.active ? (st.detail || '运行中…') : '空闲待命'}</h3>
    ${st.active && st.partial_text ? `<pre class="code-box small" style="margin-bottom:8px"></pre>` : ''}
    <form id="direct-query-form" class="task-form">
      <textarea id="direct-query-input" rows="2" placeholder="直接发给后台 Being（深度思考 / 查资料 / 写记忆）…"></textarea>
      <div class="task-actions">
        <button class="btn-mini" type="submit">提交给 Being</button>
        <button id="btn-stop-being" class="btn-mini btn-danger" type="button" ${st.active ? '' : 'disabled'}>停止 Being</button>
      </div>
      <div id="direct-query-msg" class="muted"></div>
    </form>
  `;
  if (st.active && st.partial_text) {
    liveCard.querySelector('pre').textContent = st.partial_text;
  }
  box.append(liveCard);

  liveCard.querySelector('#direct-query-form').onsubmit = async e => {
    e.preventDefault();
    const input = liveCard.querySelector('#direct-query-input');
    const msg = liveCard.querySelector('#direct-query-msg');
    const q = input.value.trim();
    if (!q) return;
    msg.textContent = '已提交给 Being，正在追踪实时输出流…';
    try {
      await apiJson('/local/desktop/query', { method: 'POST', body: JSON.stringify({ query: q }) });
      input.value = '';
      setTimeout(loadContext, 600);
    } catch (err) {
      msg.textContent = err.message;
    }
  };
  liveCard.querySelector('#btn-stop-being').onclick = async () => {
    if (chatAbortController) {
      chatAbortController.abort();
      chatAbortController = null;
    }
    chatStreaming = false;
    notifyRuntimeState();
    const stopRes = await apiJson('/local/desktop/stop', { method: 'POST' });
    setStatus(stopRes?.ok === false ? `停止 Being 失败：${stopRes.error || '未知错误'}` : '已请求停止后台 Being', stopRes?.ok !== false);
    setTimeout(loadContext, 500);
  };

  // 2. 折叠式「对话同步给 Being」
  const syncCard = document.createElement('details');
  syncCard.className = 'task-card';
  syncCard.open = syncCardOpen;
  syncCard.ontoggle = () => { syncCardOpen = syncCard.open; };
  syncCard.innerHTML = `
    <summary><span class="task-summary-title">对话同步给 Being</span><span class="task-badge">${data.has_being_token ? '可用' : '需Token'}</span></summary>
    <div class="task-body">
      <div class="muted" style="margin:8px 0">${data.has_being_token ? '挂断语音会自动同步；也可在此手动挑选同步。' : '未配置 Being Token。'}</div>
      <button id="btn-sync-preview" class="btn-mini" type="button">查看待同步对话</button>
      <div id="sync-area" style="margin-top:8px"></div>
    </div>
  `;
  box.append(syncCard);

  syncCard.querySelector('#btn-sync-preview').onclick = async () => {
    const area = syncCard.querySelector('#sync-area');
    area.textContent = '读取中…';
    try {
      const s = await apiJson('/local/live/share', { method: 'POST', body: JSON.stringify({ action: 'preview' }) });
      area.replaceChildren();
      if (!s.messages.length) { area.textContent = '没有待同步的新消息。'; return; }
      for (const m of s.messages) {
        const lbl = document.createElement('label');
        lbl.style.cssText = 'display:block;font-size:12px;margin:4px 0';
        const cb = document.createElement('input');
        cb.type = 'checkbox'; cb.checked = true; cb.value = m.id;
        lbl.append(cb, ` ${m.role === 'user' ? '你' : 'Loom'}：${m.text.slice(0, 80)}`);
        area.append(lbl);
      }
      const btn = document.createElement('button');
      btn.className = 'btn-mini'; btn.style.marginTop = '8px';
      btn.textContent = `确认同步 (${s.messages.length} 条)`;
      btn.onclick = async () => {
        const ids = [...area.querySelectorAll('input:checked')].map(n => Number(n.value));
        if (!ids.length) return;
        btn.disabled = true;
        try {
          const r = await apiJson('/local/live/share', { method: 'POST', body: JSON.stringify({ action: 'confirm', ids }) });
          area.textContent = r.state === 'confirmed' ? `已确认同步 ${r.count} 条。` : `已提交 ${r.count} 条，等待回读。`;
        } catch (err) { area.textContent = err.message; }
      };
      area.append(btn);
    } catch (err) { area.textContent = err.message; }
  };

  // 3. 全场景筛选栏
  const toolbar = document.createElement('div');
  toolbar.className = 'tasks-toolbar';
  const select = document.createElement('select');
  select.style.cssText = 'background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:7px;padding:3px 7px;font-size:12px;max-width:190px';
  const optAll = document.createElement('option');
  optAll.value = ''; optAll.textContent = `全部场景 (${(feed.items || []).length})`;
  select.append(optAll);
  for (const sc of feed.scenes || []) {
    const opt = document.createElement('option');
    opt.value = sc.scene_id;
    opt.textContent = `${sc.scene_label} (${sc.count})`;
    select.append(opt);
  }
  select.value = selectedFeedScene;
  select.onchange = () => { selectedFeedScene = select.value; renderFeedTab(ctxData, el('ctx-search').value.trim().toLowerCase()); };

  const titleSpan = document.createElement('span');
  titleSpan.className = 'muted';
  titleSpan.textContent = '全场景会话流';
  toolbar.append(titleSpan, select);
  box.append(toolbar);

  // 4. 全场景时间线卡片（折叠展开）
  const items = (feed.items || []).filter(it => {
    if (selectedFeedScene && it.scene_id !== selectedFeedScene) return false;
    if (query && !(`${it.scene_label} ${it.role} ${it.sender} ${it.content}`).toLowerCase().includes(query)) return false;
    return true;
  });

  if (!items.length) {
    const empty = document.createElement('div');
    empty.className = 'muted';
    empty.textContent = '暂无 Being 会话记录（配置 Being Token 后自动同步全场景消息）。';
    box.append(empty);
    return;
  }

  for (const it of items) {
    const card = document.createElement('details');
    card.className = 'task-card';
    card.open = expandedFeedKeys.has(it.k);
    card.ontoggle = () => {
      if (card.open) expandedFeedKeys.add(it.k);
      else expandedFeedKeys.delete(it.k);
    };
    const ts = it.at ? new Date(it.at * 1000).toTimeString().slice(0, 5) : '';
    const who = it.role === 'user' ? '用户' : (it.sender || 'Being');
    const preview = String(it.content || '').replace(/\s+/g, ' ').slice(0, 60);
    card.innerHTML = `
      <summary>
        <span class="task-badge ${it.role === 'user' ? 'completed' : 'running'}"></span>
        <span class="task-summary-title"></span>
        <span class="muted" style="flex-shrink:0">${ts}</span>
      </summary>
      <div class="task-body">
        <div class="muted" style="margin-top:6px"></div>
        <div class="kv-value"></div>
      </div>
    `;
    card.querySelector('.task-badge').textContent = it.scene_label || '主会话';
    card.querySelector('.task-summary-title').textContent = `${who}：${preview}`;
    card.querySelector('.task-body .muted').textContent = `场景：${it.scene_label} (${it.scene_id || 'default'}) · ${who}`;
    card.querySelector('.task-body .kv-value').textContent = it.content;
    box.append(card);
  }
}

function renderRawTab(data) {
  const full = {
    instructions: data.instructions,
    context: data.front_context,
  };
  const json = JSON.stringify(full, null, 2);
  el('raw-meta').textContent = `大小：${(json.length / 1024).toFixed(1)} KB`;
  el('raw-json').textContent = json;
}

function renderContext() {
  if (!ctxData) return;
  const query = el('ctx-search').value.trim().toLowerCase();
  const beingName = ctxData.identity?.being_name || ctxData.persona?.name || 'Loom';
  el('being-name-pill').textContent = beingName;
  renderBeingStatusPill(ctxData.being_status);
  renderPersonaTab(ctxData, query);
  renderHistoryTab(ctxData, query);
  renderFeedTab(ctxData, query);
  renderRawTab(ctxData);
}

async function loadContext() {
  try {
    ctxData = await apiJson(`/local/desktop/context?provider=${encodeURIComponent(selectedProvider)}`);
    renderContext();
    renderChat(ctxData.chat || []);
  } catch (err) {
    setStatus(`加载上下文失败：${err.message}`);
  }
}

// Tab 切换
document.querySelectorAll('.tab').forEach(btn => {
  btn.onclick = () => {
    document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
    btn.classList.add('active');
    el(`tab-${btn.dataset.tab}`).classList.add('active');
  };
});

el('ctx-search').oninput = renderContext;
el('btn-refresh-ctx').onclick = loadContext;
el('btn-copy-ctx').onclick = async () => {
  await navigator.clipboard.writeText(el('raw-json').textContent || '');
  el('btn-copy-ctx').textContent = '已复制';
  setTimeout(() => { el('btn-copy-ctx').textContent = '复制 JSON'; }, 1500);
};
el('btn-export-ctx').onclick = async () => {
  const btn = el('btn-export-ctx');
  btn.disabled = true;
  btn.textContent = '导出中…';
  try {
    await apiJson('/local/live/context', { method: 'POST' });
    setStatus('已向 Being 发起上下文导出，稍后将自动更新');
    setTimeout(loadContext, 4000);
  } catch (err) {
    setStatus(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = '导出';
  }
};

// ==================== 2. 聊天与实时语音通话 ====================

function appendToolReceipt(evt) {
  const res = evt.result || {};
  const isErr = Boolean(res.error);
  let text = '';
  if (evt.name === 'sync_dialogue') {
    text = isErr
      ? `⚠️ sync_dialogue 失败：${res.error}`
      : (res.synced ? `✓ 已调用 sync_dialogue · 同步 ${res.count} 条对话给 Being（${res.state}）` : `✓ sync_dialogue · ${res.reason || '无新消息'}`);
  } else if (evt.name === 'auto_sync_voice_end') {
    text = isErr ? `⚠️ 挂断自动同步失败：${res.error}` : `✓ 挂断语音自动同步 · 已同步 ${res.count} 条对话给 Being`;
  } else if (evt.name === 'auto_sync_threshold') {
    text = isErr ? `⚠️ 阈值自动同步失败：${res.error}` : `✓ 超阈值自动增量同步 · 已同步 ${res.count} 条对话给 Being`;
  } else if (evt.name === 'query_being') {
    text = isErr ? `⚠️ query_being 失败：${res.error}` : `🧠 已提交给后台 Being · ${(res.query || '').slice(0, 44)}`;
  } else if (evt.name === 'stop_being') {
    text = isErr ? `⚠️ 停止 Being 失败：${res.error}` : `⏹️ 已请求停止后台 Being`;
  } else {
    text = isErr ? `⚠️ ${evt.name} 失败：${res.error}` : `🔧 已调用 ${evt.name}`;
  }
  const pill = document.createElement('div');
  pill.className = `tool-receipt${isErr ? ' err' : ''}`;
  pill.textContent = text;
  el('posts').append(pill);
  el('timeline').scrollTop = el('timeline').scrollHeight;
  setStatus(text);
}

function renderChat(rows) {
  const sig = JSON.stringify(rows);
  if (sig === lastChatSig) return;
  lastChatSig = sig;
  const tl = el('timeline');
  const nearBottom = tl.scrollHeight - tl.clientHeight - tl.scrollTop < 140;
  const posts = el('posts');
  posts.replaceChildren();
  for (const row of rows) {
    const div = document.createElement('div');
    div.className = `bubble ${row.role}`;
    div.textContent = row.text;
    if (row.role === 'assistant') {
      div.dataset.model = MODEL_LABELS[row.provider || 'gemini'] || row.provider || 'Loom';
    }
    posts.append(div);
  }
  if (nearBottom) tl.scrollTop = tl.scrollHeight;
}

function acknowledge() {
  if (pendingAck && !audioSources.size) {
    sendWs({ type: 'delivered', id: pendingAck });
    pendingAck = null;
  }
}

function stopAudio() {
  for (const src of audioSources) {
    src.onended = null;
    try { src.stop(); } catch {}
  }
  audioSources.clear();
  nextPlay = 0;
  pendingAck = null;
  voiceAudioSeen = false;
  sendWs({ type: 'playing', on: false });
}

function playPcm(d) {
  if (!voiceActive || !audioCtx || audioCtx.state !== 'running') return;
  const b = atob(d.data);
  const len = b.length >> 1;
  const rate = Number(/rate=(\d+)/.exec(d.mime)?.[1]) || 24000;
  if (!len) return;
  const buf = audioCtx.createBuffer(1, len, rate);
  const arr = buf.getChannelData(0);
  for (let i = 0; i < len; i++) {
    let v = b.charCodeAt(i * 2) | (b.charCodeAt(i * 2 + 1) << 8);
    if (v >= 32768) v -= 65536;
    arr[i] = v / 32768;
  }
  const src = audioCtx.createBufferSource();
  src.buffer = buf;
  src.connect(audioCtx.destination);
  nextPlay = Math.max(nextPlay, audioCtx.currentTime + 0.025);
  src.start(nextPlay);
  nextPlay += buf.duration;
  if (!audioSources.size) sendWs({ type: 'playing', on: true });
  audioSources.add(src);
  voiceAudioSeen = true;
  src.onended = () => {
    audioSources.delete(src);
    if (!audioSources.size) {
      sendWs({ type: 'playing', on: false });
      acknowledge();
    }
  };
}

async function connectLive(signal = callAbortController?.signal) {
  if (signal?.aborted) throw new DOMException('已中断连接', 'AbortError');
  if (connecting) return connecting;
  if (socket?.readyState === WebSocket.OPEN) return;
  connecting = (async () => {
    notifyRuntimeState();
    setStatus(`正在连接 ${MODEL_LABELS[selectedProvider]}…`);
    const boot = await apiJson('/local/live/share', {
      method: 'POST',
      body: JSON.stringify({ action: 'connect', provider: selectedProvider }),
      signal,
    });
    if (signal?.aborted) throw new DOMException('已中断连接', 'AbortError');
    if (boot.chat) renderChat(boot.chat);

    await new Promise((resolve, reject) => {
      if (signal?.aborted) {
        reject(new DOMException('已中断连接', 'AbortError'));
        return;
      }
      const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
      const ws = (socket = new WebSocket(`${proto}${location.host}/live/socket?ticket=${encodeURIComponent(boot.ticket)}`));
      let ready = false;
      let reason = '';
      let aborted = false;
      const timer = setTimeout(() => {
        reason = `${MODEL_LABELS[selectedProvider]} 连接超时`;
        ws.close();
      }, 45000);
      const onAbort = () => {
        aborted = true;
        reason = '已中断连接';
        clearTimeout(timer);
        if (socket === ws) socket = null;
        try { ws.close(); } catch {}
        reject(new DOMException('已中断连接', 'AbortError'));
      };
      signal?.addEventListener('abort', onAbort, { once: true });

      ws.onmessage = evt => {
        if (socket !== ws || aborted) return;
        const d = JSON.parse(evt.data);
        if (d.type === 'ready') {
          ready = true;
          clearTimeout(timer);
          signal?.removeEventListener('abort', onAbort);
          if (voiceActive) sendWs({ type: 'voice', on: true });
          setStatus(voiceActive ? `${MODEL_LABELS[selectedProvider]} 语音通话中` : `${MODEL_LABELS[selectedProvider]} 已连接`, true);
          resolve();
        } else if (d.type === 'user_delta') {
          let tmp = document.getElementById('user-stream');
          if (!tmp) {
            tmp = document.createElement('div');
            tmp.id = 'user-stream';
            tmp.className = 'bubble user';
            el('posts').append(tmp);
          }
          tmp.textContent = d.text;
          el('timeline').scrollTop = el('timeline').scrollHeight;
        } else if (d.type === 'user_text') {
          document.getElementById('user-stream')?.remove();
          const div = document.createElement('div');
          div.className = 'bubble user';
          div.textContent = d.text;
          el('posts').append(div);
          el('timeline').scrollTop = el('timeline').scrollHeight;
        } else if (d.type === 'delta') {
          const st = el('stream');
          st.hidden = false;
          st.dataset.model = MODEL_LABELS[selectedProvider];
          st.textContent += d.text;
          el('timeline').scrollTop = el('timeline').scrollHeight;
        } else if (d.type === 'audio') {
          playPcm(d);
        } else if (d.type === 'being_status') {
          if (ctxData) {
            ctxData.being_status = d.status;
            renderBeingStatusPill(d.status);
          }
        } else if (d.type === 'being_feed_updated') {
          loadContext();
        } else if (d.type === 'tool_event') {
          appendToolReceipt(d);
        } else if (d.type === 'interrupted') {
          stopAudio();
          el('stream').hidden = true;
          el('stream').textContent = '';
        } else if (d.type === 'turn') {
          el('stream').hidden = true;
          el('stream').textContent = '';
          const receipt = (!voiceActive || voiceAudioSeen) ? d.event : null;
          voiceAudioSeen = false;
          loadContext().then(() => {
            if (socket === ws && receipt) {
              pendingAck = receipt;
              acknowledge();
            }
          });
          setStatus(voiceActive ? `${MODEL_LABELS[selectedProvider]} 语音通话中` : `${MODEL_LABELS[selectedProvider]} 已连接`, true);
        } else if (d.type === 'reload_context') {
          reason = '已更新 Being 上下文，正在重连…';
          ws.close();
          loadContext();
        } else if (d.type === 'error') {
          reason = d.text;
          setStatus(reason, false);
        }
      };

      ws.onerror = () => { reason = reason || '实时连接失败'; };
      ws.onclose = () => {
        clearTimeout(timer);
        signal?.removeEventListener('abort', onAbort);
        if (aborted) return;
        if (socket !== ws) return;
        socket = null;
        stopAudio();
        el('stream').hidden = true;
        el('stream').textContent = '';
        setStatus(reason || '实时连接已断开', false);
        if (!ready) reject(new Error(reason || '连接失败'));
        if (voiceActive && !stoppingVoice) {
          setTimeout(() => {
            if (voiceActive && !socket && !stoppingVoice) connectLive().catch(e => setStatus(e.message, false));
          }, 1800);
        }
      };
    });
  })();
  try {
    return await connecting;
  } finally {
    connecting = null;
    notifyRuntimeState();
  }
}

function updateCallButtons() {
  const voiceBtn = el('btn-voice');
  const videoBtn = el('btn-video');
  if (!voiceActive) {
    voiceBtn.setAttribute('aria-pressed', 'false');
    voiceBtn.querySelector('.label').textContent = '语音通话';
    videoBtn.setAttribute('aria-pressed', 'false');
    videoBtn.querySelector('.label').textContent = '视频通话';
    return;
  }
  if (viduActive) {
    voiceBtn.setAttribute('aria-pressed', 'false');
    voiceBtn.querySelector('.label').textContent = '切纯语音';
    videoBtn.setAttribute('aria-pressed', 'true');
    videoBtn.querySelector('.label').textContent = '挂断视频';
  } else {
    voiceBtn.setAttribute('aria-pressed', 'true');
    voiceBtn.querySelector('.label').textContent = '挂断语音';
    videoBtn.setAttribute('aria-pressed', 'false');
    videoBtn.querySelector('.label').textContent = '切视频通话';
  }
}

async function endCall(opts = {}) {
  const interrupted = Boolean(opts && opts.interrupted);
  callEpoch += 1;
  callInFlight = false;
  if (callAbortController) {
    callAbortController.abort();
    callAbortController = null;
  }
  stoppingVoice = true;
  voiceActive = false;
  stopAudio();
  clearInterval(voiceTimerId);
  voiceTimerId = null;
  pcmNode?.disconnect();
  micSource?.disconnect();
  muteGain?.disconnect();
  for (const t of micStream?.getTracks() || []) t.stop();
  for (const t of viduLocalStream?.getTracks() || []) t.stop();
  viduLocalStream = null;
  if (audioCtx) await audioCtx.close().catch(() => {});
  audioCtx = micStream = pcmNode = micSource = muteGain = null;
  viduMicOn = true;
  el('btn-vidu-mic').textContent = '🎙️ 麦克风开';
  const prev = socket;
  socket = null;
  if (prev) {
    if (!interrupted && prev.readyState === WebSocket.OPEN) {
      try { prev.send(JSON.stringify({ type: 'voice', on: false })); } catch {}
      setTimeout(() => { try { prev.close(); } catch {} }, 60);
    } else {
      try { prev.close(); } catch {}
    }
  }
  if (viduActive || viduLiveId) {
    await detachViduLayer().catch(() => {});
  }

  document.getElementById('user-stream')?.remove();
  el('stream').hidden = true;
  el('stream').textContent = '';
  el('voice-banner').hidden = true;
  el('vidu-stage').hidden = true;
  if (interrupted) {
    el('btn-voice').disabled = false;
    el('btn-video').disabled = false;
  }
  updateCallButtons();
  stoppingVoice = false;
  notifyRuntimeState();
  setStatus(interrupted ? '已中断，回到空闲' : '通话已结束');
}

async function startCall(withVideo = false) {
  if (!navigator.mediaDevices?.getUserMedia) {
    throw new Error('当前浏览器无法访问麦克风');
  }
  const myEpoch = ++callEpoch;
  callInFlight = true;
  callAbortController = new AbortController();
  const signal = callAbortController.signal;
  notifyRuntimeState();

  const cleanupAttempt = async () => {
    pcmNode?.disconnect();
    micSource?.disconnect();
    muteGain?.disconnect();
    for (const t of micStream?.getTracks() || []) t.stop();
    if (audioCtx) await audioCtx.close().catch(() => {});
    audioCtx = micStream = pcmNode = micSource = muteGain = null;
  };
  const isStale = () => myEpoch !== callEpoch || signal.aborted;

  viduMicOn = true;
  el('btn-vidu-mic').textContent = '🎙️ 麦克风开';
  try {
    audioCtx = new AudioContext();
    await audioCtx.resume();
    if (isStale()) { await cleanupAttempt(); return; }
    await applyAudioSink(audioCtx);
    if (isStale()) { await cleanupAttempt(); return; }
    micStream = await navigator.mediaDevices.getUserMedia(getMicConstraints());
    if (isStale()) { await cleanupAttempt(); return; }
    await audioCtx.audioWorklet.addModule('/live-pcm.js');
    if (isStale()) { await cleanupAttempt(); return; }
    await connectLive(signal);
    if (isStale()) { await cleanupAttempt(); return; }
    voiceActive = true;
  } catch (err) {
    if (err?.name === 'AbortError' || isStale()) {
      await cleanupAttempt();
      return;
    }
    throw err;
  } finally {
    if (myEpoch === callEpoch) {
      callInFlight = false;
    }
    notifyRuntimeState();
  }

  micSource = audioCtx.createMediaStreamSource(micStream);
  pcmNode = new AudioWorkletNode(audioCtx, 'loom-pcm');
  muteGain = audioCtx.createGain();
  muteGain.gain.value = 0;

  pcmNode.port.onmessage = e => {
    if (!voiceActive || !viduMicOn || socket?.readyState !== WebSocket.OPEN || socket.bufferedAmount > 256000) return;
    const bytes = new Uint8Array(e.data.pcm);
    sendWs({ type: 'audio', data: btoa(String.fromCharCode(...bytes)), speaking: e.data.speaking });
  };

  sendWs({ type: 'voice', on: true });
  micSource.connect(pcmNode);
  pcmNode.connect(muteGain);
  muteGain.connect(audioCtx.destination);

  voiceStartAt = Date.now();
  el('voice-timer').textContent = '00:00';
  el('vidu-timer').textContent = '00:00';
  clearInterval(voiceTimerId);
  voiceTimerId = setInterval(() => {
    const t = fmtDuration(Date.now() - voiceStartAt);
    el('voice-timer').textContent = t;
    el('vidu-timer').textContent = t;
  }, 1000);
  if (isStale()) return;

  if (withVideo) {
    const cfg = await apiJson('/local/desktop/config');
    viduConfig = cfg;
    if (!cfg?.keys?.vidu?.configured || (!cfg.vidu.avatar_image && !cfg.vidu.has_local_avatar)) {
      openConfigModal('请先填写以 vda_ 开头的 Vidu API Key，再开启视频通话。');
    } else {
      try {
        await attachViduLayer(cfg);
        return;
      } catch (err) {
        setStatus(`Vidu 启动失败（已自动降级为纯语音）：${err.message}`, true);
      }
    }
  }
  el('vidu-stage').hidden = true;
  el('voice-banner').hidden = false;
  el('voice-banner-title').textContent = `${MODEL_LABELS[selectedProvider]} 纯语音通话中`;
  updateCallButtons();
  setStatus(`${MODEL_LABELS[selectedProvider]} 纯语音通话中`, true);
}

async function switchToVideo() {
  const cfg = await apiJson('/local/desktop/config');
  if (!cfg.keys.vidu.configured || (!cfg.vidu.avatar_image && !cfg.vidu.has_local_avatar)) {
    openConfigModal('请先填写以 vda_ 开头的 Vidu API Key，再开启数字人画面。');
    return;
  }
  await attachViduLayer(cfg);
}

el('btn-voice').onclick = async () => {
  const btn = el('btn-voice');
  btn.disabled = true;
  try {
    if (!voiceActive) {
      await startCall(false);
    } else if (viduActive) {
      // 视频通话中点「切纯语音」：停 Vidu 计费，不断语音
      await detachViduLayer();
    } else {
      await endCall();
    }
  } catch (err) {
    await endCall();
    setStatus(`语音通话启动失败：${err.message}`, false);
  } finally {
    btn.disabled = false;
  }
};

el('btn-video').onclick = async () => {
  const btn = el('btn-video');
  btn.disabled = true;
  try {
    if (!voiceActive) {
      await startCall(true);
    } else if (!viduActive) {
      // 纯语音通话中点「切视频通话」：无缝挂载 Vidu 画面
      await switchToVideo();
    } else {
      await endCall();
    }
  } catch (err) {
    if (!voiceActive) await endCall();
    setStatus(`视频通话启动失败：${err.message}`, false);
  } finally {
    btn.disabled = false;
  }
};

el('btn-voice-end').onclick = () => endCall();
el('btn-voice-to-vidu').onclick = () => el('btn-video').click();

el('provider-select').onchange = async () => {
  selectedProvider = el('provider-select').value;
  localStorage.setItem('loom-desktop-provider', selectedProvider);
  stopAudio();
  const prev = socket;
  socket = null;
  prev?.close();
  setStatus(`已切换模型：${MODEL_LABELS[selectedProvider]}`, false);
  if (voiceActive) {
    try {
      await connectLive();
      sendWs({ type: 'voice', on: true });
      if (viduActive && viduLiveId) {
        sendWs({ type: 'vidu_attach', live_id: viduLiveId });
        el('vidu-live-badge').textContent = `VIDU S3 · ${MODEL_LABELS[selectedProvider]}`;
        el('vidu-status-text').textContent = `${MODEL_LABELS[selectedProvider]} · Vidu 视频通话中`;
      } else {
        el('voice-banner-title').textContent = `${MODEL_LABELS[selectedProvider]} 纯语音通话中`;
      }
    } catch (err) { setStatus(err.message, false); }
  }
  loadContext();
};

el('composer').onsubmit = async e => {
  e.preventDefault();
  const q = el('question');
  const text = q.value.trim();
  if (!text) return;
  el('btn-send').disabled = true;
  if (voiceActive) stopAudio();

  q.value = '';
  const userDiv = document.createElement('div');
  userDiv.className = 'bubble user';
  userDiv.textContent = text;
  el('posts').append(userDiv);

  const st = el('stream');
  st.hidden = false;
  st.dataset.model = MODEL_LABELS.being;
  st.textContent = '';
  el('timeline').scrollTop = el('timeline').scrollHeight;
  setStatus('已直连发送给 Being，思考中…');

  if (chatAbortController) {
    chatAbortController.abort();
  }
  const ac = (chatAbortController = new AbortController());
  chatStreaming = true;
  notifyRuntimeState();

  try {
    const res = await fetch('/local/desktop/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: text }),
      signal: ac.signal,
    });
    if (!res.ok) {
      const errObj = await res.json().catch(() => ({}));
      throw new Error(errObj.error || `HTTP ${res.status}`);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    while (true) {
      if (ac.signal.aborted) throw new DOMException('已中断回复', 'AbortError');
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const blocks = buf.split('\n\n');
      buf = blocks.pop() || '';
      for (const blk of blocks) {
        let ev = 'message';
        let dataStr = '';
        for (const line of blk.split('\n')) {
          if (line.startsWith('event:')) ev = line.slice(6).trim();
          else if (line.startsWith('data:')) dataStr += line.slice(5).trim();
        }
        if (!dataStr) continue;
        let payload = {};
        try { payload = JSON.parse(dataStr); } catch { continue; }
        if (ev === 'delta' && payload.text) {
          st.textContent += payload.text;
          el('timeline').scrollTop = el('timeline').scrollHeight;
        } else if (ev === 'status' && payload.text) {
          setStatus(payload.text);
        } else if (ev === 'error' && payload.error) {
          throw new Error(payload.error);
        }
      }
    }
    st.hidden = true;
    st.textContent = '';
    await loadContext();
    setStatus('Being 回复完成');
  } catch (err) {
    st.hidden = true;
    st.textContent = '';
    if (err?.name === 'AbortError') {
      setStatus('已中断当前回复');
    } else {
      setStatus(`发送失败：${err.message}`);
    }
  } finally {
    if (chatAbortController === ac) chatAbortController = null;
    chatStreaming = false;
    el('btn-send').disabled = false;
    notifyRuntimeState();
  }
};

el('question').onkeydown = e => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    el('composer').requestSubmit();
  }
};

// ==================== 3. Vidu S3 实时数字人视频通话 ====================

function viduLog(line) {
  const pre = el('vidu-log');
  const ts = new Date().toTimeString().slice(0, 8);
  pre.textContent += `[${ts}] ${line}\n`;
  pre.scrollTop = pre.scrollHeight;
}

function sendViduSignal(type, payload = {}) {
  if (!viduWs || viduWs.readyState !== WebSocket.OPEN) return;
  viduSeq += 1;
  const frame = { type, live_id: String(viduLiveId), seq_id: viduSeq, payload };
  viduWs.send(JSON.stringify(frame));
  viduLog(`→ WS type=${type} ${JSON.stringify(payload)}`);
}

async function startLocalMedia(withVideo = false) {
  if (!navigator.mediaDevices?.getUserMedia) return;
  try {
    viduLocalStream = await navigator.mediaDevices.getUserMedia({
      video: withVideo ? { width: { ideal: 640 }, height: { ideal: 360 } } : false,
      audio: true,
    });
    if (withVideo) {
      el('vidu-local-video').srcObject = viduLocalStream;
      el('vidu-local-pip').hidden = false;
    } else {
      el('vidu-local-video').srcObject = null;
      el('vidu-local-pip').hidden = true;
    }
  } catch (err) {
    viduLog(`本地媒体初始化失败: ${err.message}`);
  }
}

async function joinViduAliRtc(rtc, subscribeOnly = true) {
  const AliRtcEngine = window.AliRtcEngine;
  if (!AliRtcEngine) {
    viduLog('警告：未能加载 AliRtcEngine Web SDK（请检查外网访问 g.alicdn.com）。');
    el('vidu-placeholder-text').textContent = '驱动通道已连接（AliRTC SDK 未加载，请检查网络）';
    return;
  }

  viduRtc = AliRtcEngine.getInstance();
  const remoteVideo = el('vidu-remote-video');
  remoteVideo.muted = false;
  remoteVideo.onplaying = () => {
    el('vidu-placeholder').hidden = true;
    viduLog(`远端数字人视频已开始播放 (${remoteVideo.videoWidth}x${remoteVideo.videoHeight})`);
    syncVirtualCamWindow();
  };
  const attachRemote = userId => {
    try {
      viduRtc.setRemoteViewConfig(remoteVideo, userId, 1);
      remoteVideo.play().catch(() => {});
      viduLog(`已绑定远端数字人视频轨: ${userId}`);
    } catch (err) {
      viduLog(`绑定远端画面异常: ${err.message}`);
    }
  };
  viduRtc.on('remoteUserOnLineNotify', userId => {
    viduLog(`RTC 远端数字人上线: ${userId}`);
    attachRemote(userId);
  });
  viduRtc.on('videoSubscribeStateChanged', (userId, oldState, newState) => {
    viduLog(`RTC 视频订阅状态变更: user=${userId} ${oldState} -> ${newState}`);
    if (newState === 2 || newState === 3 || newState === 'SUBSCRIBED') {
      attachRemote(userId);
    }
  });
  viduRtc.on('audioSubscribeStateChanged', (userId, oldState, newState) => {
    viduLog(`RTC 音频订阅状态变更: user=${userId} ${oldState} -> ${newState}`);
    if (newState === 2 || newState === 3 || newState === 'SUBSCRIBED') {
      remoteVideo.play().catch(() => {});
    }
  });
  viduRtc.on('bye', code => {
    viduLog(`RTC 断开: code=${code}`);
  });

  viduLog(`加入 AliRTC 频道: user_id=${rtc.user_id || ''} channel=${rtc.channel_id || '(token内含)'}`);
  if (rtc.timestamp && rtc.nonce && rtc.channel_id && rtc.app_id) {
    await viduRtc.joinChannel({
      appId: rtc.app_id,
      channelId: rtc.channel_id,
      userId: rtc.user_id,
      token: rtc.token,
      nonce: rtc.nonce,
      timestamp: rtc.timestamp,
      gslb: rtc.gslb || ['https://rgslb.rtc.aliyuncs.com'],
    }, rtc.user_id || 'loom-desktop');
  } else {
    // Vidu 返回的是 AliRTC 单参数 Base64 Token，直接传 (token, userName)
    await viduRtc.joinChannel(rtc.token, rtc.user_id || 'loom-desktop');
  }

  if (!subscribeOnly) {
    if (typeof viduRtc.publishLocalAudioStream === 'function') await viduRtc.publishLocalAudioStream(true);
    if (typeof viduRtc.publishLocalVideoStream === 'function') await viduRtc.publishLocalVideoStream(false);
  }
  viduLog('已加入 Vidu 托管 AliRTC 房间（纯拉流观看数字人，麦克风由 Loom 语音模型直连处理）');
  el('vidu-placeholder-text').textContent = '已加入视频房间，等待数字人画面…';
}

async function attachViduLayer(cfg) {
  viduActive = true;
  viduSeq = 0;
  el('vidu-live-badge').textContent = `VIDU S3 · ${MODEL_LABELS[selectedProvider]}`;
  el('vidu-local-pip').hidden = true;
  el('vidu-log').textContent = '';
  el('voice-banner').hidden = true;
  el('vidu-stage').hidden = false;
  el('vidu-placeholder').hidden = false;
  el('vidu-avatar-preview').src = cfg.vidu.avatar_image || '/local/vidu/avatar';
  el('vidu-avatar-preview').hidden = false;
  el('vidu-placeholder-text').textContent = `正在启动 ${MODEL_LABELS[selectedProvider]} + Vidu S3 数字人画面…`;
  el('vidu-status-text').textContent = '正在连接 Vidu S3 数字人…';
  updateCallButtons();

  try {
    viduLog(`POST /local/vidu/component/session (model=${cfg.vidu.model}, voice_brain=${MODEL_LABELS[selectedProvider]})`);
    const session = await apiJson('/local/vidu/component/session', {
      method: 'POST',
      body: JSON.stringify({ resolution: '720p' }),
    });
    viduLiveId = session.live_id || session.live?.id || '';
    el('vidu-persona-preview').textContent =
      `对话大脑：${MODEL_LABELS[selectedProvider]}（完整 Epoch 上下文 + 全场景监控）\n` +
      `渲染引擎：Vidu S3 Component (24kHz PCM 裸流驱动)\n` +
      `会话 ID：${viduLiveId}`;
    viduLog(`Vidu 组件版会话与 PCM 驱动通道就绪: live_id=${viduLiveId}`);

    stopAudio();
    await applyAudioSink(el('vidu-remote-video'));
    sendWs({ type: 'vidu_attach', live_id: viduLiveId });

    const rtcInfo = session.rtc || session.managed_rtc || session.rtc_info;
    if (rtcInfo) {
      await joinViduAliRtc(rtcInfo, true);
    } else {
      viduLog('响应中未包含 rtc/managed_rtc 字段: ' + JSON.stringify(session));
    }

    el('vidu-status-text').textContent = `${MODEL_LABELS[selectedProvider]} · Vidu 视频通话中`;
    setStatus(`视频通话中（${MODEL_LABELS[selectedProvider]} 驱动 Vidu S3）`, true);
  } catch (err) {
    viduLog(`错误: ${err.message}`);
    await detachViduLayer();
    throw err;
  }
}

async function detachViduLayer() {
  viduActive = false;
  sendWs({ type: 'vidu_detach' });
  if (viduLiveId) {
    await apiJson('/local/vidu/component/stop', {
      method: 'POST',
      body: JSON.stringify({ live_id: viduLiveId }),
    }).catch(() => {});
    viduLiveId = '';
  }
  try { viduWs?.close(); } catch {}
  viduWs = null;
  if (viduRtc) {
    try { await viduRtc.leaveChannel(); } catch {}
    viduRtc = null;
  }
  el('vidu-remote-video').srcObject = null;
  el('vidu-stage').hidden = true;
  syncVirtualCamWindow();
  if (voiceActive) {
    el('voice-banner').hidden = false;
    el('voice-banner-title').textContent = `${MODEL_LABELS[selectedProvider]} 纯语音通话中`;
    setStatus(`已关闭数字人画面，无缝切换为 ${MODEL_LABELS[selectedProvider]} 纯语音通话`, true);
  }
  updateCallButtons();
}

el('btn-vidu-hangup').onclick = endCall;
el('btn-vidu-hangup-top').onclick = endCall;
el('btn-vidu-cam').onclick = () => el('btn-voice').click();
el('btn-vidu-log-toggle').onclick = () => {
  el('vidu-log-drawer').hidden = !el('vidu-log-drawer').hidden;
};
el('btn-vidu-interrupt').onclick = () => {
  stopAudio();
  sendWs({ type: 'text', text: '' });
};
el('btn-vidu-send-text').onclick = async () => {
  const input = el('vidu-text-input');
  const txt = input.value.trim();
  if (!txt) return;
  await connectLive();
  sendWs({ type: 'text', text: txt });
  const div = document.createElement('div');
  div.className = 'bubble user';
  div.textContent = txt;
  el('posts').append(div);
  el('timeline').scrollTop = el('timeline').scrollHeight;
  input.value = '';
};
el('vidu-text-input').onkeydown = e => {
  if (e.key === 'Enter') { e.preventDefault(); el('btn-vidu-send-text').click(); }
};
el('btn-vidu-mic').onclick = async () => {
  viduMicOn = !viduMicOn;
  for (const t of micStream?.getAudioTracks() || []) t.enabled = viduMicOn;
  el('btn-vidu-mic').textContent = viduMicOn ? '🎙️ 麦克风开' : '🔇 麦克风关';
};

// ==================== 3.5 纯净数字人画布（供 OBS 虚拟摄像头采集） ====================

let vcamWin = null;

function syncVirtualCamWindow() {
  if (!vcamWin || vcamWin.closed) return;
  const doc = vcamWin.document;
  const v = doc.getElementById('vcam-video');
  const img = doc.getElementById('vcam-avatar');
  if (!v || !img) return;

  const srcVideo = el('vidu-remote-video');
  const liveStream = srcVideo?.srcObject || (viduActive && typeof srcVideo?.captureStream === 'function' ? srcVideo.captureStream() : null);
  if (viduActive && liveStream) {
    if (v.srcObject !== liveStream) v.srcObject = liveStream;
    v.play().catch(() => {});
    v.style.display = 'block';
    img.style.display = 'none';
  } else {
    v.srcObject = null;
    v.style.display = 'none';
    img.style.display = 'block';
  }
}

function openVirtualCamWindow() {
  if (vcamWin && !vcamWin.closed) {
    vcamWin.focus();
    syncVirtualCamWindow();
    return;
  }
  vcamWin = window.open('', 'loom-virtual-camera', 'width=960,height=540,menubar=no,toolbar=no,location=no,status=no');
  if (!vcamWin) {
    setStatus('浏览器拦截了弹窗，请允许本页弹出窗口后再点「虚拟摄像头画布」', false);
    return;
  }
  const avatarUrl = `${location.origin}/local/vidu/avatar?t=${Date.now()}`;
  vcamWin.document.open();
  vcamWin.document.write(`<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Loom Virtual Camera</title>
<style>
  html, body { margin: 0; padding: 0; width: 100%; height: 100%; background: #000; overflow: hidden; }
  img, video { position: fixed; inset: 0; width: 100vw; height: 100vh; object-fit: cover; }
  video { display: none; }
</style></head><body>
  <img id="vcam-avatar" src="${avatarUrl}" alt="Epoch Avatar" />
  <video id="vcam-video" autoplay muted playsinline></video>
</body></html>`);
  vcamWin.document.close();
  setTimeout(syncVirtualCamWindow, 120);
}

el('btn-vcam-window').onclick = openVirtualCamWindow;

// ==================== 4. 配置与密钥弹窗 ====================

async function openConfigModal(notice = '') {
  el('cfg-msg').textContent = notice;
  try {
    const cfg = await apiJson('/local/desktop/config');
    viduConfig = cfg;
    const grid = el('keys-status-grid');
    grid.replaceChildren();
    const labels = {
      gemini: 'Gemini Key',
      aliyun: 'Aliyun / Qwen Key',
      boson: 'Boson Higgs Key',
      grok: 'Grok / xAI Key',
      openrouter: 'OpenRouter Key',
      livebridge: 'LiveBridge Key',
      vidu: 'Vidu API Key',
      being_token: 'Being Token',
    };
    for (const [k, label] of Object.entries(labels)) {
      const info = cfg.keys[k];
      if (!info) continue;
      const div = document.createElement('div');
      div.className = 'key-chip';
      div.innerHTML = `<span>${label}</span><span class="${info.configured ? 'ok' : 'miss'}">${info.configured ? info.preview : '未配置'}</span>`;
      grid.append(div);
    }
    el('cfg-vidu-key').value = '';
    el('cfg-boson-key').value = '';
    el('cfg-grok-key').value = '';
    el('cfg-openrouter-key').value = '';
    el('cfg-being-token').value = '';
    el('cfg-boson-voice').value = cfg.boson?.voice || 'default';
    el('cfg-grok-voice').value = cfg.grok?.voice || 'Ara';
    el('cfg-cascade-provider').value = cfg.openrouter?.provider || 'dashscope';
    el('cfg-dashscope-model').value = cfg.openrouter?.dashscope_model || 'qwen4-35b-a3b';
    el('cfg-openrouter-model').value = cfg.openrouter?.model || 'qwen/qwen4-35b-a3b';
    el('cfg-vidu-host').value = cfg.vidu.host || 'https://api.vidu.cn';
    el('cfg-vidu-model').value = cfg.vidu.model || 'vidu-s3';
    el('cfg-vidu-image').value = cfg.vidu.avatar_image || '';
    el('cfg-vidu-voice').value = cfg.vidu.voice || '';
    await populateAudioDevices(false);
    const thumb = el('cfg-avatar-thumb');
    if (cfg.vidu.avatar_image) {
      thumb.src = cfg.vidu.avatar_image + (cfg.vidu.avatar_image.startsWith('/') ? `?t=${Date.now()}` : '');
      thumb.hidden = false;
    } else {
      thumb.hidden = true;
    }
  } catch (err) {
    el('cfg-msg').textContent = err.message;
  }
  el('config-dialog').showModal();
}

el('cfg-avatar-file').onchange = async e => {
  const file = e.target.files?.[0];
  if (!file) return;
  el('cfg-msg').textContent = '正在上传本地数字人照片…';
  const reader = new FileReader();
  reader.onload = async () => {
    try {
      const r = await apiJson('/local/vidu/avatar', {
        method: 'POST',
        body: JSON.stringify({ data_url: reader.result }),
      });
      el('cfg-vidu-image').value = '/local/vidu/avatar';
      el('cfg-avatar-thumb').src = r.url;
      el('cfg-avatar-thumb').hidden = false;
      el('cfg-msg').textContent = '本地数字人照片已保存（通话时将自动转 Base64 传给 Vidu）';
    } catch (err) {
      el('cfg-msg').textContent = `上传失败：${err.message}`;
    }
  };
  reader.readAsDataURL(file);
};

el('btn-config').onclick = () => openConfigModal();
el('btn-close-config').onclick = () => el('config-dialog').close();
el('btn-refresh-audio').onclick = () => populateAudioDevices(true);
el('cfg-audio-in').onchange = () => {
  selectedAudioIn = el('cfg-audio-in').value;
  localStorage.setItem('loom-audio-in', selectedAudioIn);
};
el('cfg-audio-out').onchange = () => {
  selectedAudioOut = el('cfg-audio-out').value;
  localStorage.setItem('loom-audio-out', selectedAudioOut);
  if (audioCtx) applyAudioSink(audioCtx);
  applyAudioSink(el('vidu-remote-video'));
};

el('config-form').onsubmit = async e => {
  e.preventDefault();
  el('btn-save-config').disabled = true;
  el('cfg-msg').textContent = '保存中…';
  try {
    await apiJson('/local/desktop/config', {
      method: 'POST',
      body: JSON.stringify({
        vidu_api_key: el('cfg-vidu-key').value.trim(),
        vidu_host: el('cfg-vidu-host').value,
        vidu_model: el('cfg-vidu-model').value.trim() || 'vidu-s3',
        vidu_avatar_image: el('cfg-vidu-image').value.trim(),
        vidu_voice: el('cfg-vidu-voice').value.trim(),
        boson_api_key: el('cfg-boson-key').value.trim(),
        boson_voice: el('cfg-boson-voice').value.trim(),
        grok_api_key: el('cfg-grok-key').value.trim(),
        grok_voice: el('cfg-grok-voice').value,
        cascade_llm_provider: el('cfg-cascade-provider').value,
        dashscope_model: el('cfg-dashscope-model').value.trim(),
        openrouter_api_key: el('cfg-openrouter-key').value.trim(),
        openrouter_model: el('cfg-openrouter-model').value.trim(),
        being_token: el('cfg-being-token').value.trim(),
      }),
    });
    el('cfg-msg').textContent = '配置已保存并立即生效';
    await openConfigModal('配置已保存并立即生效');
    await loadContext();
  } catch (err) {
    el('cfg-msg').textContent = `保存失败：${err.message}`;
  } finally {
    el('btn-save-config').disabled = false;
  }
};

// ==================== 初始化 ====================
loadContext().then(() => {
  setStatus(`就绪 · 当前模型 ${MODEL_LABELS[selectedProvider]}`, false);
});
setInterval(() => {
  if (!document.hidden && !viduActive) loadContext();
}, 8000);

window.__loomDesktopControl = {
  getState: () => ({
    voiceActive,
    viduActive,
    callInFlight: Boolean(callInFlight || connecting),
    chatStreaming,
  }),
  startVoice: () => {
    if (voiceActive || viduActive || callInFlight || connecting) {
      return { ok: false, reason: 'already-active' };
    }
    const btn = el('btn-voice');
    if (!btn) return { ok: false, error: 'missing-btn-voice' };
    btn.disabled = false;
    btn.click();
    return { ok: true, action: 'start' };
  },
  interruptAll: async () => {
    const hadChat = Boolean(chatAbortController || chatStreaming);
    const hadVoiceOrConnect = Boolean(voiceActive || viduActive || callInFlight || connecting);
    if (chatAbortController) {
      chatAbortController.abort();
      chatAbortController = null;
    }
    chatStreaming = false;
    el('stream').hidden = true;
    el('stream').textContent = '';
    document.getElementById('user-stream')?.remove();
    el('btn-send').disabled = false;
    el('btn-voice').disabled = false;
    el('btn-video').disabled = false;
    if (hadVoiceOrConnect) {
      await endCall({ interrupted: true });
    } else {
      callEpoch += 1;
      callInFlight = false;
      if (callAbortController) {
        callAbortController.abort();
        callAbortController = null;
      }
      stopAudio();
      notifyRuntimeState();
    }
    return { ok: true, hadChat, hadVoiceOrConnect };
  },
};

notifyRuntimeState();
