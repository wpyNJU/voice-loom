'use strict';

const { app, BrowserWindow, ipcMain, Menu, screen, session, dialog, systemPreferences } = require('electron');
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const {
  normalizeStatus,
  visibleStatus,
  formatBeingHoverState,
  buildHoverSubtitle,
  fitPosition,
  fitExpandedBounds,
} = require('./state');

// Allow Web Audio playback in background conversation window when triggered from floating capsule.
app.commandLine.appendSwitch('autoplay-policy', 'no-user-gesture-required');

function resolveRoot() {
  if (!app.isPackaged) return path.resolve(__dirname, '..');
  const locFile = path.join(process.resourcesPath, 'backend-location.json');
  try {
    const parsed = JSON.parse(fs.readFileSync(locFile, 'utf8'));
    if (parsed?.root && fs.existsSync(parsed.root)) return parsed.root;
  } catch {}
  return path.resolve(process.resourcesPath, '../../../..');
}

const root = resolveRoot();
// Keep runtime files local to this project; credentials are never bundled.
app.setPath('userData', path.join(root, 'state', 'electron'));

const port = Number(process.env.LOOM_DESKTOP_PORT || 8783);
if (!Number.isInteger(port) || port < 1 || port > 65535) {
  throw new Error('Invalid LOOM_DESKTOP_PORT');
}
const origin = `http://127.0.0.1:${port}`;
const positionFile = path.join(app.getPath('userData'), 'position.json');

const CAPSULE_WIDTH = 180;
const CAPSULE_HEIGHT = 80;
const CAPSULE_PAD = 14;
const HOVER_WIDTH = 344;
const HOVER_HEIGHT = 172;
const HOVER_PAD = 14;

let capsule;
let hoverCard;
let conversation;
let child;
let quitting = false;
let pollTimer;
let stateTimer;
let moveTimer;
let hoverHideTimer;
let backend = { mode: 'offline', label: '正在连接' };
let backendOnline = false;
let beingRawStatus = {};
let lastBeingSubtitle = '';
let local = null;
let voiceState = { active: false, connecting: false, chatActive: false, statusText: '' };
let transcript = { userText: '', userLive: false, assistantText: '', assistantLive: false, lastSpeaker: '' };
let pyUpdatedAt = 0;
let beingUpdatedAt = 0;
let lastSpeaker = '';
let actionEpoch = 0;
let interruptPromise = null;
let lastInterruptLog = null;
let beingName = '';
let lastNameFetchAt = 0;
let lastState = '';
let lastHoverPayload = '';
let starting = null;
let dragOrigin = null;
const selfTest = process.argv.includes('--loom-self-test');

function trusted(url) {
  try {
    return new URL(url).origin === origin;
  } catch {
    return false;
  }
}

function senderIs(event, win) {
  return (
    !!win &&
    !win.isDestroyed() &&
    event.sender === win.webContents &&
    event.senderFrame === win.webContents.mainFrame
  );
}

function getDisplays() {
  return [screen.getPrimaryDisplay(), ...screen.getAllDisplays()];
}

function isForegroundOperationActive() {
  return Boolean(
    interruptPromise ||
      voiceState.active ||
      voiceState.connecting ||
      voiceState.chatActive ||
      (local?.until > Date.now() && ['speaking', 'replying'].includes(local.mode))
  );
}

function currentCapsuleState() {
  const name = beingName || 'Loom';
  const base = visibleStatus(backend, local);
  // 1. 前台语音/文字回复中（醒目音频波形）
  if (local?.until > Date.now() && local.mode === 'replying') {
    return { mode: 'replying', label: '说话中', name };
  }
  if (voiceState.chatActive) {
    return { mode: 'replying', label: '说话中', name };
  }
  // 2. 听用户说话中（翡翠声波环）
  if (local?.until > Date.now() && local.mode === 'speaking') {
    return { mode: 'speaking', label: '正在聆听', name };
  }
  if (voiceState.active) {
    return { mode: 'speaking', label: '正在聆听', name };
  }
  // 3. 后台执行中 / 静默接通（低调微光弧，不跳波形）
  if (voiceState.connecting) {
    return { mode: 'background', label: '正在接通…', name };
  }
  if (base.mode === 'background') {
    return { ...base, name };
  }
  // 4. 无状态（idle）或离线
  return { ...base, name };
}

