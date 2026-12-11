'use strict';

function normalizeStatus(status, online = true) {
  if (!online) return { mode: 'offline', label: '后端离线' };
  if (status?.active) {
    const labels = {
      thinking: '后台 · 思考中',
      tool: '后台 · 执行工具',
      streaming: '后台 · 回复中',
      recovering: '后台 · 恢复中',
    };
    return { mode: 'background', label: labels[status.stream_status] || '后台执行中' };
  }
  return { mode: 'idle', label: '点击开始通话' };
}

function visibleStatus(backend, local, now = Date.now()) {
  if (local?.until > now && ['speaking', 'replying'].includes(local.mode)) {
    return { mode: local.mode, label: local.mode === 'speaking' ? '正在聆听' : '正在回复' };
  }
  return backend;
}

function extractRecentSubtitle(rawText, maxChars = 220) {
  const normalized = String(rawText || '')
    .replace(/\r\n/g, '\n')
    .replace(/[ \t]+/g, ' ')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
  if (!normalized) return '';
  if (normalized.length <= maxChars) return normalized;

  const tail = normalized.slice(-maxChars);
  const searchLimit = Math.floor(tail.length * 0.45);
  const boundaryRe = /[\n。！？!?；;]/g;
  let match;
  let bestCut = -1;
  while ((match = boundaryRe.exec(tail)) !== null) {
    if (match.index > 0 && match.index <= searchLimit) {
      bestCut = match.index + 1;
    }
  }
  const sliced = bestCut > 0 ? tail.slice(bestCut).trim() : tail.trim();
  return sliced.length >= 12 ? `…${sliced}` : `…${tail.trim()}`;
}

/**
 * Being status for hover card: strictly short words only, driven exclusively
 * by real backend monitor.status() + online flag (never local voice overrides,
 * never long detail/query/error sentences).
 */
function formatBeingHoverState(beingStatus, options = {}) {
  const online = options.online !== false;
  const status = beingStatus && typeof beingStatus === 'object' ? beingStatus : {};

  if (!online) {
    return { tone: 'offline', label: '后端离线' };
  }

  if (status.has_token === false) {
    return { tone: 'warn', label: '未配置' };
  }

  if (status.active) {
    const streamStatus = String(status.stream_status || '').trim();
    const detail = String(status.detail || '').trim();
    if (streamStatus === 'recovering' || /恢复/.test(detail)) {
      return { tone: 'active', label: '恢复中' };
    }
    if (streamStatus === 'thinking') {
      return { tone: 'active', label: '思考中' };
    }
    if (streamStatus === 'tool') {
      return { tone: 'active', label: '执行工具中' };
    }
    if (streamStatus === 'streaming') {
      return { tone: 'active', label: '回复中' };
    }
    return { tone: 'active', label: '运行中' };
  }

  if (String(status.last_error || '').trim()) {
    return { tone: 'warn', label: '连接异常' };
  }

  return { tone: 'idle', label: '空闲待机' };
}

/**
 * Strict single-speaker subtitle selector (00:24 spec):
 * Returns AT MOST ONE subtitle entry (either py, being, or explicit degraded notice),
 * NEVER two speakers simultaneously, NEVER fabricates data, NEVER uses active_state.query as py.
 */
