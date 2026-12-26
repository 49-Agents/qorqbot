// The timeline of a Task or a Project, as a journal: every entry, open question and closed question, newest first.
// Read-only: only Ordubashy writes timelines.
const TIMELINE_MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const TIMELINE_KINDS = {goal: 'Goal', decision: 'Decision', fact: 'Fact', progress: 'Progress'};
const timelineEsc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[ch]));
function timelineDay(stamp) {
  const match = /^\d{4}-(\d\d)-(\d\d)/.exec(String(stamp || ''));
  return match && TIMELINE_MONTHS[Number(match[1]) - 1] ? `${Number(match[2])} ${TIMELINE_MONTHS[Number(match[1]) - 1]}` : '';
}
// The journal, in the look of the rail Timeline page (css/agent-timeline.css): every entry, open question and
// closed question on one line of dots, newest first, the owner's quoted words behind the row's chevron. A removed entry stays on
// its own date, struck, and says when and why it was removed.
const timelineWhen = stamp => typeof acOccurred === 'function' && typeof sjDate === 'function'
  ? acOccurred({occurred: stamp ? {date: sjDate(stamp), precision: 'instant', instant: stamp} : {}}) : timelineDay(stamp);
function timelineJournalRows(data) {
  const entries = data?.entries || [], byId = new Map(entries.map(row => [row.id, row]));
  const quotesOf = row => (row?.sources || []).map(source => source.quote).filter(Boolean);
  const rows = [];
  entries.forEach((row, order) => {
    if (row.action === 'remove') {
      if (!byId.has(row.removes_id)) rows.push({id: row.id, at: row.created_at, order, text: `Removed an earlier entry${row.text ? `: ${row.text}` : ''}`, meta: ['Removed'], quotes: quotesOf(row)});
      return;
    }
    const removed = !!row.removed_by, by = removed ? byId.get(row.removed_by) : null;
    rows.push({id: row.id, at: row.created_at, order, text: row.text, struck: removed,
      meta: [TIMELINE_KINDS[row.kind] || row.kind, ...(removed ? [`Removed${by && timelineDay(by.created_at) ? ` ${timelineDay(by.created_at)}` : ''}${by?.text ? `: ${by.text}` : ''}`] : [])],
      quotes: [...quotesOf(row), ...quotesOf(by)]});
  });
  (data?.state?.questions || []).forEach((q, order) => rows.push({id: `q:${q.id}`, at: q.created_at || '', order: entries.length + order, text: q.text,
    meta: ['Open question', ...(q.blocking ? ['Blocks work'] : [])], quotes: []}));
  (data?.closed_questions || []).forEach((q, order) => {
    const answer = q.state === 'answered' && q.answer_entry_id ? byId.get(q.answer_entry_id) : null;
    rows.push({id: `q:${q.id}`, at: q.closed_at || '', order: -1 - order, text: q.text, meta: [q.state === 'answered' ? 'Question answered' : 'Question dropped'], notes: answer?.text ? [answer.text] : [], quotes: []});
  });
  return timelineSortRows(rows);
}
// Newest first; an open question with no date is current, so it leads.
function timelineSortRows(rows) {
  const time = row => { const at = Date.parse(row.at); return Number.isFinite(at) ? at : Infinity; };
  return rows.sort((a, b) => time(b) - time(a) || b.order - a.order);
}
// While older pages are still to come: the rows whose place is final, so that what comes later only joins below them. A row that is not
// an entry waits until the entries around its date are there, and a removal until the entry it removed is.
function timelineRowSettled(data) {
  const entries = data.entries || [], removals = new Set(entries.filter(row => row.action === 'remove').map(row => row.id)), ids = new Set(entries.map(row => row.id));
  const oldest = Math.min(...entries.map(row => Date.parse(row.created_at)).filter(Number.isFinite));
  return row => !removals.has(row.id) && (ids.has(row.id) || !(Date.parse(row.at) <= oldest));
}
// Signoff and Action rows (the Project reader's extra rows) carry their section's icon on the rail instead of the dot.
const TIMELINE_KIND_ICON = {signoff: 'signoffs', action: 'actions'};
function timelineKindMark(row) {
  const name = TIMELINE_KIND_ICON[row.kind];
  if (!name) return '';
  const icon = typeof T_VIEW_ICON === 'object' && T_VIEW_ICON ? T_VIEW_ICON[name] : '';
  return icon ? `<span class="agent-timeline-kind" aria-hidden="true">${icon}</span>` : '';
}
function timelineJournalRow(row) {
  const chevron = typeof AGENT_TIMELINE_CHEVRON === 'string' ? AGENT_TIMELINE_CHEVRON : '';
  const text = timelineEsc(row.text), meta = (row.meta || []).filter(Boolean), evidence = [...(row.notes || []), ...(row.quotes || []).map(quote => `“${quote}”`)];
  const content = `<div class="agent-timeline-copy${row.open ? ' agent-timeline-link' : ''}"${row.open ? ` role="button" tabindex="0" data-tl-open="${timelineEsc(row.id)}"` : ''}><p class="agent-timeline-text">${row.struck ? `<s>${text}</s>` : text}</p>${meta.length ? `<p class="agent-timeline-meta">${meta.map(timelineEsc).join(' · ')}</p>` : ''}</div>`;
  const mark = timelineKindMark(row);
  return `<li class="agent-timeline-row" data-entry-id="${timelineEsc(row.id)}"${mark ? ` data-kind="${timelineEsc(row.kind)}"` : ''}>${mark}<time${row.at ? ` datetime="${timelineEsc(row.at)}"` : ''}>${timelineEsc(timelineWhen(row.at))}</time>${evidence.length
    ? `<details class="agent-timeline-entry"><summary>${content}<span class="agent-timeline-expand">${chevron}</span></summary><div class="agent-timeline-evidence" aria-label="Evidence">${evidence.map(line => `<p>${timelineEsc(line)}</p>`).join('')}</div></details>`
    : content}</li>`;
}
// Owns one ``section.agent-timeline``. ``read(args)`` is the history read of the item, newest page first; ``refresh`` reads it again.
// ``extra()`` (optional) returns more dated rows ({id, at, text, meta, item}) merged into the same list; a failing read leaves the
// journal as it is. ``open(row)`` (optional) is called when such a row is clicked or activated with Enter or Space.
function timelineJournalMount(host, {read, extra, open: openRow} = {}) {
  let generation = 0, disposed = false, painted = null, extraRows = new Map();
  host.innerHTML = `<div class="agent-timeline-caption"><p role="status" aria-live="polite" data-status>Loading…</p></div>
    <div class="agent-timeline-error" hidden><p role="alert"></p><button type="button" class="quiet" data-retry>Retry</button></div>
    <div class="agent-timeline-empty" hidden><p class="muted">This timeline is empty. Ordubashy has not filed anything here yet.</p></div>
    <ol class="agent-timeline-list" aria-label="Timeline entries, newest first"></ol>`;
  const status = host.querySelector('[data-status]'), caption = host.querySelector('.agent-timeline-caption'), problem = host.querySelector('.agent-timeline-error');
  const none = host.querySelector('.agent-timeline-empty'), list = host.querySelector('ol');
  // `partial`: older pages are still to come.
  function paint(data, more, partial) {
    extraRows = new Map(more.map(row => [row.id, row]));
    const rows = timelineSortRows([...timelineJournalRows(data), ...more.map((row, index) => ({...row, order: -1000 - index, open: !!openRow}))])
      .filter(partial ? timelineRowSettled(data) : () => true), html = rows.map(timelineJournalRow).join('');
    if (painted && html.startsWith(painted)) { list.insertAdjacentHTML('beforeend', html.slice(painted.length)); painted = html; }
    else if (html !== painted) {
      const open = new Set([...list.querySelectorAll('details[open]')].map(node => node.closest('[data-entry-id]')?.dataset.entryId));
      list.innerHTML = painted = html;
      for (const node of list.querySelectorAll('details')) if (open.has(node.closest('[data-entry-id]')?.dataset.entryId)) node.open = true;
    }
    // An empty timeline says so in its own line, in place of the count.
    problem.hidden = true; list.hidden = caption.hidden = !rows.length && !partial; none.hidden = !!rows.length || partial;
    if (!partial) status.textContent = rows.length ? `${rows.length} ${rows.length === 1 ? 'entry' : 'entries'}` : '';
  }
  function failed() {
    painted = null; list.innerHTML = ''; list.hidden = none.hidden = true; caption.hidden = false; status.textContent = '';
    problem.querySelector('p').textContent = "Couldn't load the timeline. Try again"; problem.hidden = false;
  }
  // Resolves when the journal is painted. The first time that is the newest page; the older ones then join below it, one by one. Later
  // reads, and a server that pages oldest first (no `newest` in its answer), read to the end before anything is painted.
  async function refresh() {
    const mine = ++generation, current = () => !disposed && mine === generation;
    let data, cursor, pages = 1, more = [];
    const left = () => !!cursor && pages < 40;
    const next = async () => {
      const page = await read({cursor, ...(data.newest === true ? {newest: true} : {})}), held = data.entries || [], got = page.entries || [];
      data = {...data, entries: data.newest === true ? [...got, ...held] : [...held, ...got]}; cursor = page.next_cursor; pages++;
    };
    const rest = async () => {
      try { while (left()) { await next(); if (!current()) return; paint(data, more, left()); } }
      catch (_) { if (current()) failed(); }
    };
    try {
      data = await read({newest: true}); cursor = data?.next_cursor;
      const early = data?.newest === true && painted === null;
      while (!early && left()) await next();
      if (!current()) return;
      if (extra) { try { more = await extra() || []; } catch (_) { more = []; } }
      if (!current()) return;
      paint(data, more, left());
      if (left()) void rest();
    } catch (_) { if (current()) failed(); }
  }
  host.addEventListener('click', event => {
    if (event.target.closest?.('[data-retry]')) { void refresh(); return; }
    const link = event.target.closest?.('[data-tl-open]');
    if (link && openRow) openRow(extraRows.get(link.dataset.tlOpen));
  });
  host.addEventListener('keydown', event => {
    const link = event.target.closest?.('[data-tl-open]');
    if (link && openRow && (event.key === 'Enter' || event.key === ' ')) { event.preventDefault(); openRow(extraRows.get(link.dataset.tlOpen)); }
  });
  return {refresh, dispose() { disposed = true; generation++; host.replaceChildren(); }};
}
if (typeof window !== 'undefined') Object.assign(window, {timelineJournalMount});
