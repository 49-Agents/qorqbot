const waitingMark = (() => {
  let count = 0, blocking = false, more = false, timer = null, running = null;
  const reads = {signoffs, 'reminders-due': () => remindersOwnerDue()}, results = {}, due = new Set();

  // Only the first page: `more` turns the count into "N+".
  async function signoffs() {
    const data = coreData(await api('/root/signoffs?' + new URLSearchParams({states: 'pending', limit: '50'})));
    if (!Array.isArray(data.items)) throw new Error('Invalid signoff list');
    const waiting = data.items.filter(item => item.state === 'pending' && !(Date.parse(item.attention?.snoozed_until || '') > Date.now()));
    return {items: waiting, more: !!data.next_cursor};
  }
  function markOn(host, wanted) {
    if (!host) return;
    let mark = host.querySelector(':scope > .waiting-count');
    if (!wanted) { mark?.remove(); host.removeAttribute('aria-description'); return; }
    if (!mark) {
      mark = document.createElement('span');
      mark.className = 'waiting-count';
      mark.setAttribute('aria-hidden', 'true');
      host.append(mark);
    }
    mark.textContent = more || count > 99 ? `${Math.min(count, 99)}+` : String(count);
    mark.dataset.blocking = String(blocking);
    host.setAttribute('aria-description', `${mark.textContent} waiting for you${blocking ? ', work is blocked' : ''}`);
  }
  // Without a Focus tab the pane is another agent's: neither it nor its phone button carries a count.
  function paint() {
    const tab = document.querySelector('.agsplit > .agpad > .thead .ttab[data-v="focus"]');
    markOn(tab, count);
    markOn(document.querySelector('[data-phone-work]'), tab ? count : 0);
  }
  async function load(names) {
    await Promise.all(names.map(async name => { [results[name]] = await Promise.allSettled([reads[name]()]); }));
    const asked = results.signoffs, reminders = results['reminders-due'];
    if (asked.status === 'rejected' && !accessLost(asked.reason)) return;
    const {items, more: longer} = asked.status === 'fulfilled' ? asked.value : {items: [], more: false};
    count = items.length + (reminders.status === 'fulfilled' ? reminders.value.length : 0);
    more = longer;
    blocking = items.some(item => !!item.attention?.blocking);
    paint();
  }
  // One read at a time; changes arriving meanwhile cause exactly one more.
  async function drain() {
    do {
      const names = [...due];
      due.clear();
      await load(names).catch(() => {});
    } while (due.size);
    running = null;
    clearTimeout(timer);
    timer = setTimeout(() => void refresh(), 60000);
  }
  // `name`: only that of the two reads changed.
  function refresh(name = null) {
    if (document.hidden) return Promise.resolve();
    for (const one of Object.keys(reads)) if (!name || one === name || !results[one]) due.add(one);
    return running ??= drain();
  }
  function start() {
    const live = typeof liveViews !== 'undefined';
    for (const [name, kind] of [['signoffs', 'signoffs'], ['reminders-due', 'jobs_routines']]) {
      onChange([kind], null, () => { if (!live || !liveViews.fed(name)) void refresh(name); });
      if (live) liveViews.on(name, () => void refresh(name));
    }
    onTabBack(() => void refresh());
    return refresh();
  }
  return {start, refresh, paint};
})();
