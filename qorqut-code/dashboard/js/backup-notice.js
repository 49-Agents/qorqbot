// Cards for the owner about backups: one that failed or was refused, one that was cut off, and changes that stay paused
// (/root/backup-notices, owner only; the server writes the texts). A card stays until it is closed. Closing is saved by the
// server, so it holds in every browser, and a card that could not be closed stays and says why. The card of a pause belongs to
// the running Qorqbot and is closed for this page only.
// `backupNotice.visible` is pure (tested with node --test); the cards stand in the corner stack of js/setup-notice.js.
const backupNotice = (() => {
  const URL = '/root/backup-notices';
  const CHECK_MS = 60000, PAUSED_MS = 5000;       // a pause ends by itself, and its card goes with it
  const closed = new Set();
  let timer = null;
  function visible(data, hidden = closed) {
    const notices = Array.isArray(data?.notices) ? data.notices : [];
    return notices.filter(item => item && typeof item.id === 'string' && typeof item.text === 'string' && !hidden.has(item.id));
  }
  function show(data) {
    const notices = visible(data);
    // A pause that has ended may come again later, and is told again then.
    for (const id of [...closed]) if (id.startsWith('paused:') && !(data?.notices || []).some(item => item?.id === id)) closed.delete(id);
    for (const bar of document.querySelectorAll('.backup-notice'))
      if (!notices.some(item => item.id === bar.dataset.notice && item.text === bar.dataset.text)) bar.remove();
    // Why a card could not be closed is told only while that can still be so: a pause that has ended no longer keeps it.
    if (!(data?.notices || []).some(item => item?.kind === 'paused'))
      for (const problem of document.querySelectorAll('.backup-notice-problem')) problem.hidden = true;
    const shown = new Set([...document.querySelectorAll('.backup-notice')].map(bar => bar.dataset.notice));
    for (const item of notices) if (!shown.has(item.id)) document.body.append(card(item));
    return notices;
  }
  function card(item) {
    const bar = document.createElement('div');
    bar.className = 'setup-notice backup-notice'; bar.dataset.notice = item.id; bar.dataset.text = item.text; bar.setAttribute('role', 'alert');
    const text = document.createElement('span');
    text.textContent = item.text;
    const button = document.createElement('button');
    button.type = 'button'; button.className = 'setup-notice-close'; button.setAttribute('aria-label', 'Dismiss'); button.textContent = '×';
    const problem = document.createElement('span');
    problem.className = 'backup-notice-problem'; problem.hidden = true; problem.setAttribute('role', 'status');
    button.onclick = async () => {
      if (item.kind === 'paused') { closed.add(item.id); bar.remove(); return; }
      button.disabled = true; problem.hidden = true;
      try { show(coreData(await post(URL, {close: item.id}))); }
      catch (error) { problem.textContent = error.message; problem.hidden = false; }      // for example while changes are paused
      button.disabled = false;
    };
    text.append(problem);
    bar.append(text, button);
    return bar;
  }
  // On page load, every minute, and when the page is looked at again; someone who is not the owner sees nothing.
  async function check() {
    if (typeof api !== 'function') return;
    clearTimeout(timer);
    let paused = false;
    if (!document.hidden) {
      try { paused = show(coreData(await api(URL))).some(item => item.kind === 'paused'); }
      catch (_) { /* Not the owner, or the server is restarting: what is shown stays. */ }
    }
    clearTimeout(timer);
    timer = setTimeout(check, paused ? PAUSED_MS : CHECK_MS);
  }
  function start() {
    document.addEventListener('visibilitychange', () => { if (!document.hidden) check(); });
    if (typeof pageStart === 'undefined') check(); else pageStart.later(check);
  }
  return {visible, show, check, start, CHECK_MS, PAUSED_MS};
})();
if (typeof module !== 'undefined') module.exports = backupNotice;
else if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', backupNotice.start);
else backupNotice.start();