function buildHoverSubtitle({
  online = true,
  beingStatus,
  lastBeingSubtitle = '',
  transcript = {},
  voice = {},
  lastSpeaker = '',
  pyUpdatedAt = 0,
  beingUpdatedAt = 0,
} = {}) {
  const status = beingStatus && typeof beingStatus === 'object' ? beingStatus : {};
  const t = transcript && typeof transcript === 'object' ? transcript : {};
  const v = voice && typeof voice === 'object' ? voice : {};

  const fgPy = String(t.userText || '').trim();
  const pyLive = Boolean(t.userLive && fgPy);

  const backendPartial = status.active ? String(status.partial_text || '').trim() : '';
  const fgAssistant = String(t.assistantText || '').trim();
  const beingLiveText = backendPartial || (t.assistantLive && fgAssistant ? fgAssistant : '');
  const beingLive = Boolean(beingLiveText);
  const beingLiveSource = backendPartial ? 'being_partial_stream' : 'voice_assistant_stream';

  // 1. Live speech: strictly single speaker.
  if (pyLive && beingLive) {
    const preferPy =
      pyUpdatedAt !== beingUpdatedAt
        ? pyUpdatedAt > beingUpdatedAt
        : lastSpeaker === 'py';
    if (preferPy) {
      return {
        speaker: 'py',
        text: extractRecentSubtitle(fgPy, 220),
        live: true,
        isHistory: false,
        degraded: false,
        source: 'voice_user_stream',
      };
    }
    return {
      speaker: 'being',
      text: extractRecentSubtitle(beingLiveText, 220),
      live: true,
      isHistory: false,
      degraded: false,
      source: beingLiveSource,
    };
  }

  if (pyLive) {
    return {
      speaker: 'py',
      text: extractRecentSubtitle(fgPy, 220),
      live: true,
      isHistory: false,
      degraded: false,
      source: 'voice_user_stream',
    };
  }

  if (beingLive) {
    return {
      speaker: 'being',
      text: extractRecentSubtitle(beingLiveText, 220),
      live: true,
      isHistory: false,
      degraded: false,
      source: beingLiveSource,
    };
  }

  // 2. Explicit degradation when stream is unavailable / not yet emitting text.
  if (!online) {
    return {
      speaker: 'degraded',
      text: '后端离线，暂时无法获取实时字幕流',
      live: false,
      isHistory: false,
      degraded: true,
      source: 'offline_degraded',
    };
  }

  if (status.active) {
    const streamStatus = String(status.stream_status || '').trim();
    const detail = String(status.detail || '').trim();
    let msg = '正在运行中，暂未收到实时字幕流';
    if (streamStatus === 'tool') {
      msg = '正在执行工具，当前阶段暂无增量字幕流';
    } else if (streamStatus === 'thinking') {
      msg = '正在思考中，尚未产生文本输出流';
    } else if (streamStatus === 'recovering' || /恢复/.test(detail)) {
      msg = '正在恢复上下文，暂无实时字幕流';
    }
    return {
      speaker: 'degraded',
      text: msg,
      live: false,
      isHistory: false,
      degraded: true,
      source: 'being_stream_missing',
    };
  }

  // 3. Single most-recent speaker history (only one person!).
  const retainedBeing = String(lastBeingSubtitle || '').trim();
  const beingHistoryText = retainedBeing || fgAssistant;
  const beingHistorySource = retainedBeing ? 'being_history' : 'chat_assistant_history';

  const effectiveLast =
    lastSpeaker ||
    (pyUpdatedAt > beingUpdatedAt ? 'py' : beingUpdatedAt > pyUpdatedAt ? 'being' : '');

  if (effectiveLast === 'py' && fgPy) {
    return {
      speaker: 'py',
      text: extractRecentSubtitle(fgPy, 220),
      live: false,
      isHistory: true,
      degraded: false,
      source: 'chat_user_history',
    };
  }

  if (effectiveLast === 'being' && beingHistoryText) {
    return {
      speaker: 'being',
      text: extractRecentSubtitle(beingHistoryText, 220),
      live: false,
      isHistory: true,
      degraded: false,
      source: beingHistorySource,
    };
  }

  if (beingHistoryText && !fgPy) {
    return {
      speaker: 'being',
      text: extractRecentSubtitle(beingHistoryText, 220),
      live: false,
      isHistory: true,
      degraded: false,
      source: beingHistorySource,
    };
  }

  if (fgPy && !beingHistoryText) {
    return {
      speaker: 'py',
      text: extractRecentSubtitle(fgPy, 220),
      live: false,
      isHistory: true,
      degraded: false,
      source: 'chat_user_history',
    };
  }

  if (beingHistoryText) {
    return {
      speaker: 'being',
      text: extractRecentSubtitle(beingHistoryText, 220),
      live: false,
      isHistory: true,
      degraded: false,
      source: beingHistorySource,
    };
  }

  if (v.connecting || v.active) {
    return {
      speaker: 'degraded',
      text: v.connecting ? '正在接通语音通道，暂无实时字幕流' : '语音通话中，当前暂未产生字幕流',
      live: false,
      isHistory: false,
      degraded: true,
      source: 'voice_stream_missing',
    };
  }

  return null;
}

function fitPosition(saved, displays, width = 180, height = 80, margin = 24) {
  const fallback = displays[0].workArea;
  const area = displays.map(d => d.workArea).find(a =>
    Number.isFinite(saved?.x) && Number.isFinite(saved?.y) &&
    saved.x + width > a.x && saved.x < a.x + a.width &&
    saved.y + height > a.y && saved.y < a.y + a.height);
  if (!area) {
    return {
      x: Math.round(fallback.x + fallback.width - width - margin),
      y: Math.round(fallback.y + fallback.height - height - margin),
    };
  }
  return {
    x: Math.round(Math.max(area.x, Math.min(saved.x, area.x + area.width - width))),
    y: Math.round(Math.max(area.y, Math.min(saved.y, area.y + area.height - height))),
  };
}

function fitExpandedBounds(workArea) {
  const width = Math.round(Math.min(1200, Math.max(880, workArea.width * 0.82)));
  const height = Math.round(Math.min(780, Math.max(580, workArea.height * 0.86)));
  const x = Math.round(workArea.x + Math.max(0, (workArea.width - width) / 2));
  const y = Math.round(workArea.y + Math.max(0, (workArea.height - height) / 2));
  return { x, y, width, height };
}

module.exports = {
  normalizeStatus,
  visibleStatus,
  extractRecentSubtitle,
  formatBeingHoverState,
  buildHoverSubtitle,
  fitPosition,
  fitExpandedBounds,
};
