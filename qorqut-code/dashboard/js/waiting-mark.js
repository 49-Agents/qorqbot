// How many Signoffs and due reminders wait for the owner, as a count on the pane's Focus tab and on the phone's Screens button;
// red when work is waiting on one of them. The Focus strip (js/attention-queue.js) reads its lists only while Focus is on screen,
// so the count has this small read of its own: the first page of Signoffs and the due reminders, once a minute at most while the
// page is visible, and again when the server says a Signoff changed. A failed read keeps the last count.
const waitingMark = (() => {
  const EVERY_MS = 60000, PAGE = 50;
  let count = 0, blocking = false, more = false, timer = null, running = null;
  const reads = {signoffs, 'reminders-due': () => remindersOwnerDue()}, results = {}, due = new Set();   // the results: of the last read of each
  const snoozed = item => Date.parse(item.attention?.snoozed_until || '') > Date.now();
  async function signoffs() {
    const data = coreData(await api('/root/signoffs?' + new URLSearchParams({states: 'pending', limit: String(PAGE)})));
    if (!Array.isArray(data.items)) throw new Error('Invalid signoff list');
    return {items: data.items.filter(item => item.state === 'pending' && !snoozed(item)), more: !!data.next_cursor};
  }
  function markOn(host) {
    if (!host) return;
    let mark = host.querySelector(':scope > .waiting-count');
    if (!count) { mark?.remove(); host.removeAttribute('aria-description'); return; }
    if (!mark) { mark = document.createElement('span'); mark.className = 'waiting-count'; mark.setAttribute('aria-hidden', 'true'); host.append(mark); }
    mark.textContent = more || count > 99 ? `${Math.min(count, 99)}+` : String(count);
    mark.dataset.blocking = String(blocking);
    host.setAttribute('aria-description', `${mark.textContent} waiting for you${blocking ? ', work is blocked' : ''}`);
  }
  // Only a pane with Focus can show what waits, so another agent's pane and its phone button carry no count.
  function paint() {
    const tab = document.querySelector('.agsplit > .agpad > .thead .ttab[data-v="focus"]');
    markOn(tab);
    const phone = document.querySelector('[data-phone-work]');
    if (tab) markOn(phone);
    else if (phone) { phone.querySelector(':scope > .waiting-count')?.remove(); phone.removeAttribute('aria-description'); }
  }
  async function load(names) {
    await Promise.all(names.map(async name => { [results[name]] = await Promise.allSettled([reads[name]()]); }));
    const asked = results.signoffs, reminders = results['reminders-due'];
    if (asked.status === 'rejected' && !accessLost(asked.reason)) return;
    const items = asked.status === 'fulfilled' ? asked.value.items : [];
    count = items.length + (reminders.status === 'fulfilled' ? reminders.value.length : 0);
    more = asked.status === 'fulfilled' && asked.value.more;
    blocking = items.some(item => !!item.attention?.blocking);
    paint();
  }
  // One read at a time; a change that arrives during it is read once after it. `name`: only that of the two changed.
  function refresh(name = null) {
    if (document.hidden) return Promise.resolve();
    for (const one of Object.keys(reads)) if (!name || one === name || !results[one]) due.add(one);
    if (running) return running;
    running = (async () => { do { const names = [...due]; due.clear(); await load(names).catch(() => {}); } while (due.size); })()
      .finally(() => { running = null; clearTimeout(timer); timer = setTimeout(() => void refresh(), EVERY_MS); });
    return running;
  }
  function start() {
    for (const [name, kind] of [['signoffs', 'signoffs'], ['reminders-due', 'jobs_routines']]) {
      onChange([kind], null, () => { if (typeof liveViews === 'undefined' || !liveViews.fed(name)) void refresh(name); });
      if (typeof liveViews !== 'undefined') liveViews.on(name, () => void refresh(name));
    }
    onTabBack(() => void refresh());
    return refresh();
  }
  return {start, refresh, paint};
})();
