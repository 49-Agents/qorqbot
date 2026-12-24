// Time-sensitive alerts: time-critical reminders (the calendar's 15- and 5-minute alerts before each event are such reminders)
// and urgent Signoffs. Each one sounds a chime and, while the dashboard is not in front, shows a desktop notification whatever
// the per-kind choices in Settings (the browser must still allow notifications). With several dashboard tabs open, the first
// tab to claim an alert here sounds it; the others stay quiet.
const urgentAlert = (() => {
  const KEY = 'qorqbot:urgent-alerts', KEEP_MS = 2 * 86400000;
  const AudioCtx = typeof window !== 'undefined' ? (window.AudioContext || window.webkitAudioContext) : null;
  let audio = null;
  // A browser plays sound only after a click or a key on the page: the first one opens the page's audio for its whole life.
  function unlock() {
    if (!AudioCtx) return;
    try {
      audio = audio || new AudioCtx();
      if (audio.state === 'suspended') void audio.resume().catch(() => {});
    } catch (_) { audio = null; }
  }
  if (AudioCtx && typeof window.addEventListener === 'function')
    for (const type of ['pointerdown', 'keydown']) window.addEventListener(type, unlock, {capture: true, passive: true});
  // True for the first tab of this browser to claim `key` in the last two days.
  function claim(key) {
    try {
      const now = Date.now(), seen = JSON.parse(localStorage.getItem(KEY) || '{}') || {};
      for (const [k, at] of Object.entries(seen)) if (!(now - at < KEEP_MS)) delete seen[k];
      if (seen[key]) return false;
      seen[key] = now;
      localStorage.setItem(KEY, JSON.stringify(seen));
    } catch (_) { /* This browser keeps nothing shared: the tab sounds. */ }
    return true;
  }
  // Two rising tones, twice. Silent until the page has had a click or a key.
  function chime() {
    if (!audio || audio.state !== 'running') return false;
    try {
      const start = audio.currentTime + 0.02;
      [0, 0.18, 0.6, 0.78].forEach((offset, i) => {
        const osc = audio.createOscillator(), gain = audio.createGain();
        osc.type = 'sine';
        osc.frequency.value = i % 2 ? 1175 : 880;
        gain.gain.setValueAtTime(0.0001, start + offset);
        gain.gain.exponentialRampToValueAtTime(0.3, start + offset + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, start + offset + 0.16);
        osc.connect(gain).connect(audio.destination);
        osc.start(start + offset);
        osc.stop(start + offset + 0.18);
      });
      return true;
    } catch (_) { return false; }
  }
  // Once per alert in this browser: the chime, and a desktop notification unless the dashboard is in front.
  function ring({key, title, body = '', tag, onClick}) {
    if (!key || !claim(key)) return false;
    chime();
    const front = document.visibilityState === 'visible' && document.hasFocus();
    if (!front && typeof desktopNotify !== 'undefined') desktopNotify.send({kind: 'urgent', title, body, tag: tag || key, onClick, force: true});
    return true;
  }
  return {ring, claim, chime, unlock};
})();
if (typeof module !== 'undefined') module.exports = urgentAlert;