async function refreshBeingName(force = false) {
  const now = Date.now();
  if (!force && beingName && now - lastNameFetchAt < 30000) return;
  lastNameFetchAt = now;
  try {
    const res = await fetch(`${origin}/local/desktop/context`, {
      signal: AbortSignal.timeout(3000),
    });
    if (!res.ok) return;
    const data = await res.json();
    const resolved = String(data?.identity?.being_name || data?.persona?.name || '').trim();
    if (resolved && resolved !== beingName) {
      beingName = resolved;
      sendState();
    }
  } catch {}
}

function buildHoverData() {
  return {
    name: beingName || 'Loom',
    beingView: formatBeingHoverState(beingRawStatus, {
      online: backendOnline,
    }),
    subtitle: buildHoverSubtitle({
      online: backendOnline,
      beingStatus: beingRawStatus,
      lastBeingSubtitle,
      transcript,
      voice: voiceState,
      lastSpeaker,
      pyUpdatedAt,
      beingUpdatedAt,
    }),
    voice: voiceState,
  };
}

function sendHoverData(force = false) {
  if (!hoverCard || hoverCard.isDestroyed()) return;
  const payload = buildHoverData();
  const serialized = JSON.stringify(payload);
  if (!force && serialized === lastHoverPayload) return;
  lastHoverPayload = serialized;
  hoverCard.webContents.send('loom:hover-data', payload);
}

function sendState() {
  const value = currentCapsuleState();
  const serialized = JSON.stringify(value);
  if (serialized !== lastState) {
    lastState = serialized;
    for (const win of [capsule, conversation]) {
      if (win && !win.isDestroyed()) {
        win.webContents.send('loom:state', value);
      }
    }
  }
  sendHoverData();
}

async function healthy() {
  try {
    const res = await fetch(`${origin}/health`, { signal: AbortSignal.timeout(1500) });
    const body = await res.json();
    return res.ok && body.ok === true && body.mode === 'desktop';
  } catch {
    return false;
  }
}

async function ensureBackend() {
  if (await healthy()) return;

  const pythonBin = path.join(root, 'venv', 'bin', 'python');
  const serverScript = path.join(root, 'desktop_server.py');
  if (!fs.existsSync(pythonBin)) {
    throw new Error(`找不到 ${pythonBin}。此 App 使用本机 Loom 后端，请保留原项目与 venv。`);
  }
  if (!fs.existsSync(serverScript)) {
    throw new Error(`找不到 ${serverScript}。请确认 Loom Desktop 项目路径完整。`);
  }

  // Only terminate a process we started. Never stop an existing service on 8783.
  if (!child || child.exitCode !== null) {
    child = spawn(pythonBin, [serverScript], {
      cwd: root,
      env: { ...process.env, LOOM_DESKTOP_PORT: String(port) },
      stdio: 'ignore',
    });
    child.on('error', () => {
      backend = { mode: 'offline', label: '启动失败' };
      sendState();
    });
  }

  for (let i = 0; i < 120 && !quitting; i++) {
    if (await healthy()) return;
    if (child.exitCode !== null) {
      throw new Error(`后端启动退出（${child.exitCode}）；请检查端口 ${port} 或手动运行 start_desktop.sh。`);
    }
    await new Promise(r => setTimeout(r, 500));
  }
  throw new Error('等待后端启动超时，请检查本机后端配置。');
}

async function poll() {
  clearTimeout(pollTimer);
  try {
    const res = await fetch(`${origin}/local/desktop/feed?scene=__loom_capsule_status__`, {
      signal: AbortSignal.timeout(3000),
    });
    if (!res.ok) throw new Error('status unavailable');
    const data = await res.json();
    if (typeof data.status?.active !== 'boolean') throw new Error('invalid status');
    backendOnline = true;
    beingRawStatus = data.status;
    if (data.status.active && typeof data.status.partial_text === 'string' && data.status.partial_text.trim()) {
      const nextPartial = data.status.partial_text.trim();
      if (nextPartial !== lastBeingSubtitle) {
        beingUpdatedAt = Date.now();
        lastSpeaker = 'being';
      }
      lastBeingSubtitle = nextPartial;
    }
    backend = normalizeStatus(data.status);
    refreshBeingName(false);
  } catch {
    backendOnline = false;
    beingRawStatus = {};
    backend = normalizeStatus(null, false);
  }
  sendState();
  if (!quitting) {
    pollTimer = setTimeout(poll, 800);
  }
}

