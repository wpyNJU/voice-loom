'use strict';

(() => {
  const capsule = document.getElementById('capsule');
  const brandName = document.getElementById('brand-name');
  const statusLabel = document.getElementById('status-label');
  const bridge = window.loomDesktop;

  const VALID_MODES = new Set(['idle', 'speaking', 'replying', 'background', 'offline']);

  function applyState(state) {
    if (!state || typeof state !== 'object') return;
    const mode = VALID_MODES.has(state.mode) ? state.mode : 'idle';
    capsule.dataset.mode = mode;
    if (state.name && brandName) {
      brandName.textContent = String(state.name);
    }
    if (state.label) {
      statusLabel.textContent = String(state.label);
    }
    const inForeground = mode === 'speaking' || mode === 'replying';
    capsule.title = inForeground
      ? '通话/输出中 · 单击立即挂断 · 双击展开完整面板 · 拖动移动'
      : mode === 'background'
        ? 'Being 后台执行中 · 单击开始通话 · 右键可停止后台 · 双击展开'
        : '单击开始通话 · 双击展开完整面板 · 拖动移动';
    capsule.setAttribute(
      'aria-label',
      inForeground
        ? '悬浮胶囊，通话中，单击立即挂断，双击展开完整面板'
        : mode === 'background'
          ? '悬浮胶囊，Being 后台执行中，单击开始通话，双击展开完整面板'
          : '悬浮胶囊，单击开始通话，双击展开完整面板'
    );
  }

  let pointerDown = false;
  let dragging = false;
  let justDragged = false;
  let clickTimer = null;
  let downX = 0;
  let downY = 0;
  let pointerId = null;

  capsule.addEventListener('pointerenter', () => {
    if (!dragging && !pointerDown) {
      bridge?.setHover(true);
    }
  });

  capsule.addEventListener('pointerleave', () => {
    bridge?.setHover(false);
  });

  capsule.addEventListener('pointerdown', e => {
    if (e.button !== 0) return;
    bridge?.setHover(false);
    pointerDown = true;
    dragging = false;
    justDragged = false;
    downX = e.screenX;
    downY = e.screenY;
    pointerId = e.pointerId;
    try {
      capsule.setPointerCapture(pointerId);
    } catch {}
  });

  capsule.addEventListener('pointermove', e => {
    if (!pointerDown) return;
    if (!dragging && Math.hypot(e.screenX - downX, e.screenY - downY) >= 6) {
      dragging = true;
      justDragged = true;
      clearTimeout(clickTimer);
      clickTimer = null;
      capsule.classList.add('dragging');
      bridge?.dragStart();
    }
    if (dragging) {
      bridge?.dragMove();
    }
  });

  function finishDrag() {
    if (!pointerDown) return;
    pointerDown = false;
    if (pointerId !== null) {
      try {
        if (capsule.hasPointerCapture(pointerId)) {
          capsule.releasePointerCapture(pointerId);
        }
      } catch {}
      pointerId = null;
    }
    if (dragging) {
      capsule.classList.remove('dragging');
      bridge?.dragEnd();
      dragging = false;
      setTimeout(() => {
        justDragged = false;
      }, 120);
    }
  }

  capsule.addEventListener('pointerup', finishDrag);
  capsule.addEventListener('pointercancel', finishDrag);
  window.addEventListener('blur', finishDrag);

  capsule.addEventListener('click', e => {
    if (e.button !== 0 || dragging || justDragged) return;
    if (e.detail >= 2) {
      clearTimeout(clickTimer);
      clickTimer = null;
      return;
    }
    const mode = capsule.dataset.mode || 'idle';
    if (mode === 'speaking' || mode === 'replying') {
      // 前台通话/说话中首击立即挂断，不做 220ms 延迟；第二击将被 detail>=2 忽略且交由 dblclick 仅展开。
      clearTimeout(clickTimer);
      clickTimer = null;
      bridge?.toggleVoice();
      return;
    }
    if (clickTimer) {
      clearTimeout(clickTimer);
      clickTimer = null;
      return;
    }
    clickTimer = setTimeout(() => {
      clickTimer = null;
      bridge?.toggleVoice();
    }, 220);
  });

  capsule.addEventListener('dblclick', e => {
    e.preventDefault();
    clearTimeout(clickTimer);
    clickTimer = null;
    if (dragging || justDragged) return;
    bridge?.expand();
  });

  capsule.addEventListener('contextmenu', e => {
    e.preventDefault();
    clearTimeout(clickTimer);
    clickTimer = null;
    bridge?.openCapsuleMenu();
  });

  capsule.addEventListener('keydown', e => {
    if (e.key === 'Enter') {
      e.preventDefault();
      bridge?.expand();
    } else if (e.key === ' ') {
      e.preventDefault();
      bridge?.toggleVoice();
    }
  });

  if (bridge) {
    bridge.getStatus().then(applyState).catch(() => {});
    bridge.onState(applyState);
  }
})();
