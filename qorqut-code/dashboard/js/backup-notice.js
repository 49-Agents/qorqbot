const backupNotice = (() => {
  const URL = '/root/backup-notices';
  const CHECK_MS = 60000, PAUSED_MS = 5000;
  const closed = new Set();
  let timer = null;
  const all = selector => [...document.querySelectorAll(selector)];
  const visible = (data, hidden = closed) => (Array.isArray(data?.notices) ? data.notices : [])
    .filter(item => typeof item?.id === 'string' && typeof item.text === 'string' && !hidden.has(item.id));
  function show(data) {
    const notices = visible(data), listed = data?.notices || [];
    // A closed pause that ended is told again when it comes back.
    for (const id of closed) if (id.startsWith('paused:') && !listed.some(item => item?.id === id)) closed.delete(id);
    for (const bar of all('.backup-notice'))
      if (!notices.some(({id, text}) => id === bar.dataset.notice && text === bar.dataset.text)) bar.remove();
    // A close that failed because changes were paused stops mattering with the pause.
    if (!listed.some(item => item?.kind === 'paused')) for (const note of all('.backup-notice-problem')) note.hidden = true;
    const shown = new Set(all('.backup-notice').map(bar => bar.dataset.notice));
    for (const item of notices) if (!shown.has(item.id)) document.body.append(card(item));
    return notices;
  }
  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function card({id, text, kind}) {
    const bar = element('div', 'setup-notice backup-notice'), message = element('span', '', text);
    Object.assign(bar.dataset, {notice: id, text});
    bar.setAttribute('role', 'alert');
    const close = element('button'), problem = element('span', 'backup-notice-problem');
    close.type = 'button';
    close.className = 'setup-notice-close';
    close.setAttribute('aria-label', 'Dismiss');
    close.textContent = '×';
    problem.hidden = true;
    problem.setAttribute('role', 'status');
    close.onclick = async () => {
      if (kind === 'paused') { closed.add(id); bar.remove(); return; }
      close.disabled = true; problem.hidden = true;
      try { show(coreData(await post(URL, {close: id}))); }
      catch (error) { problem.textContent = error.message; problem.hidden = false; }
      close.disabled = false;
    };
    message.append(problem);
    bar.append(message, close);
    return bar;
  }
  async function check() {
    if (typeof api !== 'function') return;
    clearTimeout(timer);
    let paused = false;
    if (!document.hidden) {
      try { paused = show(coreData(await api(URL))).some(item => item.kind === 'paused'); }
      catch (_) {}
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