function savePosition() {
  if (!capsule || capsule.isDestroyed()) return;
  const { x, y } = capsule.getBounds();
  fs.mkdirSync(path.dirname(positionFile), { recursive: true });
  fs.writeFileSync(positionFile, JSON.stringify({ x: Math.round(x), y: Math.round(y) }));
}

function resetCapsulePosition() {
  if (!capsule || capsule.isDestroyed()) return;
  const next = fitPosition(null, getDisplays(), CAPSULE_WIDTH, CAPSULE_HEIGHT);
  capsule.setBounds({ x: next.x, y: next.y, width: CAPSULE_WIDTH, height: CAPSULE_HEIGHT });
  savePosition();
}

function secureWindow(win) {
  win.webContents.on('will-navigate', (event, url) => {
    if (!trusted(url)) event.preventDefault();
  });
  win.webContents.setWindowOpenHandler(({ url }) => {
    // Preserve the existing virtual-camera popup, without Node or preload privileges.
    if (url !== 'about:blank' && !trusted(url)) return { action: 'deny' };
    return {
      action: 'allow',
      overrideBrowserWindowOptions: {
        webPreferences: {
          nodeIntegration: false,
          contextIsolation: true,
          sandbox: true,
          preload: undefined,
        },
      },
    };
  });
  win.webContents.on('did-create-window', secureWindow);
}

function collapse() {
  if (quitting) return;
  if (conversation && !conversation.isDestroyed()) {
    conversation.hide();
  }
  if (capsule && !capsule.isDestroyed()) {
    capsule.showInactive();
  }
}

function interruptActiveOperations({ stopBackendBeing = false } = {}) {
  if (interruptPromise) {
    return interruptPromise;
  }
  const shouldStopBackend = Boolean(stopBackendBeing || voiceState.chatActive);
  interruptPromise = (async () => {
    actionEpoch += 1;
    local = null;
    voiceState = { active: false, connecting: false, chatActive: false, statusText: '' };
    sendState();

    const rendererStopPromise =
      conversation && !conversation.isDestroyed()
        ? conversation.webContents
            .executeJavaScript(
              `window.__loomDesktopControl ? window.__loomDesktopControl.interruptAll() : Promise.resolve({ ok: false, missing: true })`,
              true
            )
            .catch(err => ({ ok: false, error: String(err?.message || err) }))
        : Promise.resolve({ ok: true, noWindow: true });

    const backendStopPromise = shouldStopBackend
      ? (async () => {
          try {
            const res = await fetch(`${origin}/local/desktop/stop`, {
              method: 'POST',
              signal: AbortSignal.timeout(8000),
            });
            const data = await res.json().catch(() => ({}));
            return {
              httpStatus: res.status,
              ok: res.ok && data?.ok !== false,
              stopped: Boolean(data?.stopped),
              localCancelled: Number(data?.local_cancelled || 0),
              localStillRunning: Number(data?.local_still_running || 0),
              upstreamStopped: Boolean(data?.upstream_stopped),
              upstreamStatus: data?.upstream_status ?? null,
              upstreamProbe: data?.upstream_probe || '',
              error: data?.error ? String(data.error) : res.ok ? '' : `HTTP ${res.status}`,
            };
          } catch (err) {
            return {
              httpStatus: null,
              ok: false,
              stopped: false,
              localCancelled: 0,
              localStillRunning: 0,
              upstreamStopped: false,
              upstreamStatus: null,
              upstreamProbe: 'error',
              error: String(err?.message || err),
            };
          }
        })()
      : Promise.resolve({
          httpStatus: null,
          ok: true,
          stopped: false,
          localCancelled: 0,
          localStillRunning: 0,
          upstreamStopped: false,
          upstreamStatus: null,
          upstreamProbe: 'preserved',
          error: '',
        });

    const [rendererRes, backendRes] = await Promise.all([rendererStopPromise, backendStopPromise]);
    lastInterruptLog = {
      at: new Date().toISOString(),
      ok: Boolean(backendRes.ok),
      stopped: Boolean(backendRes.stopped),
      localCancelled: backendRes.localCancelled,
      localStillRunning: backendRes.localStillRunning,
      upstreamStopped: backendRes.upstreamStopped,
      upstreamStatus: backendRes.upstreamStatus,
      upstreamProbe: backendRes.upstreamProbe,
      rendererOk: Boolean(rendererRes?.ok),
      preservedBackgroundBeing: !shouldStopBackend,
      error: backendRes.error || '',
    };
    await poll();
    return {
      ok: Boolean(backendRes.ok),
      action: 'interrupt',
      interrupt: lastInterruptLog,
    };
  })().finally(() => {
    interruptPromise = null;
  });
  return interruptPromise;
}

