const displaySync = (() => {
  const KEY = 'qorqbot:display-applied';
  const ALERTS = {notify_replies: 'replies', notify_signoffs: 'signoffs', notify_reminders: 'reminders', notify_routines: 'routines'};
  const LOOK = {theme: 'theme', text_size: 'textSize'};
  // Fields newer than revision `applied` -> {appearance, alerts, revision}.
  function plan(view, applied) {
    const seen = Number.isInteger(applied) && applied > 0 ? applied : 0;
    const out = {appearance: {}, alerts: {}, revision: seen};
    const fields = typeof view?.fields === 'object' && view.fields || {};
    for (const [name, item] of Object.entries(fields)) {
      const revision = item?.revision;
      if (!Number.isInteger(revision) || revision <= seen) continue;
      out.revision = Math.max(out.revision, revision);
      const {value} = item;
      if (Object.hasOwn(LOOK, name) && typeof value === 'string') out.appearance[LOOK[name]] = value;
      else if (Object.hasOwn(ALERTS, name) && typeof value === 'boolean') out.alerts[ALERTS[name]] = value;
    }
    return out;
  }
  const applied = () => { try { return parseInt(localStorage.getItem(KEY) || '0', 10) || 0; } catch (_) { return 0; } };
  async function apply() {
    const next = plan(coreData(await api('/root/display-preferences', {cache: 'no-store'})), applied());
    if (Object.keys(next.appearance).length) {
      const look = appearance.set(next.appearance);
      for (const button of document.querySelectorAll('[data-choice]'))
        button.setAttribute('aria-checked', String(look[button.dataset.choice] === button.dataset.value));
    }
    for (const [kind, on] of Object.entries(next.alerts)) {
      const now = desktopNotify.set(kind, on);
      document.querySelectorAll(`[data-switch="${kind}"]`).forEach(box => { box.checked = !!now[kind]; });
    }
    if (next.revision > applied()) try { localStorage.setItem(KEY, String(next.revision)); } catch (_) {}
  }
  let running = null, again = false;
  async function sync() {
    if (running) again = true;
    else running = apply().catch(() => {}).finally(() => {
      running = null;
      if (again) { again = false; void sync(); }
    });
    return running;
  }
  return {plan, sync};
})();
if (typeof module !== 'undefined') module.exports = displaySync;

if (typeof onChange === 'function') {
  onChange(['owner_settings'], null, () => {
    void displaySync.sync();
    if (typeof testingModeLoad === 'function') void testingModeLoad(true);
    if (typeof voiceInput !== 'undefined') voiceInput.refresh();
  });
  void displaySync.sync();
}
