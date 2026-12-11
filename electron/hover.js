'use strict';

(() => {
  const card = document.getElementById('card');
  const beingNameEl = document.getElementById('being-name');
  const beingBadgeEl = document.getElementById('being-badge');
  const voiceBadgeEl = document.getElementById('voice-badge');
  const speechEmptyEl = document.getElementById('speech-empty');

  const subtitleBlockEl = document.getElementById('subtitle-block');
  const speakerTagEl = document.getElementById('speaker-tag');
  const speakerMetaEl = document.getElementById('speaker-meta');
  const speakerBoxEl = document.getElementById('speaker-box');
  const speakerTextEl = document.getElementById('speaker-text');

  const bridge = window.loomDesktop;

  function render(data) {
    if (!data || typeof data !== 'object') return;
    const beingView = data.beingView || {};
    const voice = data.voice || {};
    const subtitle = data.subtitle || null;

    const name = String(data.name || 'Loom');
    card.dataset.tone = beingView.tone || 'idle';
    beingNameEl.textContent = name;
    // Strictly short word from real backend Being monitor status only.
    beingBadgeEl.textContent = beingView.label || '空闲待机';

    if (voice.connecting) {
      voiceBadgeEl.textContent = '接通中';
      voiceBadgeEl.hidden = false;
    } else if (voice.active) {
      voiceBadgeEl.textContent = '通话中';
      voiceBadgeEl.hidden = false;
    } else {
      voiceBadgeEl.hidden = true;
    }

    if (!subtitle || !subtitle.text) {
      subtitleBlockEl.hidden = true;
      speechEmptyEl.hidden = false;
      speakerTextEl.textContent = '';
      return;
    }

    speechEmptyEl.hidden = true;
    subtitleBlockEl.hidden = false;

    const speaker = subtitle.speaker === 'py'
      ? 'py'
      : subtitle.speaker === 'degraded'
        ? 'degraded'
        : 'being';
    subtitleBlockEl.dataset.speaker = speaker;
    subtitleBlockEl.classList.toggle('live', Boolean(subtitle.live));
    subtitleBlockEl.classList.toggle('history', Boolean(subtitle.isHistory));

    if (speaker === 'py') {
      speakerTagEl.textContent = 'py';
      speakerMetaEl.textContent = subtitle.live ? '实时' : '历史';
    } else if (speaker === 'degraded') {
      speakerTagEl.textContent = '字幕降级';
      speakerMetaEl.textContent = '缺流';
    } else {
      speakerTagEl.textContent = name && name !== 'Loom' ? `Being · ${name}` : 'Being';
      speakerMetaEl.textContent = subtitle.live ? '实时' : '历史';
    }

    speakerTextEl.textContent = String(subtitle.text);
    speakerBoxEl.scrollTop = speakerBoxEl.scrollHeight;
  }

  if (bridge) {
    bridge.getHoverData().then(render).catch(() => {});
    bridge.onHoverData(render);
  }
})();
