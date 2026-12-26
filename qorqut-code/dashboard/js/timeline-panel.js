const timelineEsc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[ch]));
function timelineDay(stamp) {
  const [, month, day] = /^\d{4}-(\d\d)-(\d\d)/.exec(String(stamp || '')) || [];
  const name = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][month - 1];
  return name ? `${Number(day)} ${name}` : '';
}
// Undated rows (open questions) sort first.
function timelineSortRows(rows) {
  const time = row => { const at = Date.parse(row.at); return Number.isFinite(at) ? at : Infinity; };
  return rows.sort((a, b) => time(b) - time(a) || b.order - a.order);
}
function timelineJournalRows(data) {
  const entries = data?.entries || [], byId = new Map(entries.map(row => [row.id, row]));
  const quotesOf = row => (row?.sources || []).map(source => source.quote).filter(Boolean);
  const rows = [];
  entries.forEach((row, order) => {
    const {id, created_at: at, text} = row;
    if (row.action === 'remove') {
      if (!byId.has(row.removes_id)) rows.push({id, at, order, text: `Removed an earlier entry${text ? `: ${text}` : ''}`, meta: ['Removed'], quotes: quotesOf(row)});
      return;
    }
    const struck = !!row.removed_by, by = struck ? byId.get(row.removed_by) : null, day = by && timelineDay(by.created_at);
    const meta = [{goal: 'Goal', decision: 'Decision', fact: 'Fact', progress: 'Progress'}[row.kind] || row.kind];
    if (struck) meta.push(`Removed${day ? ` ${day}` : ''}${by?.text ? `: ${by.text}` : ''}`);
    rows.push({id, at, order, text, struck, meta, quotes: [...quotesOf(row), ...quotesOf(by)]});
  });
  (data?.state?.questions || []).forEach((q, order) => rows.push({id: `q:${q.id}`, at: q.created_at || '', order: entries.length + order, text: q.text,
    meta: ['Open question', ...(q.blocking ? ['Blocks work'] : [])], quotes: []}));
  (data?.closed_questions || []).forEach((q, order) => {
    const answered = q.state === 'answered', answer = answered && q.answer_entry_id ? byId.get(q.answer_entry_id) : null;
    rows.push({id: `q:${q.id}`, at: q.closed_at || '', order: -1 - order, text: q.text, meta: [answered ? 'Question answered' : 'Question dropped'],
      notes: answer?.text ? [answer.text] : [], quotes: []});
  });
  return timelineSortRows(rows);
}
// While older pages are still to come: the rows whose place is final, so that later ones only join below them. A row that is not
// an entry waits for the entries around its date, and a removal for the entry it removed.
function timelineRowSettled(data) {
  const entries = data.entries || [];
  const removals = new Set(entries.filter(row => row.action === 'remove').map(row => row.id)), ids = new Set(entries.map(row => row.id));
  const oldest = Math.min(...entries.map(row => Date.parse(row.created_at)).filter(Number.isFinite));
  return row => !removals.has(row.id) && (ids.has(row.id) || !(Date.parse(row.at) <= oldest));
}
function timelineJournalRow(row) {
  const esc = timelineEsc, id = esc(row.id), meta = (row.meta || []).filter(Boolean);
  const evidence = [...(row.notes || []), ...(row.quotes || []).map(quote => `“${quote}”`)];
  const content = `<div class="agent-timeline-copy${row.open ? ' agent-timeline-link' : ''}"${row.open ? ` role="button" tabindex="0" data-tl-open="${id}"` : ''}><p class="agent-timeline-text">${row.struck ? `<s>${esc(row.text)}</s>` : esc(row.text)}</p>${meta.length ? `<p class="agent-timeline-meta">${meta.map(esc).join(' · ')}</p>` : ''}</div>`;
  // These kinds come only from extra(); their section icon replaces the rail dot.
  const section = {signoff: 'signoffs', action: 'actions'}[row.kind];
  const icon = section && typeof T_VIEW_ICON === 'object' && T_VIEW_ICON?.[section];
  const mark = icon ? `<span class="agent-timeline-kind" aria-hidden="true">${icon}</span>` : '';
  const when = typeof acOccurred === 'function' && typeof sjDate === 'function'
    ? acOccurred({occurred: row.at ? {date: sjDate(row.at), precision: 'instant', instant: row.at} : {}}) : timelineDay(row.at);
  return `<li class="agent-timeline-row" data-entry-id="${id}"${mark ? ` data-kind="${esc(row.kind)}"` : ''}>${mark}<time${row.at ? ` datetime="${esc(row.at)}"` : ''}>${esc(when)}</time>${evidence.length
    ? `<details class="agent-timeline-entry"><summary>${content}<span class="agent-timeline-expand">${typeof AGENT_TIMELINE_CHEVRON === 'string' ? AGENT_TIMELINE_CHEVRON : ''}</span></summary><div class="agent-timeline-evidence" aria-label="Evidence">${evidence.map(line => `<p>${esc(line)}</p>`).join('')}</div></details>`
    : content}</li>`;
}
// `host` is a `section.agent-timeline`; `read(args)` answers newest page first; `extra()` rows are {id, at, text, meta, item}, and `open(row)` receives the chosen one.
function timelineJournalMount(host, {read, extra, open: openRow} = {}) {
  let generation = 0, disposed = false, painted = null, extraRows = new Map();
  host.innerHTML = `<div class="agent-timeline-caption"><p role="status" aria-live="polite" data-status>Loading…</p></div>
<div class="agent-timeline-error" hidden><p role="alert"></p><button type="button" class="quiet" data-retry>Retry</button></div>
<div class="agent-timeline-empty" hidden><p class="muted">This timeline is empty. Ordubashy has not filed anything here yet.</p></div>
<ol class="agent-timeline-list" aria-label="Timeline entries, newest first"></ol>`;
  const [status, caption, problem, none, list] = ['[data-status]', '.agent-timeline-caption', '.agent-timeline-error', '.agent-timeline-empty', 'ol']
    .map(selector => host.querySelector(selector));
  const idOf = node => node.closest('[data-entry-id]')?.dataset.entryId;
  // `partial`: older pages are still to come.
  function paint(data, more, partial) {
    extraRows = new Map(more.map(row => [row.id, row]));
    let rows = timelineSortRows([...timelineJournalRows(data), ...more.map((row, index) => ({...row, order: -1000 - index, open: !!openRow}))]);
    if (partial) rows = rows.filter(timelineRowSettled(data));
    const html = rows.map(timelineJournalRow).join('');
    if (painted && html.startsWith(painted)) {
      list.insertAdjacentHTML('beforeend', html.slice(painted.length));
      painted = html;
    } else if (html !== painted) {
      const expanded = new Set([...list.querySelectorAll('details[open]')].map(idOf));
      list.innerHTML = painted = html;
      for (const node of list.querySelectorAll('details')) if (expanded.has(idOf(node))) node.open = true;
    }
    problem.hidden = true;
    list.hidden = caption.hidden = !rows.length && !partial;
    none.hidden = !!rows.length || partial;
    if (!partial) status.textContent = rows.length ? `${rows.length} ${rows.length === 1 ? 'entry' : 'entries'}` : '';
  }
  function failed() {
    painted = null;
    list.innerHTML = status.textContent = '';
    list.hidden = none.hidden = true;
    caption.hidden = problem.hidden = false;
    problem.querySelector('p').textContent = "Couldn't load the timeline. Try again";
  }
  // Resolves when the journal is painted. The first time that is the newest page, and the older ones then join below it one by
  // one. Later reads, and a server that pages oldest first (no `newest` in its answer), read to the end before painting.
  async function refresh() {
    const mine = ++generation, stale = () => disposed || mine !== generation;
    let data, cursor, pages = 1, more = [];
    const left = () => !!cursor && pages < 40;
    const next = async () => {
      const newest = data.newest === true, page = await read({cursor, ...(newest ? {newest} : {})});
      const held = data.entries || [], got = page.entries || [];
      data = {...data, entries: newest ? [...got, ...held] : [...held, ...got]};
      cursor = page.next_cursor;
      pages++;
    };
    const rest = async () => {
      try {
        while (left()) {
          await next();
          if (stale()) return;
          paint(data, more, left());
        }
      } catch { if (!stale()) failed(); }
    };
    try {
      data = await read({newest: true});
      cursor = data?.next_cursor;
      const early = data?.newest === true && painted === null;
      while (!early && left()) await next();
      if (stale()) return;
      if (extra) try { more = await extra() || []; } catch {}
      if (stale()) return;
      paint(data, more, left());
      if (left()) void rest();
    } catch { if (!stale()) failed(); }
  }
  for (const type of ['click', 'keydown']) host.addEventListener(type, event => {
    const key = type === 'keydown';
    if (!key && event.target.closest?.('[data-retry]')) return void refresh();
    const link = event.target.closest?.('[data-tl-open]');
    if (!link || !openRow || key && event.key !== 'Enter' && event.key !== ' ') return;
    if (key) event.preventDefault();
    openRow(extraRows.get(link.dataset.tlOpen));
  });
  return {refresh, dispose() { disposed = true; generation++; host.replaceChildren(); }};
}
