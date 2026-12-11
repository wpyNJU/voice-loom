'use strict';

const { contextBridge, ipcRenderer } = require('electron');

function onState(callback) {
  if (typeof callback !== 'function') {
    throw new TypeError('callback must be a function');
  }
  const handler = (_event, state) => callback(state);
  ipcRenderer.on('loom:state', handler);
  return () => ipcRenderer.removeListener('loom:state', handler);
}

function onHoverData(callback) {
  if (typeof callback !== 'function') {
    throw new TypeError('callback must be a function');
  }
  const handler = (_event, data) => callback(data);
  ipcRenderer.on('loom:hover-data', handler);
  return () => ipcRenderer.removeListener('loom:hover-data', handler);
}

contextBridge.exposeInMainWorld('loomDesktop', {
  isElectron: true,
  expand: () => ipcRenderer.invoke('loom:expand'),
  collapse: () => ipcRenderer.invoke('loom:collapse'),
  toggleVoice: () => ipcRenderer.invoke('loom:toggle-voice'),
  getStatus: () => ipcRenderer.invoke('loom:status'),
  reportActivity: (mode, duration = 1500) => ipcRenderer.send('loom:activity', { mode, duration }),
  onState,
  setHover: visible => ipcRenderer.send('loom:hover', { visible: Boolean(visible) }),
  getHoverData: () => ipcRenderer.invoke('loom:hover-data'),
  onHoverData,
  dragStart: () => ipcRenderer.send('loom:drag-start'),
  dragMove: () => ipcRenderer.send('loom:drag-move'),
  dragEnd: () => ipcRenderer.send('loom:drag-end'),
  openCapsuleMenu: () => ipcRenderer.send('loom:capsule-menu'),
});

