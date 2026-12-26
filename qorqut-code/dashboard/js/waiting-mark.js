// How many Signoffs and due reminders wait for the owner, as a count on the pane's Focus tab and on the phone's Screens button;
// red when work is waiting on one of them. The Focus strip (js/attention-queue.js) reads its lists only while Focus is on screen,
// so the count has this small read of its own: the first page of Signoffs and the due reminders, once a minute at most while the
// page is visible, and again when the server says a Signoff changed. A failed read keeps the last count.
const waitingMark = (() => {
  const EVERY_MS = 60000, PAGE = 50;
  let count = 0, blocking = false, more = false, timer = null, running = null, again = false;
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
  async function load() {
    const [asked, due] = await Promise.allSettled([signoffs(), remindersOwnerDue()]);
    if (asked.status === 'rejected' && !accessLost(asked.reason)) return;
    const items = asked.status === 'fulfilled' ? asked.value.items : [];
    count = items.length + (due.status === 'fulfilled' ? due.value.length : 0);
    more = asked.status === 'fulfilled' && asked.value.more;
    blocking = items.some(item => !!item.attention?.blocking);
    paint();
  }
  // One read at a time; a change that arrives during it is read once after it.
  function refresh() {
    if (document.hidden) return Promise.resolve();
    if (running) { again = true; return running; }
    running = (async () => { do { again = false; await load().catch(() => {}); } while (again); })()
      .finally(() => { running = null; clearTimeout(timer); timer = setTimeout(refresh, EVERY_MS); });
    return running;
  }
  function start() {
    onChange(['signoffs', 'jobs_routines'], null, () => void refresh());
    onTabBack(() => void refresh());
    return refresh();
  }
  return {start, refresh, paint};
})();
