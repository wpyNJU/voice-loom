'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const {
  normalizeStatus,
  visibleStatus,
  extractRecentSubtitle,
  formatBeingHoverState,
  buildHoverSubtitle,
  fitPosition,
  fitExpandedBounds,
} = require('../state');

test('normalizeStatus handles offline, idle, and active backend stream statuses', () => {
  assert.deepEqual(normalizeStatus(null, false), { mode: 'offline', label: '后端离线' });
  assert.deepEqual(normalizeStatus({ active: false, stream_status: 'idle' }), {
    mode: 'idle',
    label: '点击开始通话',
  });
  assert.deepEqual(normalizeStatus({ active: true, stream_status: 'thinking' }), {
    mode: 'background',
    label: '后台 · 思考中',
  });
  assert.deepEqual(normalizeStatus({ active: true, stream_status: 'tool' }), {
    mode: 'background',
    label: '后台 · 执行工具',
  });
  assert.deepEqual(normalizeStatus({ active: true, stream_status: 'streaming' }), {
    mode: 'background',
    label: '后台 · 回复中',
  });
  assert.deepEqual(normalizeStatus({ active: true, stream_status: 'recovering' }), {
    mode: 'background',
    label: '后台 · 恢复中',
  });
  assert.deepEqual(normalizeStatus({ active: true, stream_status: 'other' }), {
    mode: 'background',
    label: '后台执行中',
  });
});

test('visibleStatus prefers active local override until expiry', () => {
  const backend = { mode: 'idle', label: '点击开始通话' };
  const now = 10000;
  assert.deepEqual(visibleStatus(backend, { mode: 'speaking', until: now + 500 }, now), {
    mode: 'speaking',
    label: '正在聆听',
  });
  assert.deepEqual(visibleStatus(backend, { mode: 'replying', until: now + 500 }, now), {
    mode: 'replying',
    label: '正在回复',
  });
  assert.deepEqual(visibleStatus(backend, { mode: 'speaking', until: now - 1 }, now), backend);
  assert.deepEqual(visibleStatus(backend, { mode: 'idle', until: now + 500 }, now), backend);
});

test('formatBeingHoverState returns strictly short words only without detail/query/error sentences', () => {
  assert.deepEqual(
    formatBeingHoverState(
      { has_token: true, active: false, stream_status: 'idle', detail: '调用工具 note', query: '长任务说明' },
      { online: true }
    ),
    { tone: 'idle', label: '空闲待机' }
  );
  assert.deepEqual(formatBeingHoverState({}, { online: false }), { tone: 'offline', label: '后端离线' });
  assert.deepEqual(formatBeingHoverState({ has_token: false, active: false }, { online: true }), {
    tone: 'warn',
    label: '未配置',
  });
  assert.deepEqual(
    formatBeingHoverState({ has_token: true, active: false, last_error: 'Being Token 无效（HTTP 403）' }, { online: true }),
    { tone: 'warn', label: '连接异常' }
  );
  assert.deepEqual(
    formatBeingHoverState({ has_token: true, active: true, stream_status: 'thinking', detail: 'Being 正在深度思考很长的句子…' }, { online: true }),
    { tone: 'active', label: '思考中' }
  );
  assert.deepEqual(
    formatBeingHoverState({ has_token: true, active: true, stream_status: 'tool', detail: 'Being 正在调用 search 工具…' }, { online: true }),
    { tone: 'active', label: '执行工具中' }
  );
  assert.deepEqual(
    formatBeingHoverState({ has_token: true, active: true, stream_status: 'streaming', detail: 'Being 正在生成回复…' }, { online: true }),
    { tone: 'active', label: '回复中' }
  );
  assert.deepEqual(
    formatBeingHoverState({ has_token: true, active: true, stream_status: 'recovering', detail: '正在恢复上下文…' }, { online: true }),
    { tone: 'active', label: '恢复中' }
  );
});