async function toggleVoice() {
  if (isForegroundOperationActive()) {
    return interruptActiveOperations({ stopBackendBeing: false });
  }
  const myEpoch = ++actionEpoch;
  try {
    if (!conversation || conversation.isDestroyed()) {
      await start();
      if (myEpoch !== actionEpoch || !conversation || conversation.isDestroyed()) {
        return { ok: false, aborted: true };
      }
    }
    if (process.platform === 'darwin') {
      const granted = await systemPreferences.askForMediaAccess('microphone').catch(() => true);
      if (myEpoch !== actionEpoch) {
        return { ok: false, aborted: true };
      }
      if (!granted) {
        if (!selfTest) {
          dialog.showErrorBox('需要麦克风权限', '请在「系统设置 → 隐私与安全性 → 麦克风」中允许 Loom Desktop 使用麦克风。');
        }
        return { ok: false, error: 'microphone-denied' };
      }
    }
    if (myEpoch !== actionEpoch) {
      return { ok: false, aborted: true };
    }
    voiceState.connecting = true;
    sendState();

    const result = await conversation.webContents.executeJavaScript(
      `(() => {
        if (window.__loomDesktopControl && typeof window.__loomDesktopControl.startVoice === 'function') {
          return window.__loomDesktopControl.startVoice();
        }
        const btn = document.getElementById('btn-voice');
        if (!btn) return { ok: false, error: 'missing-btn-voice' };
        if (btn.disabled) return { ok: false, error: 'btn-voice-disabled' };
        btn.click();
        return { ok: true, action: 'start' };
      })()`,
      true
    );
    if (myEpoch !== actionEpoch) {
      await interruptActiveOperations();
      return { ok: false, aborted: true };
    }
    if (!result?.ok) {
      voiceState.connecting = false;
      sendState();
    }
    return result;
  } catch (error) {
    if (myEpoch === actionEpoch) {
      voiceState.connecting = false;
      sendState();
      if (!selfTest) {
        dialog.showErrorBox('语音通话启动失败', error.message);
      }
    }
    return { ok: false, error: error.message };
  }
}

function hideHoverCard() {
  clearTimeout(hoverHideTimer);
  if (hoverCard && !hoverCard.isDestroyed() && hoverCard.isVisible()) {
    hoverCard.hide();
  }
}

function showHoverCard() {
  clearTimeout(hoverHideTimer);
  if (quitting || dragOrigin || !capsule || capsule.isDestroyed() || !capsule.isVisible()) return;
  if (!hoverCard || hoverCard.isDestroyed()) return;
  const cBounds = capsule.getBounds();
  const display = screen.getDisplayMatching(cBounds) || screen.getPrimaryDisplay();
  const area = display.workArea;
  const visualGap = 8;
  // Align card horizontally to capsule center, clamped inside workArea with generous edge margin.
  let x = Math.round(cBounds.x + cBounds.width / 2 - HOVER_WIDTH / 2);
  x = Math.max(area.x + 8, Math.min(x, area.x + area.width - HOVER_WIDTH - 8));
  // Compensate for transparent shadow padding on both windows so visual gap is exactly visualGap.
  let y = Math.round(cBounds.y + CAPSULE_PAD - visualGap - (HOVER_HEIGHT - HOVER_PAD));
  if (y + HOVER_PAD < area.y + 8) {
    y = Math.round(cBounds.y + cBounds.height - CAPSULE_PAD + visualGap - HOVER_PAD);
  }
  y = Math.max(area.y + 4, Math.min(y, area.y + area.height - HOVER_HEIGHT - 4));
  hoverCard.setBounds({ x, y, width: HOVER_WIDTH, height: HOVER_HEIGHT });
  sendHoverData(true);
  if (!hoverCard.isVisible()) {
    hoverCard.showInactive();
  }
}

