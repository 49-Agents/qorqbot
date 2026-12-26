const urgentAlert = (() => {
  const KEY = 'qorqbot:urgent-alerts', KEEP_MS = 2 * 86400000;
  const AudioCtx = typeof window !== 'undefined' ? window.AudioContext || window.webkitAudioContext : null;
  let audio = null;

  // Browsers play sound only once a click or key on the page has opened its audio.
  function unlock() {
    if (!AudioCtx) return;
    try {
      audio ||= new AudioCtx();
      if (audio.state === 'suspended') void audio.resume().catch(() => {});
    } catch (_) { audio = null; }
  }
  if (AudioCtx && typeof window.addEventListener === 'function')
    for (const type of ['pointerdown', 'keydown']) window.addEventListener(type, unlock, {capture: true, passive: true});

  // True for the first tab of this browser to claim `key` within KEEP_MS, and when nothing can be stored.
  function claim(key) {
    try {
      const now = Date.now(), seen = JSON.parse(localStorage.getItem(KEY) || '{}') || {};
      const live = Object.fromEntries(Object.entries(seen).filter(([, at]) => now - at < KEEP_MS));
      if (live[key]) return false;
      localStorage.setItem(KEY, JSON.stringify({...live, [key]: now}));
    } catch (_) { /* nothing shared: this tab sounds */ }
    return true;
  }
  function chime() {
    if (audio?.state !== 'running') return false;
    try {
      const start = audio.currentTime + 0.02;
      for (const [offset, pitch] of [[0, 880], [0.18, 1175], [0.6, 880], [0.78, 1175]]) {
        const tone = audio.createOscillator(), volume = audio.createGain(), at = start + offset;
        tone.type = 'sine';
        tone.frequency.value = pitch;
        volume.gain.setValueAtTime(0.0001, at);
        volume.gain.exponentialRampToValueAtTime(0.3, at + 0.02);
        volume.gain.exponentialRampToValueAtTime(0.0001, at + 0.16);
        tone.connect(volume).connect(audio.destination);
        tone.start(at);
        tone.stop(at + 0.18);
      }
      return true;
    } catch (_) { return false; }
  }
  // `force` notifies whatever the per-kind settings say.
  function ring({key, title, body = '', tag, onClick}) {
    if (!key || !claim(key)) return false;
    chime();
    const inFront = document.visibilityState === 'visible' && document.hasFocus();
    if (!inFront && typeof desktopNotify !== 'undefined')
      desktopNotify.send({kind: 'urgent', title, body, tag: tag || key, onClick, force: true});
    return true;
  }
  return {ring, claim, chime, unlock};
})();
if (typeof module !== 'undefined') module.exports = urgentAlert;
