// Context graph: Ordubashy's right-pane view of the Global Context base, read-only. "Everything" is a map of every record and link
// (js/context-map.js). "Main" is a chart of the most linked records, each under the bigger one it is linked to, on the Explorer's
// board (js/explorer-chart.js). In both, a click drops down what is known about a record: its text, the records linked to it and,
// when asked, its sources and history.
//
// The whole graph comes from one owner read, context_overview: every record as {id, name, type, degree}, most linked
// first, and every link as {id, from, to, name}. A record's text is read with context_object when it is opened.
const CBRAIN_KINDS = [
  ['person', 'People', ['person']],
  ['company', 'Companies', ['organization', 'company', 'group']],
  ['project', 'Projects', ['project']],
  ['product', 'Products and services', ['product', 'service', 'software', 'application', 'domain', 'repository', 'social_media_account']],
  ['topic', 'Topics', ['topic', 'business_topic', 'business_opportunity', 'campaign']],
  ['note', 'Notes and documents', ['note', 'document', 'table', 'directory']],
  ['other', 'Other', []],
  ['agent', 'Agents', ['agent']],
];
// Records that belong in a list and never stand on the chart themselves.
const CBRAIN_LISTED = new Set(['agent', 'note', 'document', 'table', 'directory', 'event', 'task', 'story', 'thread']);
const CBRAIN_SHOWN = 20, CBRAIN_FOUND = 40, CBRAIN_OPEN = 12;
const CBRAIN_KEY = 'qorqut.context.chart';
const CBRAIN_REFRESH_MS = 60000;
const CBRAIN_SCOPE = {kind: 'root'};   // the published Context the readers of js/context-published.js are asked for
const cbrainKind = type => (CBRAIN_KINDS.find(([, , types]) => types.includes(type)) || CBRAIN_KINDS.find(([key]) => key === 'other'))[0];
const cbrainFirst = (attributes, key) => Array.isArray(attributes?.[key]) && attributes[key].length ? String(attributes[key][0]) : '';
const cbrainPlain = text => String(text || '').replace(/^#+\s*/gm, '').replace(/[*_`>]/g, '').replace(/\s+/g, ' ').trim();
const cbrainTypeLabel = type => { const words = String(type || 'record').replace(/_/g, ' '); return words[0].toUpperCase() + words.slice(1); };
const cbrainLinks = count => `${count} ${count === 1 ? 'link' : 'links'}`;
// An excerpt that ends on a sentence (or failing that a word), never mid-word or mid-date.
function cbrainExcerpt(text, max = 300) {
  if (text.length <= max) return {text, cut: false};
  const part = text.slice(0, max), sentence = Math.max(...['. ', '! ', '? '].map(mark => part.lastIndexOf(mark)));
  if (sentence > max * 0.45) return {text: part.slice(0, sentence + 1), cut: true};
  return {text: part.slice(0, Math.max(part.lastIndexOf(' '), max * 0.5)).replace(/[\s,.;:–-]+$/, '') + '…', cut: true};
}

// The graph read once per page session: reopening the tab draws at once, and a copy older than a minute is read again.
let cbrainCache = null, cbrainRefreshing = null;

// records: Map(id -> {id, name, type, kind, links: Map(other id -> [what the link says]), count}). `count` leaves agents out.
function cbrainStore(data = {}) {
  const records = new Map(), details = new Map();
  for (const item of data.nodes || []) {
    if (!item || typeof item.id !== 'string' || records.has(item.id)) continue;
    const type = String(item.type || '');
    records.set(item.id, {id: item.id, name: String(item.name || '').trim() || `Unnamed ${cbrainTypeLabel(type).toLowerCase()}`, type, kind: cbrainKind(type), links: new Map(), count: 0});
  }
  for (const item of data.edges || []) {
    const from = records.get(item?.from), to = records.get(item?.to);
    if (!from || !to || from === to) continue;
    // A name made from both ends says nothing that the list does not show; its tag may.
    const named = String(item.name || ''), says = (!named.includes('↔') ? named : item.tag === 'related' ? '' : String(item.tag || '')).replace(/_/g, ' ').trim();
    for (const [a, b] of [[from, to], [to, from]]) {
      if (!a.links.has(b.id)) { a.links.set(b.id, []); if (b.kind !== 'agent') a.count++; }
      if (says && !a.links.get(b.id).includes(says)) a.links.get(b.id).push(says);
    }
  }
  return {records, details, revision: data.revision ?? null, at: 0};
}

// What stands on the chart: the most linked records, each under the most linked one it is linked to, or under the one it shares
// the most records with. Returns Map(id -> node).
function cbrainChart(store, most = CBRAIN_SHOWN) {
  const {records} = store;
  const shown = [...records.values()].filter(record => record.count && !CBRAIN_LISTED.has(record.type)).sort((a, b) => b.count - a.count).slice(0, most);
  const rank = new Map(shown.map((record, i) => [record.id, i])), nodes = new Map();
  for (const record of shown) {
    const bigger = id => rank.has(id) && rank.get(id) < rank.get(record.id);
    const direct = [...record.links.keys()].filter(bigger).sort((a, b) => rank.get(a) - rank.get(b))[0], shared = new Map();
    if (!direct) for (const id of record.links.keys()) {
      if (records.get(id).kind === 'agent') continue;
      for (const other of records.get(id).links.keys()) if (bigger(other)) shared.set(other, (shared.get(other) || 0) + 1);
    }
    const parent = direct ?? [...shared].sort((a, b) => b[1] - a[1] || rank.get(a[0]) - rank.get(b[0]))[0]?.[0] ?? null;
    nodes.set(record.id, {id: record.id, kind: record.kind === 'other' ? 'topic' : record.kind, title: record.name, sub: cbrainLinks(record.count), parent});
  }
  for (const node of nodes.values()) node.big = !node.parent && [...nodes.values()].some(other => other.parent === node.id);
  return nodes;
}

// Reads the whole graph into a fresh store with one request.
async function cbrainLoad(signal) {
  const data = coreData(await pageReadPost('/root/operations/context_overview', {}, signal));
  if (data?.status !== 'ready') {
    const error = new Error(data?.status === 'not_initialized' ? 'Context is not set up yet.' : 'Context can’t be read right now.');
    error.plain = true; throw error;
  }
  const store = cbrainStore(data);
  store.at = Date.now();
  return store;
}
// One record's text (definition, else summary, else body), read once per revision. Null when it can't be read.
async function cbrainDetail(store, id, signal) {
  if (store.details.has(id)) return store.details.get(id);
  const pending = pageReadPost('/root/operations/context_object', {ref: `node:${id}`, history_limit: 1}, signal).then(coreData)
    .then(data => {
      if (data?.status !== 'ready' || !data.object) return null;
      const a = data.object.attributes || {};
      return cbrainPlain(cbrainFirst(a, 'definition') || data.object.summary || cbrainFirst(a, 'body'));
    })
    .catch(error => { store.details.delete(id); throw error; });
  store.details.set(id, pending);
  return pending;
}

// ``ref`` is the record an address asks for (``node:<id>``): its list opens once the chart is drawn, and a graph that
// does not hold it says so.
function contextBrainMount(host, {isCurrent = () => host.isConnected, ref = ''} = {}) {
  const wanted = ref.startsWith('node:') ? ref.slice('node:'.length) : '', reads = new AbortController();
  // The view, and per view the places after the owner moved something, are kept in this browser.
  let kept = {};
  try { kept = JSON.parse(localStorage.getItem(CBRAIN_KEY)) || {}; } catch (_) { /* Works without storage. */ }
  let view = kept.view === 'main' ? 'main' : 'all';
  const held = {main: kept.places || null, all: kept.map || null};
  const keep = () => { try { localStorage.setItem(CBRAIN_KEY, JSON.stringify({view, places: held.main, map: held.all})); } catch (_) { /* Works without storage. */ } };
  const shell = document.createElement('section');
  shell.className = 'agfiles agexplorer cbrain';
  shell.setAttribute('aria-label', 'Context graph');
  shell.innerHTML = `<div class="agexplorer-top">${searchField({placeholder: 'Search context', label: 'Search context'})}
      <span class="agexplorer-views" role="group" aria-label="Show"><button type="button" data-view="all">Everything</button><button type="button" data-view="main">Main</button></span></div>
    <div class="agexplorer-board"><div class="agexplorer-list" role="dialog" tabindex="-1" data-chart-ignore hidden></div><div class="agexplorer-found" data-chart-ignore hidden></div>
      <div class="agexplorer-note" data-chart-ignore><span role="status">Loading…</span></div>
      <div class="agexplorer-zoom" data-chart-ignore><button type="button" data-tidy hidden>Tidy up</button><button type="button" data-zoom="out" aria-label="Smaller">−</button><button type="button" data-fit title="Show the whole chart" aria-label="Show the whole chart"></button><button type="button" data-zoom="in" aria-label="Larger">+</button></div>
      <div class="cbrain-key" data-chart-ignore>${CMAP_KEY.map(([look, label]) => `<span class="cbrain-key-${look}">${label}</span>`).join('')}</div>
      <div class="cbrain-map" role="img" aria-label="Every record and its links. Search opens a record."></div><div class="agexplorer-chart"></div></div>`;
  host.replaceChildren(shell);
  const part = name => shell.querySelector(name);
  const stage = part('.agexplorer-board'), list = part('.agexplorer-list'), found = part('.agexplorer-found'), note = part('.agexplorer-note');
  const input = part('input[type=search]'), tidy = part('[data-tidy]'), fitButton = part('[data-fit]');
  // `open` is the record whose list is shown, `at` the node it hangs from, `back` the records it was reached through.
  let store = null, nodes = new Map(), open = null, at = null, back = [], folds = new Map(), more = false, dead = false, size = '', drawn = false, lost = false, goal = null;
  const live = () => !dead && isCurrent();
  const say = (text, role = 'status') => { note.innerHTML = text ? `<span role="${role}">${esc(text)}</span>` : ''; };

  // ---- the chart
  const hands = {
    pick: id => open === id ? close() : show(id),
    empty: () => { close(); found.hidden = true; },
    camera: cam => { fitButton.textContent = Math.round(cam.z * 100) + '%'; placeList(); },
    moved: () => { held[view] = Object.fromEntries([...board.places()].map(([id, spot]) => [id, [Math.round(spot.x), Math.round(spot.y)]])); keep(); tidy.hidden = false; placeList(); },
    ready: () => {
      if (!live()) return;
      sayState();
      if (!drawn) { board.fit(); drawn = true; }
      if (goal) { const id = goal; goal = null; go(id); } else placeList();
    }};
  const charts = {main: explorerChart.board(part('.agexplorer-chart'), hands), all: contextMap(part('.cbrain-map'), hands)};
  let board = charts[view];
  const placeList = () => { if (open && !list.hidden) board.hang(list, at); };
  function sayState() {
    if (lost) say('That record is not in the Context graph.', 'alert');
    else say(!store.records.size ? 'No context yet.' : view === 'main' && !nodes.size ? 'Nothing is linked yet. Search finds every record.' : '');
  }
  function turn(next) {
    view = next; board = charts[view]; drawn = false;
    part('.agexplorer-chart').hidden = view !== 'main'; part('.cbrain-map').hidden = part('.cbrain-key').hidden = view !== 'all';
    for (const button of shell.querySelectorAll('[data-view]')) button.setAttribute('aria-pressed', String(button.dataset.view === view));
  }
  function paint({fit = false} = {}) {
    if (!live() || !store) return;
    nodes = cbrainChart(store);
    tidy.hidden = !held[view];
    if (view === 'all') { if (stage.clientWidth) board.show(store, held.all || {}); } else sayState();
    if (view === 'main' && stage.clientWidth) {
      board.show(nodes, held.main ? explorerChart.settle(nodes, held.main) : explorerChart.places(nodes, {width: stage.clientWidth, height: stage.clientHeight || 700}));
      if (fit || !drawn) board.fit(false, .5);
      drawn = true;
    }
    if (open) { if (store.records.has(open)) fill(); else close(); }
  }

  // ---- the list that drops down: what is known about one record
  function rowsOf(record) {
    const groups = new Map(CBRAIN_KINDS.map(([key]) => [key, []]));
    for (const [id, says] of record.links) groups.get(store.records.get(id).kind).push({record: store.records.get(id), says});
    for (const rows of groups.values()) rows.sort((a, b) => b.record.count - a.record.count || a.record.name.localeCompare(b.record.name));
    return groups;
  }
  const row = (record, said) => `<button type="button" class="agexplorer-row" data-record="${esc(record.id)}"><span class="agexplorer-words"><span class="agexplorer-text">${esc(record.name)}</span>${said ? `<span class="agexplorer-said"><small>${esc(said)}</small></span>` : ''}</span></button>`;
  function fill() {
    const record = store.records.get(open), groups = rowsOf(record), scroll = list.querySelector('.agexplorer-rows')?.scrollTop || 0;
    const focus = list.contains(document.activeElement) ? document.activeElement : null, again = focus?.dataset.fold ? `[data-fold="${focus.dataset.fold}"]` : focus && focus.dataset.more !== undefined ? '[data-more]' : focus && focus.dataset.facts !== undefined ? '[data-facts]' : '';
    const words = record.text ? cbrainExcerpt(record.text) : null, from = store.records.get(back[back.length - 1]);
    // A long list starts as its headings; what agents did is always folded.
    const folded = key => !(folds.get(key) ?? (record.count <= CBRAIN_OPEN && key !== 'agent'));
    list.setAttribute('aria-label', record.name);
    list.innerHTML = `<header><h2>${esc(record.name)}</h2><p>${esc(cbrainTypeLabel(record.type))}, ${cbrainLinks(record.count)}</p>${from ? `<button type="button" data-back title="Back to ${esc(from.name)}">Back</button>` : ''}</header>
      <div class="agexplorer-rows">${words ? `<p class="cbrain-text">${esc(more ? record.text : words.text)}${words.cut ? ` <button type="button" data-more>${more ? 'Less' : 'More'}</button>` : ''}</p>`
          : record.text === undefined ? '<p class="cbrain-text">Loading…</p>' : record.text === null ? '<p class="cbrain-text">The description could not be read.</p>' : ''}
        ${CBRAIN_KINDS.filter(([key]) => groups.get(key).length).map(([key, label]) => `<button type="button" class="agexplorer-fold" data-fold="${key}" aria-expanded="${!folded(key)}">${agentFilesIcon('chevron')}<span>${label}</span><small>${groups.get(key).length}</small></button>
          ${folded(key) ? '' : groups.get(key).map(({record: other, says}) => row(other, says.join(', '))).join('')}`).join('')}
        ${record.links.size ? '' : '<p class="agfiles-status">Not linked to anything.</p>'}
        <button type="button" class="agexplorer-fold" data-facts aria-expanded="${!!facts}">${agentFilesIcon('chevron')}<span>Sources and history</span></button><div class="cbrain-facts"></div></div>`;
    paintFacts();
    list.querySelector('.agexplorer-rows').scrollTop = scroll;
    if (again) list.querySelector(again)?.focus({preventScroll: true});
    placeList();
  }
  // Opens a record's list under its own node, or under `under` when it does not stand on the chart.
  function show(id, {under = null, trail = []} = {}) {
    const record = store?.records.get(id);
    if (!record) return;
    // What was clicked in the list or the search goes away with this, and the map holds no focus, so the list takes it: Escape
    // still closes it.
    const inside = view === 'all' || list.contains(document.activeElement) || found.contains(document.activeElement) || document.activeElement === input;
    open = id; lost = false; back = trail; folds = new Map(); more = false; facts = null;
    at = view === 'all' || nodes.has(id) ? id : nodes.has(under) ? under : [...record.links.keys()].find(other => nodes.has(other)) || null;
    found.hidden = true; list.hidden = false; list.replaceChildren();
    board.pick(at); fill();
    if (inside) list.focus({preventScroll: true});
    if (record.text) return;
    const from = store;
    record.text = undefined;
    cbrainDetail(from, id, reads.signal).then(text => { record.text = text; }, error => { if (error?.name !== 'AbortError') record.text = null; })
      .then(() => { if (live() && open === id && store === from) fill(); });
  }
  function close(focus = false) {
    if (!open) return;
    if (focus && at && view === 'main') part(`[data-node="${CSS.escape(at)}"]`)?.focus({preventScroll: true});
    open = at = facts = null; back = []; list.hidden = true; board.pick(null);
  }
  // ---- where a record came from: its sources and history, read when that part of the list is opened and drawn with the parts of
  // the Context pages (js/context-published.js). A source shows its text in the same place.
  let facts = null;   // the open part: {history, source}
  function openFacts() {
    const ref = `node:${open}`;
    facts = {source: null, history: pubCollection({limit: PUB_LIMITS.history, items: data => data.history.items, pageOf: data => data.history.page, keyOf: entry => entry.event_id,
      read: cursor => pubRead(CBRAIN_SCOPE, 'context_object', {ref, history_limit: PUB_LIMITS.history, ...(cursor ? {history_cursor: cursor} : {})}, reads.signal)})};
    void readFacts();
  }
  async function readFacts(restart = false) {
    const part = facts, here = () => live() && facts === part;
    if (restart) part.history.restart();
    if (!part.history.pages) paintFacts();
    await part.history.load(here);
    if (here()) paintFacts();
  }
  async function readSource(source) {
    const part = facts, here = () => live() && facts === part && part.source === source;
    part.source = source; source.state = 'reading'; paintFacts();
    try {
      const data = await pubRead(CBRAIN_SCOPE, 'context_object', {ref: source.ref, history_limit: 1, text_limit: PUB_LIMITS.text,
        ...(source.next ? {text_cursor: source.next} : {})}, reads.signal);
      if (!here()) return;
      if (data.status !== 'ready' || data.object.kind !== 'source') throw new Error('Not a readable source.');
      Object.assign(source, {state: 'ready', title: data.object.title, when: data.object.created_at, withdrawn: data.object.withdrawn,
        text: source.text + (data.content?.text || ''), next: data.content?.next_cursor || null});
    } catch (_) {
      if (!here()) return;
      // Read again from the start: the text may have been published anew in between.
      Object.assign(source, {state: 'failed', text: '', next: null});
    }
    paintFacts();
  }
  function paintFacts() {
    const box = list.querySelector('.cbrain-facts');
    if (!box) return;
    if (!facts) { box.replaceChildren(); placeList(); return; }
    const {history, source} = facts;
    if (source) {
      const top = box.querySelector('.pub-source-text')?.scrollTop || 0;
      box.innerHTML = `<div class="cbrain-source-head"><button type="button" class="btn-line btn-sm" data-facts-back>Back</button><strong>${esc(source.title || 'Source')}</strong>${source.when ? `<small>${esc(pubWhen(source.when))}</small>` : ''}</div>
        ${source.withdrawn ? '<p class="cbrain-text">This source was removed. What it supported keeps its history.</p>' : ''}
        ${source.text ? `<pre class="pub-source-text" tabindex="0" aria-label="Source text">${esc(source.text)}</pre>` : source.state === 'ready' ? '<p class="cbrain-text">No text is available for this source.</p>' : ''}
        ${source.state === 'ready' && source.next ? `<button type="button" class="btn-line btn-sm" data-facts-more>${PUB_COPY.loadMore}</button>` : ''}`;
      if (source.state !== 'ready') box.append(source.state === 'failed' ? stateBlock('failed', 'Could not read this source.', {run: () => readSource(source)}) : stateBlock('loading', 'Reading the source…'));
      const text = box.querySelector('.pub-source-text');
      if (text) text.scrollTop = top;
      box.querySelector('[data-facts-back]').onclick = () => { facts.source = null; paintFacts(); };
      box.querySelector('[data-facts-more]')?.addEventListener('click', () => readSource(source));
    } else if (history.status !== 'ready') {
      box.replaceChildren(history.error || history.status !== 'idle' ? stateBlock('failed', 'Could not read the sources and history.', {run: () => readFacts(true)})
        : stateBlock('loading', 'Reading sources and history…'));
    } else {
      box.innerHTML = pubEvidenceHtml(history.first.support) + pubHistoryHtml(history, 'item');
      pubWireRefs(box, {go() {}, open: ref => {
        if (ref.startsWith('source:')) void readSource({ref, text: '', next: null});
        else go(ref.slice('node:'.length), {under: at, trail: [...back, open]});
      }});
      box.querySelectorAll('.pub-history-more, .pub-history-again').forEach(button => button.onclick = () => { button.disabled = true; void readFacts(); });
      box.querySelectorAll('.pub-history-restart').forEach(button => button.onclick = () => readFacts(true));
    }
    placeList();
  }
  function go(id, options) {
    show(id, options);
    if (at) board.reveal(at, !options);
  }

  // ---- search, over every record. When no name holds the words, the server looks in the records' text.
  let textTimer = 0, textRead = null;
  const SEARCH_WORDS = {reading: 'No name matches. Searching the text…', failed: 'No name matches, and the text could not be searched.', done: 'No record matches.'};
  const foundRows = records => records.map(record => row(record, `${cbrainTypeLabel(record.type)}, ${cbrainLinks(record.count)}`)).join('');
  function searchText(query) {
    textTimer = setTimeout(async () => {
      const read = textRead = new AbortController(), here = () => live() && textRead === read && !found.hidden;
      let state = 'done', hits = [];
      try {
        const data = await pubRead(CBRAIN_SCOPE, 'context_find', {query, kind: 'node', limit: 8}, read.signal);
        if (data.status === 'ready') hits = data.items.map(item => store.records.get(item.id)).filter(Boolean); else state = 'failed';
      } catch (_) { state = 'failed'; }
      if (here()) found.innerHTML = `<p class="agfiles-status">${hits.length ? 'No name matches. Found in the text:' : SEARCH_WORDS[state]}</p>` + foundRows(hits);
    }, 300);
  }
  function search() {
    const needle = input.value.trim().toLocaleLowerCase();
    clearTimeout(textTimer); textRead?.abort(); textRead = null;
    found.hidden = !needle || !store;
    if (found.hidden) return;
    close();
    const score = name => name === needle ? 0 : name.startsWith(needle) ? 1 : name.split(/\s+/).some(word => word.startsWith(needle)) ? 2 : name.includes(needle) ? 3 : 9;
    const hits = [...store.records.values()].map(record => [score(record.name.toLocaleLowerCase()), record]).filter(([rank]) => rank < 9).sort((a, b) => a[0] - b[0] || b[1].count - a[1].count);
    const deeper = !hits.length && needle.length >= 3;
    found.innerHTML = foundRows(hits.slice(0, CBRAIN_FOUND).map(([, record]) => record))
      + (hits.length > CBRAIN_FOUND ? `<p class="agfiles-status">${hits.length - CBRAIN_FOUND} more. Type more to narrow it down.</p>` : '') || `<p class="agfiles-status">${SEARCH_WORDS[deeper ? 'reading' : 'done']}</p>`;
    if (deeper) searchText(input.value.trim());
    found.scrollTop = 0;
  }
  input.addEventListener('input', search);
  input.addEventListener('focus', () => { if (found.hidden) search(); });
  input.addEventListener('keydown', event => { if (event.key === 'Enter' && !found.hidden) { event.preventDefault(); found.querySelector('button')?.click(); } });

  shell.addEventListener('click', event => {
    const button = event.target.closest('button'), data = button?.dataset;
    if (!button) return;
    if (data.zoom) board.zoomBy(data.zoom === 'in' ? 1.2 : 1 / 1.2);
    else if (data.fit !== undefined) board.fit(true);
    else if (data.tidy !== undefined) { held[view] = null; keep(); close(); if (view === 'all') { board.reset(); drawn = false; } paint({fit: true}); }
    else if (data.view) { if (data.view !== view) { close(); turn(data.view); keep(); paint({fit: true}); } }
    else if (data.retry !== undefined) load();
    else if (data.fold) { folds.set(data.fold, button.getAttribute('aria-expanded') !== 'true'); fill(); }
    else if (data.more !== undefined) { more = !more; fill(); }
    else if (data.facts !== undefined) { if (facts) { facts = null; paintFacts(); } else openFacts(); button.setAttribute('aria-expanded', String(!!facts)); }
    else if (data.back !== undefined) go(back[back.length - 1], {under: at, trail: back.slice(0, -1)});
    else if (data.record) { if (found.contains(button)) go(data.record); else go(data.record, {under: at, trail: [...back, open]}); }
  });
  shell.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    if (!found.hidden) { input.value = ''; search(); input.focus(); } else if (open) close(true); else return;
    event.preventDefault(); event.stopPropagation();
  });
  // Another size of the pane: a chart nobody moved is laid out for it, and one that was moved keeps its places.
  const observer = new ResizeObserver(() => {
    const now = stage.clientWidth + 'x' + stage.clientHeight, first = !size;
    if (!live() || !stage.clientWidth || now === size) return;
    size = now;
    if (view === 'all' && drawn) { board.fitSize(); if (open) placeList(); else board.fit(); } else paint({fit: !first && !held.main});
  });
  turn(view);
  observer.observe(stage);

  // ---- data: the session copy if there is one, then what changed since, once a minute while the graph is on screen
  const refresh = () => cbrainRefreshing ||= cbrainLoad(new AbortController().signal)
    .then(next => { if (!cbrainCache || next.revision !== cbrainCache.revision) cbrainCache = next; else cbrainCache.at = next.at; return cbrainCache; })
    .finally(() => { cbrainRefreshing = null; });
  function use(next) {
    if (!live() || next === store) return;
    const first = !store;
    // The text of the open record stays until it is read again.
    if (open && next.records.has(open)) next.records.get(open).text = store?.records.get(open)?.text;
    store = next; lost = first ? !!ref && !next.records.has(wanted) : lost && !next.records.has(wanted);
    paint();
    if (first && typeof uiSpeed !== 'undefined') uiSpeed.ready('context');
    if (first && ref && !lost) { if (view === 'main') go(wanted); else goal = wanted; }
  }
  function load() {
    say('Loading…');
    refresh().then(use, error => {
      if (live()) note.innerHTML = `<span role="alert">${esc(error?.plain ? error.message : 'Context could not be read.')}</span> <button type="button" data-retry>Try again</button>`;
    });
  }
  // A copy without the record asked for may be older than the record, so the graph is read again before saying so.
  if (cbrainCache && (!wanted || cbrainCache.records.has(wanted))) use(cbrainCache); else load();
  const timer = setInterval(() => { if (live() && store && !document.hidden && Date.now() - cbrainCache.at >= CBRAIN_REFRESH_MS) refresh().then(use, () => {}); }, 5000);
  return () => { dead = true; clearInterval(timer); clearTimeout(textTimer); textRead?.abort(); reads.abort(); observer.disconnect(); charts.all.dispose(); host.replaceChildren(); };
}
if (typeof module !== 'undefined') module.exports = {cbrainStore, cbrainChart, cbrainExcerpt, cbrainKind};