function createHoverCard() {
  hoverCard = new BrowserWindow({
    title: 'Loom · 状态悬浮卡',
    width: HOVER_WIDTH,
    height: HOVER_HEIGHT,
    frame: false,
    transparent: true,
    resizable: false,
    maximizable: false,
    minimizable: false,
    fullscreenable: false,
    focusable: false,
    hasShadow: false,
    alwaysOnTop: true,
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      backgroundThrottling: false,
    },
  });
  hoverCard.setAlwaysOnTop(true, 'floating');
  hoverCard.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
  hoverCard.setIgnoreMouseEvents(true);
  hoverCard.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  hoverCard.webContents.on('will-navigate', event => event.preventDefault());
  hoverCard.on('close', event => {
    if (!quitting) event.preventDefault();
  });
  hoverCard.loadFile(path.join(__dirname, 'hover.html'));
}

async function expand() {
  try {
    hideHoverCard();
    if (!conversation || conversation.isDestroyed()) {
      await start();
      if (!conversation || conversation.isDestroyed()) return;
    }
    if (conversation.isMinimized()) conversation.restore();
    conversation.show();
    conversation.focus();
    if (capsule && !capsule.isDestroyed()) {
      capsule.hide();
    }
  } catch (error) {
    if (!selfTest) {
      dialog.showErrorBox('Loom Desktop 无法连接', error.message);
    }
    throw error;
  }
}

async function createConversation() {
  const area = screen.getPrimaryDisplay().workArea;
  const rect = fitExpandedBounds(area);
  const win = new BrowserWindow({
    title: 'Loom Desktop',
    x: rect.x,
    y: rect.y,
    width: rect.width,
    height: rect.height,
    minWidth: 880,
    minHeight: 580,
    show: false,
    frame: true,
    ...(process.platform === 'darwin'
      ? { titleBarStyle: 'hiddenInset', trafficLightPosition: { x: 16, y: 18 } }
      : {}),
    backgroundColor: '#0b1017',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      backgroundThrottling: false,
    },
  });
  conversation = win;
  secureWindow(win);
  win.on('minimize', () => {
    setImmediate(collapse);
  });
  win.on('close', event => {
    if (!quitting) {
      event.preventDefault();
      collapse();
    }
  });
  win.webContents.on('render-process-gone', () => {
    backend = { mode: 'offline', label: '请重新展开' };
    sendState();
    if (!win.isDestroyed()) win.destroy();
    if (conversation === win) conversation = null;
    collapse();
  });
  try {
    await win.loadURL(`${origin}/`);
  } catch (err) {
    if (!win.isDestroyed()) win.destroy();
    if (conversation === win) conversation = null;
    throw err;
  }
}

function start() {
  if (!starting) {
    starting = (async () => {
      await ensureBackend();
      await refreshBeingName(true);
      poll();
      if (!conversation || conversation.isDestroyed()) {
        await createConversation();
      }
    })().finally(() => {
      starting = null;
    });
  }
  return starting;
}

