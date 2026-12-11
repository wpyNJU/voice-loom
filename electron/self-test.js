'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');

function sleep(ms) {
  return new Promise(r => setTimeout(r, ms));
}

async function waitFor(fn, timeoutMs = 5000, stepMs = 100) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const res = await fn();
    if (res) return res;
    await sleep(stepMs);
  }
  throw new Error('Timed out waiting for condition');
}

async function run({
  app,
  capsule,
  hoverCard,
  getConversation,
  expand,
  collapse,
  toggleVoice,
  getLastInterruptLog,
  savePosition,
  positionFile,
}) {
  const conv = getConversation();
  assert.ok(capsule && !capsule.isDestroyed(), 'capsule window must exist');
  assert.ok(hoverCard && !hoverCard.isDestroyed(), 'hoverCard window must exist');
  assert.ok(conv && !conv.isDestroyed(), 'conversation window must exist');
  console.log('[self-test] step 1: bounds & position');

  // 1. Check capsule bounds and persisted position in userData
  const bounds = capsule.getBounds();
  assert.equal(bounds.width, 180, 'capsule outer width must be 180');
  assert.equal(bounds.height, 80, 'capsule outer height must be 80');
  savePosition();
  assert.ok(fs.existsSync(positionFile), `position file must exist at ${positionFile}`);
  const savedPos = JSON.parse(fs.readFileSync(positionFile, 'utf8'));
  assert.equal(typeof savedPos.x, 'number');
  assert.equal(typeof savedPos.y, 'number');

  console.log('[self-test] step 2: capsule DOM');
  const capsuleInfo = await waitFor(async () => {
    const info = await capsule.webContents.executeJavaScript(`(() => {
      const el = document.getElementById('capsule');
      return {
        hasBridge: Boolean(window.loomDesktop && window.loomDesktop.isElectron && typeof window.loomDesktop.toggleVoice === 'function'),
        noNode: typeof window.require === 'undefined',
        name: document.getElementById('brand-name')?.textContent || '',
        mode: el?.dataset?.mode || '',
        label: document.getElementById('status-label')?.textContent || ''
      };
    })()`);
    return info.hasBridge && info.mode && info.name ? info : null;
  });
  assert.equal(capsuleInfo.noNode, true, 'nodeIntegration must be false in capsule');

  console.log('[self-test] step 3: conversation DOM, control bridge & injected polish');
  const convInfo = await waitFor(async () => {
    const info = await conv.webContents.executeJavaScript(`(() => ({
      url: window.location.href,
      hasBridge: Boolean(window.loomDesktop && window.loomDesktop.isElectron),
      hasControl: Boolean(window.__loomDesktopControl && typeof window.__loomDesktopControl.interruptAll === 'function'),
      noNode: typeof window.require === 'undefined',
      hasCollapseBtn: Boolean(document.getElementById('btn-loom-collapse')),
      hasPolishStyle: Boolean(document.getElementById('loom-electron-polish'))
    }))()`);
    return info.hasBridge && info.hasControl && info.hasCollapseBtn && info.hasPolishStyle ? info : null;
  });
  assert.ok(convInfo.url.startsWith('http://127.0.0.1:'), 'conversation must load local server');
  assert.equal(convInfo.noNode, true, 'nodeIntegration must be false in conversation');

  console.log('[self-test] step 4: renderer hover path & strict single-speaker subtitle');
  await capsule.webContents.executeJavaScript(
    `document.getElementById('capsule').dispatchEvent(new PointerEvent('pointerenter', { bubbles: true }))`
  );
  await waitFor(() => hoverCard.isVisible());

  const hoverBounds = hoverCard.getBounds();
  assert.equal(hoverBounds.width, 344, 'hoverCard outer width must be 344');
  assert.equal(hoverBounds.height, 172, 'hoverCard outer height must be 172');

  const hoverInfo = await waitFor(async () => {
    const info = await hoverCard.webContents.executeJavaScript(`(() => {
      const emptyEl = document.getElementById('speech-empty');
      const subEl = document.getElementById('subtitle-block');
      return {
        name: document.getElementById('being-name')?.textContent || '',
        badge: document.getElementById('being-badge')?.textContent || '',
        singleBlockCount: document.querySelectorAll('.speaker-block').length,
        hasOldPyBlock: Boolean(document.getElementById('py-block')),
        hasOldBeingBlock: Boolean(document.getElementById('being-block')),
        emptyVisible: emptyEl ? getComputedStyle(emptyEl).display !== 'none' : false,
        subVisible: subEl ? getComputedStyle(subEl).display !== 'none' : false,
      };
    })()`);
    return info.name && info.badge ? info : null;
  });
  assert.ok(hoverInfo.badge.length <= 6, `Being status must be short word, got: ${hoverInfo.badge}`);
  assert.equal(hoverInfo.singleBlockCount, 1, 'hoverCard must have strictly ONE speaker-block DOM node');
  assert.equal(hoverInfo.hasOldPyBlock, false);
  assert.equal(hoverInfo.hasOldBeingBlock, false);
  assert.notEqual(hoverInfo.emptyVisible && hoverInfo.subVisible, true, 'empty hint and subtitle block must NEVER both be visible');

  // 4b. Leave -> hidden
  await capsule.webContents.executeJavaScript(
    `document.getElementById('capsule').dispatchEvent(new PointerEvent('pointerleave', { bubbles: true }))`
  );
  await waitFor(() => !hoverCard.isVisible());

  // 4c. Click-then-hover
  await capsule.webContents.executeJavaScript(`(() => {
    const el = document.getElementById('capsule');
    el.dispatchEvent(new PointerEvent('pointerdown', { button: 0, screenX: 100, screenY: 100, pointerId: 1, bubbles: true }));
    el.dispatchEvent(new PointerEvent('pointerup', { button: 0, screenX: 100, screenY: 100, pointerId: 1, bubbles: true }));
    el.dispatchEvent(new PointerEvent('pointerleave', { bubbles: true }));
  })()`);
  await sleep(160);
  await capsule.webContents.executeJavaScript(
    `document.getElementById('capsule').dispatchEvent(new PointerEvent('pointerenter', { bubbles: true }))`
  );
  await waitFor(() => hoverCard.isVisible());

  // 4d. Drag-then-hover
  await capsule.webContents.executeJavaScript(`(() => {
    const el = document.getElementById('capsule');
    el.dispatchEvent(new PointerEvent('pointerdown', { button: 0, screenX: 100, screenY: 100, pointerId: 2, bubbles: true }));
    el.dispatchEvent(new PointerEvent('pointermove', { button: 0, screenX: 112, screenY: 108, pointerId: 2, bubbles: true }));
    el.dispatchEvent(new PointerEvent('pointerup', { button: 0, screenX: 112, screenY: 108, pointerId: 2, bubbles: true }));
    el.dispatchEvent(new PointerEvent('pointerleave', { bubbles: true }));
  })()`);
  await sleep(160);
  await capsule.webContents.executeJavaScript(
    `document.getElementById('capsule').dispatchEvent(new PointerEvent('pointerenter', { bubbles: true }))`
  );
  await waitFor(() => hoverCard.isVisible());

  // 4e. Verify hover Being status is independent of local voice override
  await conv.webContents.executeJavaScript(`window.loomDesktop.reportActivity('speaking', 3000)`);
  const speakMode = await waitFor(async () => {
    const m = await capsule.webContents.executeJavaScript(`document.getElementById('capsule')?.dataset?.mode`);
    return m === 'speaking' ? m : null;
  });
  assert.equal(speakMode, 'speaking');
  const badgeDuringVoice = await hoverCard.webContents.executeJavaScript(
    `document.getElementById('being-badge')?.textContent || ''`
  );
  assert.notEqual(badgeDuringVoice, '正在聆听', 'hover Being badge must not be overridden by local speaking state');
  assert.notEqual(badgeDuringVoice, '语音通话中', 'hover Being badge must not be overridden by voice call state');

  await capsule.webContents.executeJavaScript(
    `document.getElementById('capsule').dispatchEvent(new PointerEvent('pointerleave', { bubbles: true }))`
  );
  await waitFor(() => !hoverCard.isVisible());

  console.log('[self-test] step 5: interrupt while active/connecting (ignores disabled btn-voice)');
  // Clear prior step-4e local speaking override, then simulate connecting state where btn-voice is disabled
  await conv.webContents.executeJavaScript(`(() => {
    window.loomDesktop.reportActivity('idle', 0);
    document.getElementById('btn-voice').disabled = true;
    window.dispatchEvent(new CustomEvent('loom:runtime-state', {
      detail: { voiceActive: false, viduActive: false, callInFlight: true, chatStreaming: false }
    }));
  })()`);
  const connectingMode = await waitFor(async () => {
    const m = await capsule.webContents.executeJavaScript(`document.getElementById('capsule')?.dataset?.mode`);
    return m === 'background' ? m : null;
  });
  assert.equal(connectingMode, 'background');

  // Click/toggleVoice while connecting (btn-voice is disabled!) -> must interrupt back to idle, NOT fail or stay connecting
  const intRes1 = await toggleVoice();
  assert.equal(intRes1.action, 'interrupt');
  const idleAfterInterrupt = await waitFor(async () => {
    const info = await capsule.webContents.executeJavaScript(`({
      mode: document.getElementById('capsule')?.dataset?.mode || ''
    })`);
    const btnDisabled = await conv.webContents.executeJavaScript(`document.getElementById('btn-voice').disabled`);
    return info.mode === 'idle' && btnDisabled === false ? info.mode : null;
  });
  assert.equal(idleAfterInterrupt, 'idle');
  const interruptLog = getLastInterruptLog();
  assert.ok(interruptLog && typeof interruptLog.at === 'string', 'safe interrupt log must be recorded');

  console.log('[self-test] step 6: double-click expand without accidentally starting voice');
  await capsule.webContents.executeJavaScript(`(() => {
    const el = document.getElementById('capsule');
    el.dispatchEvent(new MouseEvent('click', { button: 0, detail: 1, bubbles: true }));
    el.dispatchEvent(new MouseEvent('click', { button: 0, detail: 2, bubbles: true }));
    el.dispatchEvent(new MouseEvent('dblclick', { button: 0, detail: 2, bubbles: true }));
  })()`);
  await waitFor(() => conv.isVisible() && !capsule.isVisible());
  await sleep(300);
  const voiceAfterDbl = await conv.webContents.executeJavaScript(`window.__loomDesktopControl.getState()`);
  assert.equal(voiceAfterDbl.voiceActive, false, 'dblclick must not start voice');
  assert.equal(voiceAfterDbl.callInFlight, false, 'dblclick must not start callInFlight');

  console.log('[self-test] step 7: expand / replying / collapse');
  await expand();
  await sleep(150);
  assert.equal(conv.isVisible(), true, 'conversation should be visible after expand');
  assert.equal(capsule.isVisible(), false, 'capsule should be hidden after expand');
  assert.equal(hoverCard.isVisible(), false, 'hoverCard should be hidden after expand');

  await conv.webContents.executeJavaScript(`window.loomDesktop.reportActivity('replying', 3000)`);
  const replyMode = await waitFor(async () => {
    const m = await capsule.webContents.executeJavaScript(`document.getElementById('capsule')?.dataset?.mode`);
    return m === 'replying' ? m : null;
  });
  assert.equal(replyMode, 'replying');

  // Re-entrant concurrent toggleVoice while active must be idempotent (both resolve to interrupt, never start voice)
  const [intRes2, intRes3] = await Promise.all([toggleVoice(), toggleVoice()]);
  assert.equal(intRes2.action, 'interrupt');
  assert.equal(intRes3.action, 'interrupt');
  const idleAfterReplyInterrupt = await waitFor(async () => {
    const m = await capsule.webContents.executeJavaScript(`document.getElementById('capsule')?.dataset?.mode`);
    return m === 'idle' ? m : null;
  });
  assert.equal(idleAfterReplyInterrupt, 'idle');
  const voiceAfterConcurrent = await conv.webContents.executeJavaScript(`window.__loomDesktopControl.getState()`);
  assert.equal(voiceAfterConcurrent.voiceActive, false, 'concurrent interrupt must not start voice');
  assert.equal(voiceAfterConcurrent.callInFlight, false, 'concurrent interrupt must not leave callInFlight');

  // Active-mode first click (no 220ms wait) + dblclick must interrupt and expand without reopening
  await conv.webContents.executeJavaScript(`window.loomDesktop.reportActivity('replying', 3000)`);
  await waitFor(async () => (await capsule.webContents.executeJavaScript(`document.getElementById('capsule')?.dataset?.mode`)) === 'replying');
  await capsule.webContents.executeJavaScript(`(() => {
    const el = document.getElementById('capsule');
    el.dispatchEvent(new MouseEvent('click', { button: 0, detail: 1, bubbles: true }));
    el.dispatchEvent(new MouseEvent('click', { button: 0, detail: 2, bubbles: true }));
    el.dispatchEvent(new MouseEvent('dblclick', { button: 0, detail: 2, bubbles: true }));
  })()`);
  await waitFor(async () => (await capsule.webContents.executeJavaScript(`document.getElementById('capsule')?.dataset?.mode`)) === 'idle');
  await sleep(260);
  const voiceAfterActiveDbl = await conv.webContents.executeJavaScript(`window.__loomDesktopControl.getState()`);
  assert.equal(voiceAfterActiveDbl.voiceActive, false, 'active-mode dblclick must not restart voice');

  collapse();
  await sleep(150);
  assert.equal(capsule.isVisible(), true, 'capsule should be visible after collapse');
  assert.equal(conv.isVisible(), false, 'conversation should be hidden after collapse');

  console.log('SELF_TEST_PASSED:', JSON.stringify({
    bounds,
    hoverBounds,
    positionFile,
    capsuleInfo,
    convInfo,
    hoverInfo,
    badgeDuringVoice,
    interruptLog,
    ipcVerified: [
      'speaking',
      'replying',
      'expand',
      'collapse',
      'hover-enter',
      'hover-leave',
      'click-then-hover',
      'drag-then-hover',
      'being-independent',
      'strict-single-speaker',
      'interrupt-while-connecting',
      'interrupt-while-replying',
      'dblclick-no-reopen',
    ],
  }));
  app.exit(0);
}

module.exports = { run };