test('buildHoverSubtitle enforces strict single-speaker mode and explicit degradation', () => {
  // 1. Being active stream -> ONLY Being shown, never uses query as py
  const beingLive = buildHoverSubtitle({
    online: true,
    beingStatus: { active: true, stream_status: 'streaming', query: '后台任务', partial_text: '我正在处理后台任务。' },
    lastBeingSubtitle: '',
    transcript: { userText: '历史py句子', userLive: false },
  });
  assert.equal(beingLive.speaker, 'being');
  assert.equal(beingLive.live, true);
  assert.equal(beingLive.degraded, false);
  assert.equal(beingLive.text, '我正在处理后台任务。');

  // 2. py live speaking -> ONLY py shown, even if Being history exists
  const pyLive = buildHoverSubtitle({
    online: true,
    beingStatus: { active: false, stream_status: 'idle', partial_text: '' },
    lastBeingSubtitle: '之前的回复',
    transcript: { userText: '帮我看下今天进度', userLive: true, assistantText: '旧回复', assistantLive: false },
  });
  assert.equal(pyLive.speaker, 'py');
  assert.equal(pyLive.live, true);
  assert.equal(pyLive.text, '帮我看下今天进度');

  // 3. Both live simultaneously -> picks single most recently updated speaker
  const overlapPy = buildHoverSubtitle({
    online: true,
    beingStatus: { active: true, stream_status: 'streaming', partial_text: '旧一点的回复' },
    transcript: { userText: '打断你一下', userLive: true },
    pyUpdatedAt: 2000,
    beingUpdatedAt: 1000,
  });
  assert.equal(overlapPy.speaker, 'py');
  assert.equal(overlapPy.text, '打断你一下');

  const overlapBeing = buildHoverSubtitle({
    online: true,
    beingStatus: { active: true, stream_status: 'streaming', partial_text: '更新后的回复' },
    transcript: { userText: '打断你一下', userLive: true },
    pyUpdatedAt: 1000,
    beingUpdatedAt: 2000,
  });
  assert.equal(overlapBeing.speaker, 'being');
  assert.equal(overlapBeing.text, '更新后的回复');

  // 4. Being thinking/tool with no partial_text -> explicit degraded message, no fabricated text
  const thinkingDegraded = buildHoverSubtitle({
    online: true,
    beingStatus: { active: true, stream_status: 'thinking', partial_text: '' },
    transcript: { userText: '旧问题', userLive: false },
  });
  assert.equal(thinkingDegraded.speaker, 'degraded');
  assert.equal(thinkingDegraded.degraded, true);
  assert.equal(thinkingDegraded.source, 'being_stream_missing');

  // 5. Offline -> explicit degraded message
  const offlineDegraded = buildHoverSubtitle({
    online: false,
    beingStatus: {},
    transcript: {},
  });
  assert.equal(offlineDegraded.speaker, 'degraded');
  assert.equal(offlineDegraded.source, 'offline_degraded');

  // 6. Idle with history -> shows single most recent speaker only
  const idlePy = buildHoverSubtitle({
    online: true,
    beingStatus: { active: false, stream_status: 'idle' },
    lastBeingSubtitle: '旧的Being回复',
    transcript: { userText: '最近是py说的', userLive: false },
    lastSpeaker: 'py',
  });
  assert.equal(idlePy.speaker, 'py');
  assert.equal(idlePy.isHistory, true);
  assert.equal(idlePy.text, '最近是py说的');

  // 7. Completely empty -> null
  assert.equal(buildHoverSubtitle({ online: true, beingStatus: { active: false }, transcript: {} }), null);
});

test('extractRecentSubtitle trims long text to recent tail at sentence boundary', () => {
  const longText = '开头很长的一段背景说明。'.repeat(12) + '最新一句实时字幕正在输出中。';
  const sub = extractRecentSubtitle(longText, 60);
  assert.ok(sub.startsWith('…'));
  assert.ok(sub.endsWith('最新一句实时字幕正在输出中。'));
  assert.ok(sub.length <= 62);
});

test('fitPosition defaults to bottom-right and clamps saved coordinates', () => {
  const displays = [{ workArea: { x: 0, y: 25, width: 1440, height: 875 } }];
  assert.deepEqual(fitPosition(null, displays, 180, 80, 24), {
    x: 1440 - 180 - 24,
    y: 25 + 875 - 80 - 24,
  });
  assert.deepEqual(fitPosition({ x: 500, y: 300 }, displays, 180, 80, 24), { x: 500, y: 300 });
  assert.deepEqual(fitPosition({ x: -50, y: 10 }, displays, 180, 80, 24), { x: 0, y: 25 });
  assert.deepEqual(fitPosition({ x: 9999, y: 9999 }, displays, 180, 80, 24), {
    x: 1440 - 180 - 24,
    y: 25 + 875 - 80 - 24,
  });
});

test('fitExpandedBounds centers window with comfortable workspace breathing room', () => {
  const rect = fitExpandedBounds({ x: 0, y: 37, width: 1470, height: 864 });
  assert.equal(rect.width, 1200);
  assert.equal(rect.height, 743);
  assert.ok(rect.x > 100);
  assert.ok(rect.y > 80);
});
