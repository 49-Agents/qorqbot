// Ordubashy's read-only view of the Global Context base: a canvas map of everything (context-map.js) or a chart of the most
// linked records (explorer-chart.js), with a list that drops down about the clicked record.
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
// types that stay in lists and never stand on the chart
const CBRAIN_LISTED = new Set(['agent', 'note', 'document', 'table', 'directory', 'event', 'task', 'story', 'thread']);
const CBRAIN_SHOWN = 20, CBRAIN_FOUND = 40, CBRAIN_OPEN = 12, CBRAIN_REFRESH_MS = 60000;
const CBRAIN_KEY = 'qorqut.context.chart';
const CBRAIN_SCOPE = {kind: 'root'};
const cbrainKind = type => CBRAIN_KINDS.find(([, , types]) => types.includes(type))?.[0] ?? 'other';
const cbrainPlain = text => String(text || '').replace(/^#+\s*/gm, '').replace(/[*_`>]/g, '').replace(/\s+/g, ' ').trim();
const cbrainTypeLabel = type => { const words = String(type || 'record').replace(/_/g, ' '); return words[0].toUpperCase() + words.slice(1); };
const cbrainLinks = count => `${count} ${count === 1 ? 'link' : 'links'}`;
// Cuts at a sentence end, else at a word.
function cbrainExcerpt(text, max = 300) {
  if (text.length <= max) return {text, cut: false};
  const part = text.slice(0, max), sentence = Math.max(...['. ', '! ', '? '].map(mark => part.lastIndexOf(mark)));
  if (sentence > max * 0.45) return {text: part.slice(0, sentence + 1), cut: true};
  return {text: part.slice(0, Math.max(part.lastIndexOf(' '), max * 0.5)).replace(/[\s,.;:–-]+$/, '') + '…', cut: true};
}

// The session's copy of the graph; one older than a minute is read again.
let cbrainCache = null, cbrainRefreshing = null;

// records: Map(id -> {id, name, type, kind, links: Map(other id -> what the link says), count}); `count` leaves agents out.
function cbrainStore(data = {}) {
  const records = new Map();
  for (const item of data.nodes || []) {
    if (!item || typeof item.id !== 'string' || records.has(item.id)) continue;
    const type = String(item.type || ''), name = String(item.name || '').trim() || `Unnamed ${cbrainTypeLabel(type).toLowerCase()}`;
    records.set(item.id, {id: item.id, name, type, kind: cbrainKind(type), links: new Map(), count: 0});
  }
  for (const item of data.edges || []) {
    const from = records.get(item?.from), to = records.get(item?.to);
    if (!from || !to || from === to) continue;
    // a name made from both ends says nothing new; its tag may
    const named = String(item.name || '');
    const says = (!named.includes('↔') ? named : item.tag === 'related' ? '' : String(item.tag || '')).replace(/_/g, ' ').trim();
    for (const [a, b] of [[from, to], [to, from]]) {
      if (!a.links.has(b.id)) { a.links.set(b.id, []); if (b.kind !== 'agent') a.count++; }
      const list = a.links.get(b.id);
      if (says && !list.includes(says)) list.push(says);
    }
  }
  return {records, details: new Map(), revision: data.revision ?? null, at: 0};
}

// Each shown record hangs under the most linked one it is linked to, else under the one it shares most records with.
function cbrainChart(store, most = CBRAIN_SHOWN) {
  const {records} = store;
  const shown = [...records.values()].filter(record => record.count && !CBRAIN_LISTED.has(record.type)).sort((a, b) => b.count - a.count).slice(0, most);
  const rank = new Map(shown.map((record, i) => [record.id, i])), nodes = new Map();
  shown.forEach((record, i) => {
    let parent = shown.slice(0, i).find(other => record.links.has(other.id))?.id ?? null;
    if (parent === null) {
      const shared = new Map();
      for (const id of record.links.keys()) {
        if (records.get(id).kind === 'agent') continue;
        for (const other of records.get(id).links.keys()) if (rank.get(other) < i) shared.set(other, (shared.get(other) || 0) + 1);
      }
      parent = [...shared].sort((a, b) => b[1] - a[1] || rank.get(a[0]) - rank.get(b[0]))[0]?.[0] ?? null;
    }
    nodes.set(record.id, {id: record.id, kind: record.kind === 'other' ? 'topic' : record.kind, title: record.name, sub: cbrainLinks(record.count), parent});
  });
  const parents = new Set([...nodes.values()].map(node => node.parent));
  for (const node of nodes.values()) node.big = !node.parent && parents.has(node.id);
  return nodes;
}

async function cbrainLoad(signal) {
  const data = coreData(await pageReadPost('/root/operations/context_overview', {}, signal));
  if (data?.status !== 'ready') {
    const message = data?.status === 'not_initialized' ? 'Context is not set up yet.' : 'Context can’t be read right now.';
    throw Object.assign(new Error(message), {plain: true});
  }
  return {...cbrainStore(data), at: Date.now()};
}
// One record's description, read once per store; null when there is none to read.
async function cbrainDetail(store, id, signal) {
  if (!store.details.has(id)) store.details.set(id, pageReadPost('/root/operations/context_object', {ref: `node:${id}`, history_limit: 1}, signal).then(coreData)
    .then(data => {
      if (data?.status !== 'ready' || !data.object) return null;
      const attributes = data.object.attributes || {};
      const first = key => Array.isArray(attributes[key]) && attributes[key].length ? String(attributes[key][0]) : '';
      return cbrainPlain(first('definition') || data.object.summary || first('body'));
    })
    .catch(error => { store.details.delete(id); throw error; }));
  return store.details.get(id);
}

// `ref` is a "node:<id>" from the address whose list opens once drawn. Returns the teardown function.
function contextBrainMount(host, {isCurrent = () => host.isConnected, ref = ''} = {}) {
  const wanted = ref.startsWith('node:') ? ref.slice(5) : '', reads = new AbortController();
  let kept = {};
  try { kept = JSON.parse(localStorage.getItem(CBRAIN_KEY)) || {}; } catch (_) {}
  let view = kept.view === 'main' ? 'main' : 'all';
  const held = {main: kept.places || null, all: kept.map || null};   // places the owner arranged, per view
  const keep = () => { try { localStorage.setItem(CBRAIN_KEY, JSON.stringify({view, places: held.main, map: held.all})); } catch (_) {} };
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
  const [stage, list, found, note, input, tidy, fitButton, chartHost, mapHost, key] = ['.agexplorer-board', '.agexplorer-list', '.agexplorer-found',
    '.agexplorer-note', 'input[type=search]', '[data-tidy]', '[data-fit]', '.agexplorer-chart', '.cbrain-map', '.cbrain-key'].map(selector => shell.querySelector(selector));
  // `open`: record whose list shows; `at`: chart node it hangs from; `back`: records it was reached through; `facts`: {history, source}
  let store = null, nodes = new Map(), open = null, at = null, back = [], folds = new Map(), more = false, facts = null;
  let dead = false, size = '', drawn = false, lost = false, goal = null, textTimer = 0, textRead = null;
  const live = () => !dead && isCurrent();
  const say = (text, role = 'status') => { note.innerHTML = text ? `<span role="${role}">${esc(text)}</span>` : ''; };
  const status = text => `<p class="agfiles-status">${text}</p>`;
  const placeList = () => { if (open && !list.hidden) board.hang(list, at); };

  const hands = {
    pick: id => open === id ? close() : show(id),
    empty: () => { close(); found.hidden = true; },
    camera: cam => { fitButton.textContent = Math.round(cam.z * 100) + '%'; placeList(); },
    moved: () => {
      held[view] = Object.fromEntries([...board.places()].map(([id, spot]) => [id, [Math.round(spot.x), Math.round(spot.y)]]));
      keep(); tidy.hidden = false; placeList();
    },
    ready: () => {
      if (!live()) return;
      sayState();
      if (!drawn) { board.fit(); drawn = true; }
      if (!goal) return placeList();
      const id = goal;
      goal = null;
      go(id);
    }};
  const charts = {main: explorerChart.board(chartHost, hands), all: contextMap(mapHost, hands)};
  let board = charts[view];
  function sayState() {
    if (lost) say('That record is not in the Context graph.', 'alert');
    else say(!store.records.size ? 'No context yet.' : view === 'main' && !nodes.size ? 'Nothing is linked yet. Search finds every record.' : '');
  }
  function turn(next) {
    view = next; board = charts[view]; drawn = false;
    chartHost.hidden = view !== 'main';
    mapHost.hidden = key.hidden = view !== 'all';
    for (const button of shell.querySelectorAll('[data-view]')) button.setAttribute('aria-pressed', String(button.dataset.view === view));
  }
  function paint({fit = false} = {}) {
    if (!live() || !store) return;
    nodes = cbrainChart(store);
    tidy.hidden = !held[view];
    if (view === 'all') { if (stage.clientWidth) board.show(store, held.all || {}); }
    else sayState();
    if (view === 'main' && stage.clientWidth) {
      board.show(nodes, held.main ? explorerChart.settle(nodes, held.main) : explorerChart.places(nodes, {width: stage.clientWidth, height: stage.clientHeight || 700}));
      if (fit || !drawn) board.fit(false, .5);
      drawn = true;
    }
    if (!open) return;
    if (store.records.has(open)) fill();
    else close();
  }

  const row = (record, said) => `<button type="button" class="agexplorer-row" data-record="${esc(record.id)}"><span class="agexplorer-words"><span class="agexplorer-text">${esc(record.name)}</span>${said ? `<span class="agexplorer-said"><small>${esc(said)}</small></span>` : ''}</span></button>`;
  const fold = (attrs, expanded, label, count = '') => `<button type="button" class="agexplorer-fold" ${attrs} aria-expanded="${expanded}">${agentFilesIcon('chevron')}<span>${label}</span>${count}</button>`;
  function fill() {
    const record = store.records.get(open), scroll = list.querySelector('.agexplorer-rows')?.scrollTop || 0;
    const focus = list.contains(document.activeElement) ? document.activeElement.dataset : {};
    const again = focus.fold ? `[data-fold="${focus.fold}"]` : focus.more !== undefined ? '[data-more]' : focus.facts !== undefined ? '[data-facts]' : '';
    const linked = [...record.links].map(([id, says]) => ({record: store.records.get(id), says}))
      .sort((a, b) => b.record.count - a.record.count || a.record.name.localeCompare(b.record.name));
    // a long list starts as headings; what agents did is always folded
    const section = ([kind, label]) => {
      const rows = linked.filter(entry => entry.record.kind === kind);
      if (!rows.length) return '';
      const expanded = folds.get(kind) ?? (record.count <= CBRAIN_OPEN && kind !== 'agent');
      return `${fold(`data-fold="${kind}"`, expanded, label, `<small>${rows.length}</small>`)}
          ${expanded ? rows.map(entry => row(entry.record, entry.says.join(', '))).join('') : ''}`;
    };
    let text = record.text === undefined ? '<p class="cbrain-text">Loading…</p>' : record.text === null ? '<p class="cbrain-text">The description could not be read.</p>' : '';
    if (record.text) {
      const excerpt = cbrainExcerpt(record.text);
      text = `<p class="cbrain-text">${esc(more ? record.text : excerpt.text)}${excerpt.cut ? ` <button type="button" data-more>${more ? 'Less' : 'More'}</button>` : ''}</p>`;
    }
    const from = store.records.get(back.at(-1));
    list.setAttribute('aria-label', record.name);
    list.innerHTML = `<header><h2>${esc(record.name)}</h2><p>${esc(cbrainTypeLabel(record.type))}, ${cbrainLinks(record.count)}</p>${from ? `<button type="button" data-back title="Back to ${esc(from.name)}">Back</button>` : ''}</header>
      <div class="agexplorer-rows">${text}
        ${CBRAIN_KINDS.map(section).join('')}
        ${record.links.size ? '' : status('Not linked to anything.')}
        ${fold('data-facts', !!facts, 'Sources and history')}<div class="cbrain-facts"></div></div>`;
    paintFacts();
    list.querySelector('.agexplorer-rows').scrollTop = scroll;
    if (again) list.querySelector(again)?.focus({preventScroll: true});
    placeList();
  }
  // `under` is the node to hang from when the record itself is not on the chart.
  function show(id, {under = null, trail = []} = {}) {
    const record = store?.records.get(id);
    if (!record) return;
    // whatever held focus goes away, so the list takes it and Escape still closes it
    const takeFocus = view === 'all' || list.contains(document.activeElement) || found.contains(document.activeElement) || document.activeElement === input;
    open = id; lost = false; back = trail; folds = new Map(); more = false; facts = null;
    at = view === 'all' || nodes.has(id) ? id : nodes.has(under) ? under : [...record.links.keys()].find(other => nodes.has(other)) || null;
    found.hidden = true; list.hidden = false; list.replaceChildren();
    board.pick(at);
    fill();
    if (takeFocus) list.focus({preventScroll: true});
    if (record.text) return;
    const from = store;
    record.text = undefined;
    cbrainDetail(from, id, reads.signal).then(text => { record.text = text; }, error => { if (error?.name !== 'AbortError') record.text = null; })
      .then(() => { if (live() && open === id && store === from) fill(); });
  }
  function close(focus = false) {
    if (!open) return;
    if (focus && at && view === 'main') shell.querySelector(`[data-node="${CSS.escape(at)}"]`)?.focus({preventScroll: true});
    open = at = facts = null; back = []; list.hidden = true; board.pick(null);
  }
  function go(id, options) {
    show(id, options);
    if (at) board.reveal(at, !options);
  }

  // sources and history, drawn with the parts of context-published.js
  function openFacts() {
    const target = `node:${open}`;
    facts = {source: null, history: pubCollection({limit: PUB_LIMITS.history, items: data => data.history.items, pageOf: data => data.history.page, keyOf: entry => entry.event_id,
      read: cursor => pubRead(CBRAIN_SCOPE, 'context_object', {ref: target, history_limit: PUB_LIMITS.history, ...(cursor ? {history_cursor: cursor} : {})}, reads.signal)})};
    readFacts();
  }
  async function readFacts(restart = false) {
    const mine = facts, current = () => live() && facts === mine;
    if (restart) mine.history.restart();
    if (!mine.history.pages) paintFacts();
    await mine.history.load(current);
    if (current()) paintFacts();
  }
  async function readSource(source) {
    const mine = facts, current = () => live() && facts === mine && mine.source === source;
    mine.source = source; source.state = 'reading';
    paintFacts();
    try {
      const data = await pubRead(CBRAIN_SCOPE, 'context_object', {ref: source.ref, history_limit: 1, text_limit: PUB_LIMITS.text,
        ...(source.next ? {text_cursor: source.next} : {})}, reads.signal);
      if (!current()) return;
      if (data.status !== 'ready' || data.object.kind !== 'source') throw new Error('Not a readable source.');
      Object.assign(source, {state: 'ready', title: data.object.title, when: data.object.created_at, withdrawn: data.object.withdrawn,
        text: source.text + (data.content?.text || ''), next: data.content?.next_cursor || null});
    } catch (_) {
      if (!current()) return;
      // read again from the start: the text may have been published anew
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
      pubWireRefs(box, {go() {}, open: target => {
        if (target.startsWith('source:')) readSource({ref: target, text: '', next: null});
        else go(target.slice(5), {under: at, trail: [...back, open]});
      }});
      box.querySelectorAll('.pub-history-more, .pub-history-again').forEach(button => button.onclick = () => { button.disabled = true; readFacts(); });
      box.querySelectorAll('.pub-history-restart').forEach(button => button.onclick = () => readFacts(true));
    }
    placeList();
  }

  // search over names; when none match, the server searches the records' text
  const foundRows = records => records.map(record => row(record, `${cbrainTypeLabel(record.type)}, ${cbrainLinks(record.count)}`)).join('');
  const SEARCH_WORDS = {reading: 'No name matches. Searching the text…', failed: 'No name matches, and the text could not be searched.', done: 'No record matches.'};
  function searchText(query) {
    textTimer = setTimeout(async () => {
      const read = textRead = new AbortController();
      let failed = false, hits = [];
      try {
        const data = await pubRead(CBRAIN_SCOPE, 'context_find', {query, kind: 'node', limit: 8}, read.signal);
        if (data.status === 'ready') hits = data.items.map(item => store.records.get(item.id)).filter(Boolean);
        else failed = true;
      } catch (_) { failed = true; }
      if (live() && textRead === read && !found.hidden)
        found.innerHTML = status(hits.length ? 'No name matches. Found in the text:' : SEARCH_WORDS[failed ? 'failed' : 'done']) + foundRows(hits);
    }, 300);
  }
  function search() {
    const needle = input.value.trim().toLocaleLowerCase();
    clearTimeout(textTimer); textRead?.abort(); textRead = null;
    found.hidden = !needle || !store;
    if (found.hidden) return;
    close();
    const score = name => name === needle ? 0 : name.startsWith(needle) ? 1 : name.split(/\s+/).some(word => word.startsWith(needle)) ? 2 : name.includes(needle) ? 3 : 9;
    const hits = [...store.records.values()].map(record => [score(record.name.toLocaleLowerCase()), record]).filter(([rank]) => rank < 9)
      .sort((a, b) => a[0] - b[0] || b[1].count - a[1].count).map(([, record]) => record);
    const deeper = !hits.length && needle.length >= 3;
    found.innerHTML = foundRows(hits.slice(0, CBRAIN_FOUND)) + (hits.length > CBRAIN_FOUND ? status(`${hits.length - CBRAIN_FOUND} more. Type more to narrow it down.`) : '')
      || status(SEARCH_WORDS[deeper ? 'reading' : 'done']);
    if (deeper) searchText(input.value.trim());
    found.scrollTop = 0;
  }
  input.addEventListener('input', search);
  input.addEventListener('focus', () => { if (found.hidden) search(); });
  input.addEventListener('keydown', event => { if (event.key === 'Enter' && !found.hidden) { event.preventDefault(); found.querySelector('button')?.click(); } });

  shell.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button) return;
    const data = button.dataset;
    if (data.zoom) board.zoomBy(data.zoom === 'in' ? 1.2 : 1 / 1.2);
    else if (data.fit !== undefined) board.fit(true);
    else if (data.tidy !== undefined) {
      held[view] = null; keep(); close();
      if (view === 'all') { board.reset(); drawn = false; }
      paint({fit: true});
    } else if (data.view) {
      if (data.view !== view) { close(); turn(data.view); keep(); paint({fit: true}); }
    } else if (data.retry !== undefined) load();
    else if (data.fold) { folds.set(data.fold, button.getAttribute('aria-expanded') !== 'true'); fill(); }
    else if (data.more !== undefined) { more = !more; fill(); }
    else if (data.facts !== undefined) {
      if (facts) { facts = null; paintFacts(); }
      else openFacts();
      button.setAttribute('aria-expanded', String(!!facts));
    } else if (data.back !== undefined) go(back.at(-1), {under: at, trail: back.slice(0, -1)});
    else if (data.record) go(data.record, found.contains(button) ? undefined : {under: at, trail: [...back, open]});
  });
  shell.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    if (!found.hidden) { input.value = ''; search(); input.focus(); }
    else if (open) close(true);
    else return;
    event.preventDefault(); event.stopPropagation();
  });
  // on a new pane size an untouched chart is laid out again; an arranged one keeps its places
  const observer = new ResizeObserver(() => {
    const next = stage.clientWidth + 'x' + stage.clientHeight, first = !size;
    if (!live() || !stage.clientWidth || next === size) return;
    size = next;
    if (view !== 'all' || !drawn) return paint({fit: !first && !held.main});
    board.fitSize();
    if (open) placeList();
    else board.fit();
  });
  turn(view);
  observer.observe(stage);

  const refresh = () => cbrainRefreshing ||= cbrainLoad(new AbortController().signal)
    .then(next => {
      if (!cbrainCache || next.revision !== cbrainCache.revision) cbrainCache = next;
      else cbrainCache.at = next.at;
      return cbrainCache;
    })
    .finally(() => { cbrainRefreshing = null; });
  function use(next) {
    if (!live() || next === store) return;
    const first = !store;
    if (open && next.records.has(open)) next.records.get(open).text = store?.records.get(open)?.text;
    store = next;
    lost = (first ? !!ref : lost) && !next.records.has(wanted);
    paint();
    if (first && typeof uiSpeed !== 'undefined') uiSpeed.ready('context');
    if (!first || !ref || lost) return;
    if (view === 'main') go(wanted);
    else goal = wanted;
  }
  function load() {
    say('Loading…');
    refresh().then(use, error => {
      if (live()) note.innerHTML = `<span role="alert">${esc(error?.plain ? error.message : 'Context could not be read.')}</span> <button type="button" data-retry>Try again</button>`;
    });
  }
  // a cached copy without the asked-for record may just be older than it
  if (cbrainCache && (!wanted || cbrainCache.records.has(wanted))) use(cbrainCache);
  else load();
  const timer = setInterval(() => { if (live() && store && !document.hidden && Date.now() - cbrainCache.at >= CBRAIN_REFRESH_MS) refresh().then(use, () => {}); }, 5000);
  return () => {
    dead = true;
    clearInterval(timer); clearTimeout(textTimer); textRead?.abort(); reads.abort(); observer.disconnect(); charts.all.dispose();
    host.replaceChildren();
  };
}
if (typeof module !== 'undefined') module.exports = {cbrainStore, cbrainChart, cbrainExcerpt, cbrainKind};