if (window.location.protocol === 'http:' || window.location.protocol === 'https:') {
  let lastEmitAt = 0;
  let lastEmitMode = '';

  function emitActivity(mode, duration = 1500) {
    const now = Date.now();
    if (mode === lastEmitMode && now - lastEmitAt < 450) return;
    lastEmitMode = mode;
    lastEmitAt = now;
    ipcRenderer.send('loom:activity', { mode, duration });
  }

  function injectCollapseButton() {
    const controls = document.querySelector('.topbar-controls');
    if (!controls || document.getElementById('btn-loom-collapse')) return;

    const btn = document.createElement('button');
    btn.id = 'btn-loom-collapse';
    btn.className = 'btn btn-ghost';
    btn.type = 'button';
    btn.title = '收起到桌面悬浮胶囊 (Cmd/Ctrl+Shift+H)';

    const icon = document.createElement('span');
    icon.className = 'icon';
    icon.textContent = '🫧';

    const label = document.createElement('span');
    label.className = 'label';
    label.textContent = '收起悬浮';

    btn.append(icon, label);
    btn.addEventListener('click', () => {
      ipcRenderer.invoke('loom:collapse').catch(() => {});
    });
    controls.append(btn);
  }

  function setupActivityObservers() {
    const posts = document.getElementById('posts');
    const stream = document.getElementById('stream');
    const relayPill = document.getElementById('relay-pill');
    const composer = document.getElementById('composer');
    const question = document.getElementById('question');
    const viduInput = document.getElementById('vidu-text-input');
    const viduSend = document.getElementById('btn-vidu-send-text');

    let transcriptTimer = null;
    let lastTranscriptSig = '';

    function pushTranscript() {
      const userStreamEl = document.getElementById('user-stream');
      const userBubbles = posts ? posts.querySelectorAll('.bubble.user') : [];
      const aiBubbles = posts ? posts.querySelectorAll('.bubble.assistant') : [];
      const allBubbles = posts ? posts.querySelectorAll('.bubble.user, .bubble.assistant') : [];
      const lastBubble = allBubbles.length ? allBubbles[allBubbles.length - 1] : null;
      const userLive = Boolean(userStreamEl && userStreamEl.textContent.trim());
      const userText = userLive
        ? userStreamEl.textContent.trim()
        : (userBubbles.length ? userBubbles[userBubbles.length - 1].textContent.trim() : '');
      const assistantLive = Boolean(stream && !stream.hidden && stream.textContent.trim());
      const assistantText = assistantLive
        ? stream.textContent.trim()
        : (aiBubbles.length ? aiBubbles[aiBubbles.length - 1].textContent.trim() : '');
      let lastSpeaker = '';
      if (userLive && !assistantLive) {
        lastSpeaker = 'py';
      } else if (assistantLive && !userLive) {
        lastSpeaker = 'being';
      } else if (lastBubble) {
        lastSpeaker = lastBubble.classList.contains('user') ? 'py' : 'being';
      }
      const sig = `${userLive}|${userText.slice(-160)}|${assistantLive}|${assistantText.slice(-160)}|${lastSpeaker}`;
      if (sig === lastTranscriptSig) return;
      lastTranscriptSig = sig;
      ipcRenderer.send('loom:transcript', { userText, userLive, assistantText, assistantLive, lastSpeaker });
    }

    function scheduleTranscript() {
      if (transcriptTimer) return;
      transcriptTimer = setTimeout(() => {
        transcriptTimer = null;
        pushTranscript();
      }, 120);
    }

    if (composer) {
      composer.addEventListener('submit', () => emitActivity('speaking', 1200));
    }
    if (question) {
      question.addEventListener('input', () => {
        if (question.value.trim()) emitActivity('speaking', 1200);
      });
    }
    if (viduInput) {
      viduInput.addEventListener('input', () => {
        if (viduInput.value.trim()) emitActivity('speaking', 1200);
      });
    }
    if (viduSend) {
      viduSend.addEventListener('click', () => emitActivity('speaking', 1200));
    }

    if (posts) {
      const postsObserver = new MutationObserver(mutations => {
        scheduleTranscript();
        if (document.getElementById('user-stream')) {
          emitActivity('speaking', 1800);
          return;
        }
        for (const m of mutations) {
          for (const node of m.addedNodes) {
            if (!(node instanceof HTMLElement)) continue;
            if (node.id === 'user-stream' || node.classList.contains('user')) {
              emitActivity('speaking', 1400);
            }
          }
          if (m.type === 'characterData') {
            const parent = m.target.parentElement;
            if (parent && parent.id === 'user-stream') {
              emitActivity('speaking', 1800);
            }
          }
        }
      });
      postsObserver.observe(posts, { childList: true, subtree: true, characterData: true });
    }

    if (stream) {
      const streamObserver = new MutationObserver(() => {
        scheduleTranscript();
        if (!stream.hidden && stream.textContent.trim().length > 0) {
          emitActivity('replying', 2000);
        }
      });
      streamObserver.observe(stream, {
        attributes: true,
        attributeFilter: ['hidden'],
        childList: true,
        characterData: true,
        subtree: true,
      });
    }

    // Note: Being background status (#relay-pill) is tracked via real backend poll() -> mode:'background',
    // intentionally NOT emitting foreground 'replying' voice animation.

    const btnVoice = document.getElementById('btn-voice');
    const btnVideo = document.getElementById('btn-video');
    const btnSend = document.getElementById('btn-send');
    const voiceBanner = document.getElementById('voice-banner');
    const viduStage = document.getElementById('vidu-stage');
    const statusTextEl = document.getElementById('status-text');
    let runtimeDetail = { voiceActive: false, viduActive: false, callInFlight: false, chatStreaming: false };
    let lastVoiceSig = '';

    function syncVoiceState() {
      const active =
        Boolean(runtimeDetail.voiceActive) ||
        Boolean(runtimeDetail.viduActive) ||
        btnVoice?.getAttribute('aria-pressed') === 'true' ||
        btnVideo?.getAttribute('aria-pressed') === 'true' ||
        (voiceBanner ? !voiceBanner.hidden : false) ||
        (viduStage ? !viduStage.hidden : false);
      const statusText = (statusTextEl?.textContent || '').trim();
      const connecting =
        !active &&
        (Boolean(runtimeDetail.callInFlight) ||
          ((Boolean(btnVoice?.disabled) || Boolean(btnVideo?.disabled)) && /正在连接|正在启动/.test(statusText)));
      const chatActive =
        Boolean(runtimeDetail.chatStreaming) ||
        Boolean(btnSend?.disabled) ||
        Boolean(stream && !stream.hidden);
      const sig = `${active}|${connecting}|${chatActive}|${statusText}`;
      if (sig === lastVoiceSig) return;
      lastVoiceSig = sig;
      ipcRenderer.send('loom:voice-state', { active, connecting, chatActive, statusText });
    }

    window.addEventListener('loom:runtime-state', e => {
      if (e?.detail && typeof e.detail === 'object') {
        runtimeDetail = {
          voiceActive: Boolean(e.detail.voiceActive),
          viduActive: Boolean(e.detail.viduActive),
          callInFlight: Boolean(e.detail.callInFlight),
          chatStreaming: Boolean(e.detail.chatStreaming),
        };
      }
      syncVoiceState();
    });

    const voiceObserver = new MutationObserver(syncVoiceState);
    if (btnVoice) {
      voiceObserver.observe(btnVoice, { attributes: true, attributeFilter: ['aria-pressed', 'disabled'] });
    }
    if (btnVideo) {
      voiceObserver.observe(btnVideo, { attributes: true, attributeFilter: ['aria-pressed', 'disabled'] });
    }
    if (btnSend) {
      voiceObserver.observe(btnSend, { attributes: true, attributeFilter: ['disabled'] });
    }
    if (voiceBanner) {
      voiceObserver.observe(voiceBanner, { attributes: true, attributeFilter: ['hidden'] });
    }
    if (viduStage) {
      voiceObserver.observe(viduStage, { attributes: true, attributeFilter: ['hidden'] });
    }
    if (stream) {
      voiceObserver.observe(stream, { attributes: true, attributeFilter: ['hidden'] });
    }
    if (statusTextEl) {
      voiceObserver.observe(statusTextEl, { childList: true, characterData: true, subtree: true });
    }
    syncVoiceState();
    pushTranscript();
  }

  function injectDesktopPolishStyles() {
    if (document.getElementById('loom-electron-polish')) return;
    const style = document.createElement('style');
    style.id = 'loom-electron-polish';
    style.textContent = `
      .topbar {
        min-height: 54px;
        padding: 10px 16px 10px 84px !important;
        background: rgba(15, 22, 33, 0.94) !important;
        border-bottom: 1px solid rgba(130, 175, 225, 0.16) !important;
        -webkit-app-region: drag;
      }
      .topbar-controls {
        gap: 8px !important;
        flex-wrap: wrap;
      }
      .topbar button,
      .topbar select,
      .topbar input,
      .topbar label,
      .topbar a {
        -webkit-app-region: no-drag;
      }
      .topbar .btn,
      .topbar .model-picker {
        border-radius: 10px !important;
      }
      .sidebar {
        border-right: 1px solid rgba(130, 175, 225, 0.14) !important;
      }
      .timeline, .sidebar-body {
        scrollbar-width: thin;
        scrollbar-color: rgba(142, 165, 188, 0.25) transparent;
      }
      .timeline::-webkit-scrollbar,
      .sidebar-body::-webkit-scrollbar {
        width: 6px;
        height: 6px;
      }
      .timeline::-webkit-scrollbar-thumb,
      .sidebar-body::-webkit-scrollbar-thumb {
        background: rgba(142, 165, 188, 0.24);
        border-radius: 999px;
      }
    `;
    (document.head || document.documentElement).append(style);
  }

  window.addEventListener('DOMContentLoaded', () => {
    injectDesktopPolishStyles();
    injectCollapseButton();
    setupActivityObservers();
  });
}