function createCapsule() {
  let saved;
  try {
    saved = JSON.parse(fs.readFileSync(positionFile, 'utf8'));
  } catch {}

  const pos = fitPosition(saved, getDisplays(), CAPSULE_WIDTH, CAPSULE_HEIGHT);
  capsule = new BrowserWindow({
    x: pos.x,
    y: pos.y,
    title: 'Loom · 悬浮胶囊',
    width: CAPSULE_WIDTH,
    height: CAPSULE_HEIGHT,
    frame: false,
    transparent: true,
    resizable: false,
    maximizable: false,
    minimizable: false,
    fullscreenable: false,
    hasShadow: false,
    alwaysOnTop: true,
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      backgroundThrottling: false,
    },
  });

  capsule.setAlwaysOnTop(true, 'floating');
  capsule.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
  capsule.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  capsule.webContents.on('will-navigate', event => event.preventDefault());
  capsule.once('ready-to-show', () => {
    capsule.showInactive();
    savePosition();
  });
  capsule.on('moved', () => {
    clearTimeout(moveTimer);
    moveTimer = setTimeout(savePosition, 200);
  });
  capsule.on('close', event => {
    if (!quitting) event.preventDefault();
  });
  screen.on('display-removed', () => {
    if (!capsule || capsule.isDestroyed()) return;
    const next = fitPosition(capsule.getBounds(), getDisplays(), CAPSULE_WIDTH, CAPSULE_HEIGHT);
    capsule.setBounds({ x: next.x, y: next.y, width: CAPSULE_WIDTH, height: CAPSULE_HEIGHT });
    savePosition();
  });
  capsule.loadFile(path.join(__dirname, 'capsule.html'));
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on('second-instance', () => {
    expand().catch(() => {});
  });
  app.on('activate', () => {
    if (capsule && !capsule.isDestroyed()) {
      expand().catch(() => {});
    }
  });
  app.on('before-quit', () => {
    quitting = true;
    clearTimeout(pollTimer);
    clearInterval(stateTimer);
    clearTimeout(moveTimer);
    clearTimeout(hoverHideTimer);
    hideHoverCard();
    savePosition();
    if (child && child.exitCode === null) {
      child.kill('SIGTERM');
    }
  });

  app.whenReady().then(async () => {
    session.defaultSession.setPermissionRequestHandler((contents, permission, callback, details) => {
      callback(
        trusted(contents.getURL()) &&
          trusted(details.requestingUrl || contents.getURL()) &&
          ['media', 'speaker-selection', 'fullscreen'].includes(permission)
      );
    });
    session.defaultSession.setPermissionCheckHandler(
      (contents, permission, requestingOrigin) =>
        !!contents &&
        trusted(contents.getURL()) &&
        trusted(requestingOrigin) &&
        ['media', 'speaker-selection', 'fullscreen'].includes(permission)
    );

    Menu.setApplicationMenu(
      Menu.buildFromTemplate([
        {
          label: 'Loom Desktop',
          submenu: [
            { label: '展开对话', accelerator: 'CommandOrControl+Shift+L', click: () => expand().catch(() => {}) },
            { label: '收起到悬浮胶囊', accelerator: 'CommandOrControl+Shift+H', click: collapse },
            { label: '重置胶囊位置', click: resetCapsulePosition },
            { type: 'separator' },
            { role: 'quit', label: '退出 Loom Desktop' },
          ],
        },
        { role: 'editMenu' },
        {
          label: '窗口',
          submenu: [{ role: 'reload' }, { role: 'toggleDevTools' }, { role: 'zoomIn' }, { role: 'zoomOut' }],
        },
      ])
    );

    ipcMain.handle('loom:expand', event => {
      if (senderIs(event, capsule)) return expand();
    });
    ipcMain.handle('loom:toggle-voice', event => {
      if (senderIs(event, capsule) || senderIs(event, conversation)) return toggleVoice();
    });
    ipcMain.handle('loom:collapse', event => {
      if (senderIs(event, conversation)) collapse();
    });
    ipcMain.handle('loom:status', event => {
      if (senderIs(event, capsule) || senderIs(event, conversation)) {
        return currentCapsuleState();
      }
    });
    ipcMain.on('loom:voice-state', (event, value) => {
      if (!senderIs(event, conversation) || !trusted(event.senderFrame.url)) return;
      voiceState = {
        active: Boolean(value?.active),
        connecting: Boolean(value?.connecting),
        chatActive: Boolean(value?.chatActive),
        statusText: String(value?.statusText || ''),
      };
      sendState();
    });
    ipcMain.on('loom:activity', (event, value) => {
      if (!senderIs(event, conversation) || !trusted(event.senderFrame.url)) return;
      if (!['idle', 'speaking', 'replying'].includes(value?.mode)) return;
      if (value.mode === 'idle') {
        local = null;
      } else {
        const duration = Math.max(0, Math.min(Number(value.duration) || 1500, 30000));
        local = { mode: value.mode, until: Date.now() + duration };
      }
      sendState();
    });
    ipcMain.handle('loom:hover-data', event => {
      if (senderIs(event, hoverCard) || senderIs(event, capsule)) {
        return buildHoverData();
      }
    });
    ipcMain.on('loom:hover', (event, value) => {
      if (!senderIs(event, capsule)) return;
      if (value?.visible) {
        showHoverCard();
      } else {
        clearTimeout(hoverHideTimer);
        hoverHideTimer = setTimeout(hideHoverCard, 120);
      }
    });
    ipcMain.on('loom:transcript', (event, value) => {
      if (!senderIs(event, conversation) || !trusted(event.senderFrame.url)) return;
      const next = {
        userText: String(value?.userText || '').slice(-400),
        userLive: Boolean(value?.userLive),
        assistantText: String(value?.assistantText || '').slice(-400),
        assistantLive: Boolean(value?.assistantLive),
        lastSpeaker: ['py', 'being'].includes(value?.lastSpeaker) ? value.lastSpeaker : '',
      };
      const now = Date.now();
      if (next.userLive || (next.userText && next.userText !== transcript.userText)) {
        pyUpdatedAt = now;
        if (next.userLive) lastSpeaker = 'py';
      }
      if (next.assistantLive || (next.assistantText && next.assistantText !== transcript.assistantText)) {
        beingUpdatedAt = now;
        if (next.assistantLive) lastSpeaker = 'being';
      }
      if (!next.userLive && !next.assistantLive && next.lastSpeaker) {
        if (next.lastSpeaker === 'py' && pyUpdatedAt >= beingUpdatedAt) {
          lastSpeaker = 'py';
        } else if (next.lastSpeaker === 'being' && beingUpdatedAt >= pyUpdatedAt) {
          lastSpeaker = 'being';
        }
      }
      transcript = next;
      sendHoverData();
    });
    ipcMain.on('loom:drag-start', event => {
      if (!senderIs(event, capsule)) return;
      hideHoverCard();
      dragOrigin = {
        cursor: screen.getCursorScreenPoint(),
        bounds: capsule.getBounds(),
      };
    });
    ipcMain.on('loom:drag-move', event => {
      if (!senderIs(event, capsule) || !dragOrigin) return;
      const cursor = screen.getCursorScreenPoint();
      const target = {
        x: dragOrigin.bounds.x + (cursor.x - dragOrigin.cursor.x),
        y: dragOrigin.bounds.y + (cursor.y - dragOrigin.cursor.y),
      };
      const next = fitPosition(target, getDisplays(), CAPSULE_WIDTH, CAPSULE_HEIGHT);
      capsule.setBounds({ x: next.x, y: next.y, width: CAPSULE_WIDTH, height: CAPSULE_HEIGHT });
    });
    ipcMain.on('loom:drag-end', event => {
      if (!senderIs(event, capsule)) return;
      dragOrigin = null;
      savePosition();
    });
    ipcMain.on('loom:capsule-menu', event => {
      if (!senderIs(event, capsule)) return;
      hideHoverCard();
      const ctxMenu = Menu.buildFromTemplate([
        {
          label: isForegroundOperationActive() ? '挂断当前通话 / 中断回复' : '开始语音通话',
          click: () => toggleVoice().catch(() => {}),
        },
        ...(beingRawStatus?.active
          ? [
              {
                label: '停止后台 Being 执行',
                click: () => interruptActiveOperations({ stopBackendBeing: true }).catch(() => {}),
              },
            ]
          : []),
        { label: '展开完整对话', click: () => expand().catch(() => {}) },
        { label: '恢复右下角位置', click: resetCapsulePosition },
        { type: 'separator' },
        { label: '退出 Loom Desktop', click: () => app.quit() },
      ]);
      ctxMenu.popup({ window: capsule });
    });

    createCapsule();
    createHoverCard();
    stateTimer = setInterval(sendState, 200);
    poll();

    try {
      await start();
      if (selfTest) {
        await require('./self-test').run({
          app,
          capsule,
          hoverCard,
          getConversation: () => conversation,
          expand,
          collapse,
          toggleVoice,
          interruptActiveOperations,
          getLastInterruptLog: () => lastInterruptLog,
          poll,
          showHoverCard,
          hideHoverCard,
          savePosition,
          root,
          positionFile,
        });
      }
    } catch (error) {
      backend = { mode: 'offline', label: '点击重试' };
      sendState();
      if (selfTest) {
        console.error('SELF_TEST_FAILED:', error.stack || error.message);
        app.exit(1);
      } else {
        dialog.showErrorBox('Loom Desktop', error.message);
      }
    }
  });
}
