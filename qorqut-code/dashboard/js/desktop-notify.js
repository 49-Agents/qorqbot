const desktopNotify = (() => {
  const KEY = 'qorqbot:notifications';
  const KINDS = ['replies', 'signoffs', 'reminders', 'routines'];
  const supported = () => typeof Notification === 'function';
  const permission = () => supported() ? Notification.permission : 'unsupported';
  const granted = () => permission() === 'granted';

  function prefs() {
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(KEY) || '{}') || {}; } catch (_) { /* unreadable: all off */ }
    return Object.fromEntries(KINDS.map(kind => [kind, saved[kind] === true]));
  }
  // A kind stays off until this browser is allowed to notify.
  function store(kind, on) {
    const next = {...prefs(), [kind]: !!on && granted()};
    try { localStorage.setItem(KEY, JSON.stringify(next)); } catch (_) { /* not remembered here */ }
    return next;
  }
  // Only the owner's own click may ask for permission, so `set` (a choice made elsewhere) never does.
  async function enable(kind, on) {
    if (on && permission() === 'default') await Notification.requestPermission();
    return store(kind, on);
  }
  const set = (kind, on) => KINDS.includes(kind) ? store(kind, on) : prefs();
  const wants = kind => granted() && prefs()[kind] === true;
  // `force` shows it even while the dashboard is in front.
  function send({kind, title, body = '', tag, onClick, force = false}) {
    if (!granted() || !force && (!prefs()[kind] || document.visibilityState === 'visible' && document.hasFocus())) return null;
    try {
      const note = new Notification(title, {body: String(body).slice(0, 240), tag, silent: false});
      note.onclick = () => {
        try { window.focus(); } catch (_) { /* best effort */ }
        note.close();
        onClick?.();
      };
      setTimeout(() => { try { note.close(); } catch (_) { /* already gone */ } }, 10000);
      return note;
    } catch (_) { return null; }
  }
  return {prefs, permission, enable, set, send, supported, wants, KINDS};
})();
if (typeof module !== 'undefined') module.exports = desktopNotify;
