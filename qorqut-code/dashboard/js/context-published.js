// Read-only views of the published Context graph, for a {kind: 'root'} or {kind: 'project', id} scope. Pages are bound to the
// revision of their first page; only returned cursors are followed.
const PUB_LIMITS = Object.freeze({home: 30, find: 50, expand: 50, history: 10, text: 16000});
const PUB_REF_RE = /^(node|edge|source):[a-z0-9]{5}$/;
const pubRefKind = ref => typeof ref === 'string' && PUB_REF_RE.test(ref) ? ref.slice(0, ref.indexOf(':')) : null;
let pubMountGeneration = 0;

// Closed response schemas: an unknown field is refused, so a field the server adds must be added here.
const pubCheck = (() => {
  const plain = v => v !== null && typeof v === 'object' && !Array.isArray(v);
  const string = v => typeof v === 'string', bool = v => typeof v === 'boolean';
  const count = v => Number.isSafeInteger(v) && v >= 0, positive = v => Number.isSafeInteger(v) && v >= 1;
  const re = pattern => v => typeof v === 'string' && pattern.test(v);
  const list = check => v => Array.isArray(v) && v.every(check);
  const oneOf = (...allowed) => v => allowed.includes(v);
  const either = (...checks) => v => checks.some(check => check(v));
  const nullable = check => either(oneOf(null), check);
  const shape = (required, optional = {}) => v => plain(v) && Object.keys(required).every(key => Object.hasOwn(v, key)) &&
    Object.keys(v).every(key => Object.hasOwn(required, key) ? required[key](v[key]) : Object.hasOwn(optional, key) && optional[key](v[key]));
  const id = re(/^[a-z0-9]{5}$/), commit = re(/^([0-9a-f]{40}|[0-9a-f]{64})$/), commits = list(commit);
  const refOf = kind => re(new RegExp(`^${kind}:[a-z0-9]{5}$`));
  const item = (kind, fields, optional) => shape({kind: oneOf(kind), id, ref: refOf(kind), ...fields}, optional);
  const attributes = v => plain(v) && Object.values(v).every(list(member => ['string', 'number', 'boolean'].includes(typeof member)));
  const mode = oneOf('GENERAL', 'OPERATIONAL_ACTION'), operation = oneOf('add', 'edit', 'remove');
  const record = {summary: string, attributes};
  const endpoint = item('node', {summary: nullable(string), truncated: bool});
  const ends = {from: endpoint, to: endpoint};
  const node = item('node', {...record, truncated: bool});
  const relationship = item('edge', {...record, ...ends, truncated: bool}, {direction: oneOf('out', 'in', 'self'), depth: positive});
  const note = item('note', {text: string, truncated: bool, subject_count: count});
  const origin = {title: string, source_kind: string, origin: string, origin_ref: nullable(string), created_at: nullable(string)};
  const sourceSummary = shape({id, ref: refOf('source'), ...origin});
  const source = item('source', {...origin, input_mode: mode, withdrawn: bool, excerpt: nullable(string), truncated: bool});
  const homeNode = item('node', {...record, truncated: bool, relationship_count: count, relationships: list(relationship), relationships_truncated: bool});
  const page = shape({limit: positive, returned: count, has_more: bool, next_cursor: nullable(string)}, {window_exhausted: bool});
  const stored = nullable(either(shape({kind: oneOf('node', 'edge'), id: string, ref: string, ...record}, {from_id: string, to_id: string}),
    item('note', {text: string, objects: list(plain)})));
  const event = {event_id: id, commit, recorded_at: string, input_mode: mode};
  const counted = entry => shape({count, items: list(entry), truncated: bool});
  const support = counted(shape({...event, source: sourceSummary}));
  const development = shape({date: either(string, Number.isSafeInteger), description: string, citations: commits});
  const history = entry => shape({total: count, items: list(shape({...event, operation, ...entry})), page});
  const changes = history({explanation: string, citations: commits, support_after: commits, developments: list(development), source: sourceSummary, before: stored, after: stored});
  const ready = (fields, optional) => shape({status: oneOf('ready'), revision: commit, ...fields}, optional);
  const unavailable = shape({status: oneOf('not_initialized', 'unavailable'), revision: oneOf(null), reason: shape({code: string, message: string})});
  const objects = {
    node: ready({object: item('node', record), relationship_count: count, relationships: list(relationship), relationships_truncated: bool, support, history: changes}),
    edge: ready({object: item('edge', {...record, ...ends}), support, history: changes}),
    source: ready({object: item('source', {...origin, input_mode: mode, operation, withdrawn: bool}),
      content: nullable(shape({text: string, offset: count, limit: positive, total_characters: count, has_more: bool, next_cursor: nullable(string)})),
      supports: counted(either(node, relationship, note)), history: history({change_count: count})}),
  };
  const schemas = {
    context_home: ready({empty: bool, totals: shape({nodes: count, edges: count, sources: count, events: count}), personal_context: nullable(plain), nodes: list(homeNode), page}),
    context_find: ready({query: string, match: oneOf('all_words', 'any_word', 'browse'), items: list(either(node, relationship, note, source)), page},
      {near_spellings: plain, left_out: list(plain)}),
    context_expand: ready({origin: node, depth: oneOf(1, 2, 3), direction: oneOf('out', 'in', 'both'), total: count, relationships: list(relationship), page}),
    context_object: v => plain(v) && plain(v.object) && Object.hasOwn(objects, v.object.kind) && objects[v.object.kind](v),
  };
  return (name, data) => {
    if (data?.status === 'ready' ? schemas[name]?.(data) : unavailable(data)) return data;
    throw Object.assign(new Error('The Context reader returned a response that does not match the published graph contract.'), {code: 'invalid_response'});
  };
})();

async function pubRead(scope, operation, args, signal) {
  const base = scope?.kind === 'root' ? '/root' : scope?.kind === 'project' && scope.id ? `/project/${encodeURIComponent(scope.id)}` : null;
  if (!base) throw new Error('A global or project Context scope is required');
  return pubCheck(operation, coreData(await pageReadPost(`${base}/operations/${operation}`, args, signal)));
}

// One paged list. A refused page records a visible, recoverable error and keeps the pages already accepted.
function pubCollection({read, items, pageOf, keyOf, limit, verify}) {
  const blank = () => ({items: [], revision: null, status: 'idle', cursor: null, hasMore: false, exhausted: false, error: null, loading: false,
    total: null, pages: 0, first: null, seenKeys: new Set(), seenCursors: new Set()});
  const c = {...blank(), epoch: 0};
  const integrity = message => Object.assign(new Error(message), {integrity: true});
  c.fresh = () => pubCollection({read, items, pageOf, keyOf, limit, verify});
  // A new epoch supersedes outstanding requests: their results and cleanup are ignored.
  c.invalidate = () => { c.epoch++; c.loading = false; };
  c.adopt = next => {
    for (const key of [...Object.keys(blank()), 'last']) c[key] = next[key];
    c.error = null;
    c.invalidate();
  };
  c.restart = () => { Object.assign(c, blank()); c.epoch++; };
  c.apply = (data, used) => {
    if (data.status !== 'ready') {
      if (used) throw integrity('The published Context stopped being readable while paging; the pages already loaded are kept.');
      c.status = data.status;
      return;
    }
    if (used && data.revision !== c.revision) throw integrity('The Context was published again while paging. Earlier pages are kept; restart to read the new publication.');
    const rows = items(data), page = pageOf(data), {has_more: more, next_cursor: next} = page;
    if (page.returned !== rows.length || page.limit !== limit) throw integrity('A page did not match the size that was requested.');
    if (more !== (next !== null) || (more && !rows.length)) throw integrity('A page offered an unusable continuation.');
    if (more && (next === used || c.seenCursors.has(next))) throw integrity('A page repeated a cursor that did not advance.');
    verify?.(data, c, used);
    const keys = rows.map(keyOf);
    if (new Set(keys).size !== keys.length || keys.some(key => c.seenKeys.has(key))) throw integrity('A page repeated records that were already loaded.');
    keys.forEach(key => c.seenKeys.add(key));
    if (used) c.seenCursors.add(used);
    Object.assign(c, {revision: data.revision, status: 'ready', pages: c.pages + 1, items: c.items.concat(rows), hasMore: more, cursor: next,
      exhausted: page.window_exhausted === true, last: data});
    if (!used) c.first = data;
  };
  c.load = async live => {
    if (c.loading) return;
    if (!live()) { c.aborted = true; return; }
    const used = c.cursor, epoch = c.epoch, superseded = () => epoch !== c.epoch || !live();
    c.loading = true; c.error = null;
    try {
      const data = await read(used);
      if (superseded()) c.aborted = true;
      else c.apply(data, used);
    } catch (error) {
      if (superseded()) c.aborted = true;
      else c.error = error;
    } finally { if (epoch === c.epoch) c.loading = false; }
  };
  // Re-reads the loaded pages into a candidate that replaces this list only when complete; lost access clears it.
  c.refresh = async live => {
    const epoch = ++c.epoch, next = c.fresh(), current = () => epoch === c.epoch && live();
    c.loading = true;
    try {
      await pubWalk(next, Math.max(1, c.pages), current);
      if (!current()) return;
      const {error} = next;
      if (!error) return c.adopt(next);
      if (accessLost(error) || sourceGone(error)) c.restart();
      else error.refresh = true;
      c.error = error;
    } finally { if (epoch === c.epoch) c.loading = false; }
  };
  // Paints the list into `host` and wires load more, retry and refresh; `ready()` is the body once a page was read.
  c.mount = ({host, nav, live, waiting, ready, wrap, locks}) => {
    const controls = () => host.querySelectorAll('.pub-restart, .pub-retry, .pub-refresh');
    const paint = () => {
      if (!live()) return;
      const body = c.status === 'ready' ? ready() : c.status !== 'idle' ? pubUnavailableHtml(c.status)
        : c.error ? pubErrorHtml(c.error) : `<p class="empty pad" role="status">${waiting}</p>`;
      pubSet(host, wrap(body), c.error && c.status === 'ready' ? pubErrorHtml(c.error) : '');
      pubWireRefs(host, nav);
      host.querySelectorAll('.pub-more, .pub-again').forEach(b => b.onclick = load);
      controls().forEach(b => { b.onclick = reload; if (locks) b.disabled = c.loading; });
    };
    async function load() {
      if (c.loading) return;
      paint();
      await c.load(live);
      paint();
    }
    async function reload() {
      if (c.status === 'idle' && !c.items.length) { c.restart(); return load(); }
      if (locks) controls().forEach(b => { b.disabled = true; });
      await c.refresh(live);
      paint();
    }
    host._pubHtml = null;
    load();
  };
  return c;
}
// Loads `candidate` until it holds `target` pages or ends.
async function pubWalk(candidate, target, live) {
  while (live() && !candidate.aborted && !candidate.error && (!candidate.pages || (candidate.hasMore && candidate.pages < target))) {
    await candidate.load(live);
    if (candidate.status !== 'ready') break;
  }
}
// `html` holds an empty .pub-errslot, so that an error comes and goes without rebuilding the content.
const PUB_ERRSLOT = '<div class="pub-errslot"></div>';
function pubSet(host, html, errorHtml = '') {
  if (host._pubHtml !== html || !host.firstElementChild) host.innerHTML = host._pubHtml = html;
  const slot = host.querySelector('.pub-errslot');
  if (slot && slot._html !== errorHtml) slot.innerHTML = slot._html = errorHtml;
}
// a failed continuation hides the control that failed; a failed refresh keeps it
const pubContinues = (collection, cls) => collection.hasMore && !(collection.error && !collection.error.refresh)
  ? `<button type="button" class="btn-line btn-sm ${cls}">${PUB_COPY.loadMore}</button>` : '';

// A node whose attributes classify it as a person, else null.
function pubPerson(item) {
  const types = item?.attributes?.basic_entity_type;
  if (item?.kind !== 'node' || !Array.isArray(types) || !types.includes('person')) return null;
  const joined = key => (item.attributes[key] || []).filter(v => typeof v === 'string' && v.trim()).join(' · ');
  return {...item, name: joined('name') || item.summary || 'Person', role: joined('role'), org: joined('org')};
}

const PUB_COPY = {loadFailed: 'Could not load this.', changed: 'Context has changed since this was opened.', more: 'There is more', loadMore: 'Load more', again: 'Try again', reload: 'Reload'};
const pubNeutral = {node: 'Item', edge: 'Relationship', source: 'Source', note: 'Note'};
const pubWhen = value => /^\d{4}-\d{2}-\d{2}$/.test(value) ? sjDayLabel(value, {year: 'numeric'}) : sjDateTime(value) || String(value ?? '');
const pubName = (text, kind) => text == null || text === '' ? pubNeutral[kind] : text;
// refs are only ever carried in data attributes, never shown
const pubRefButton = (ref, label) => `<button type="button" class="pub-ref chip go" data-pub-ref="${esc(ref)}">${esc(label)}</button>`;
const pubAttributes = attributes => {
  const chips = Object.entries(attributes || {}).map(([name, members]) =>
    `<span class="chip pub-attr"><b>${esc(name)}</b>${members.length ? esc(members.map(String).join(', ')) : '—'}</span>`);
  return chips.length ? `<div class="chips pub-attrs">${chips.join('')}</div>` : '';
};

function pubEdgeLine(edge, focusRef = null) {
  const end = e => e.ref === focusRef ? `<span class="pub-self">${esc(pubName(e.summary, 'node'))}</span>` : pubRefButton(e.ref, pubName(e.summary, 'node'));
  return `<div class="card n pub-edge" data-pub-edge="${esc(edge.ref)}"><div class="ct"><span class="kd">Relationship</span>
    <span class="tt">${end(edge.from)} <span class="pub-arrow" aria-hidden="true">→</span> ${end(edge.to)}</span></div>
    <div class="cb">${esc(edge.summary)}</div>${pubAttributes(edge.attributes)}</div>`;
}

// A search hit or supported record; `home` gives a node its "Most connected" card.
function pubFindCard(item, home) {
  const truncated = item.truncated ? ` <small class="pub-trunc">${PUB_COPY.more}</small>` : '';
  const open = name => `<span class="tt"><button type="button" class="pub-open" data-pub-ref="${esc(item.ref)}">${esc(pubName(name, item.kind))}</button></span>`;
  const card = (cls, data, kind, title, ...rest) => `<article class="card n ${cls}"${data}><div class="ct"><span class="kd">${kind}</span>${title && `
    ${title}`}</div>
    ${rest.join('\n    ')}</article>`;
  const data = name => ` data-pub-${name}="${esc(item.ref)}"`;
  if (item.kind === 'source') return card('pub-source', data('source'), `Source${item.withdrawn ? ' · Removed' : ''}`, open(item.title),
    item.excerpt ? `<div class="cb">${esc(item.excerpt)}${truncated}</div>` : '');
  if (item.kind === 'note') return card('pub-note', '', 'Note', '', `<div class="cb">${esc(item.text)}${truncated}</div>`);
  if (item.kind === 'edge') return card('pub-edge-result', data('result'), 'Relationship', open(item.summary),
    `<div class="cs">${pubRefButton(item.from.ref, pubName(item.from.summary, 'node'))} → ${pubRefButton(item.to.ref, pubName(item.to.summary, 'node'))}</div>`, pubAttributes(item.attributes));
  if (!home) return card('pub-node', data('result'), 'Item', open(item.summary), pubAttributes(item.attributes));
  const total = item.relationship_count, more = item.relationships_truncated || total > (item.relationships || []).length;
  return card('pub-node', data('node'), 'Item', open(item.summary),
    `<div class="cs">${total} relationship${total === 1 ? '' : 's'}${more ? ` · <span class="pub-trunc">${PUB_COPY.more}</span>` : ''}</div>`, pubAttributes(item.attributes));
}

function pubUnavailableHtml(status) {
  const absent = status === 'not_initialized';
  return `<div class="empty${absent ? '' : ' bad'} pub-state" data-pub-state="${absent ? 'not_initialized' : 'unavailable'}" role="${absent ? 'status' : 'alert'}"><strong>${absent ? 'Nothing has been added to Context yet.' : PUB_COPY.loadFailed}</strong>
    <button type="button" class="btn-line btn-sm pub-retry">${PUB_COPY.again}</button></div>`;
}
// The button's class is prefix + action: an integrity error (Context moved) or failed refresh restarts, anything else retries.
function pubErrorHtml(error, prefix = 'pub-', action = error.integrity || error.refresh ? 'restart' : 'again', pad = '  ') {
  return `<div class="bad pub-error" role="alert" data-pub-error="${error.integrity ? 'integrity' : 'transient'}">
${pad}${error.integrity ? PUB_COPY.changed : PUB_COPY.loadFailed} <button type="button" class="btn-line btn-sm ${prefix}${action}">${error.integrity ? PUB_COPY.reload : PUB_COPY.again}</button></div>`;
}

// One mount: `live()` turns false once another view replaced it or its route was left.
function pubLive(host, scope, nav) {
  const generation = ++pubMountGeneration, signal = pageReads.signal;
  const live = () => generation === pubMountGeneration && host.isConnected && !signal.aborted && (!nav.current || nav.current());
  const read = (operation, args) => pubRead(scope, operation, args, signal);
  const paged = (operation, args, limit, items, keyOf, verify, pageOf = data => data.page, cursorKey = 'cursor') =>
    pubCollection({limit, items, pageOf, keyOf, verify, read: cursor => read(operation, {...args, ...(cursor ? {[cursorKey]: cursor} : {})})});
  return {live, read, paged};
}
function pubWireRefs(root, nav) {
  root.querySelectorAll('[data-pub-ref]').forEach(button => button.onclick = event => {
    event.stopPropagation();
    nav.open(button.dataset.pubRef);
  });
  root.querySelectorAll('[data-pub-go]').forEach(link => link.onclick = () => nav.go(link.dataset.pubGo));
}

function pubMountHome(host, scope, nav) {
  const {live, paged} = pubLive(host, scope, nav);
  const collection = paged('context_home', {limit: PUB_LIMITS.home}, PUB_LIMITS.home, data => data.nodes, node => node.ref);
  const total = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
  host.innerHTML = '<p class="empty pad" role="status">Loading…</p>';
  collection.mount({host, nav, live, waiting: 'Loading…', locks: true,
    wrap: body => `<section class="pub-view pub-home" aria-label="Shared Context"><div class="crumbs"><span class="cur">${esc(nav.homeLabel)}</span></div>${body}</section>`,
    ready: () => {
      const {totals, empty} = collection.first || collection.last;
      return `<div class="th"><h2>Shared Context</h2></div>
        <div class="meta pub-totals">${total(totals.nodes, 'item')} · ${total(totals.edges, 'relationship')} · ${total(totals.sources, 'source')}</div>
        ${empty ? '<div class="empty pub-state" data-pub-state="empty" role="status">Nothing has been added to Context yet.</div>' : `
        <div class="sec"><div class="sh">Most connected</div>
        <div class="cards">${collection.items.map(node => pubFindCard(node, true)).join('')}</div>${pubContinues(collection, 'pub-more')}</div>`}
        ${PUB_ERRSLOT}<p class="cs"><button type="button" class="btn-line btn-sm pub-refresh">Refresh</button></p>`;
    }});
}

function pubMountSearch(host, scope, query, nav) {
  const {live, paged} = pubLive(host, scope, nav);
  const collection = paged('context_find', {query, limit: PUB_LIMITS.find}, PUB_LIMITS.find, data => data.items, item => item.ref,
    data => { if (data.query !== query) throw Object.assign(new Error('The search results were for a different query.'), {integrity: true}); });
  collection.mount({host, nav, live, waiting: 'Searching…',
    wrap: body => `<section class="pub-view sec ctx-search-results"><div class="sh">Search: ${esc(query)}${collection.hasMore ? ` <span class="stamp">${PUB_COPY.more}</span>` : ''}</div>${body}</section>`,
    ready: () => `<div class="cards">${collection.items.map(item => pubFindCard(item)).join('') || '<div class="empty pub-state" data-pub-state="no-results">No results.</div>'}</div>
      ${pubContinues(collection, 'pub-more')}
      ${collection.exhausted ? `<div class="pub-window" role="status">${PUB_COPY.more}. Narrow the search to see more.</div>` : ''}
      ${PUB_ERRSLOT}`});
}

// A bounded window onto the published graph, grown page by page.
function pubMountGraph(host, scope, nav, {storageKey, caption}) {
  const {live, paged} = pubLive(host, scope, nav);
  const collection = paged('context_home', {limit: PUB_LIMITS.home}, PUB_LIMITS.home, data => data.nodes, node => node.ref);
  host.innerHTML = `<section class="global-context-base global-context-graph pub-view" aria-label="Context graph">
    <div class="global-context-graph-status"><div class="global-context-base-status pub-graph-status" role="status">Loading…</div>
      <button type="button" class="btn-line btn-sm pub-more" hidden>${PUB_COPY.loadMore}</button>
      <button type="button" class="btn-line btn-sm global-context-base-reload pub-refresh" hidden>Refresh</button></div>
    <div class="pub-graph-notes" role="status"></div><div class="global-context-graph-host"></div></section>`;
  const [status, more, refresh, notes, graphHost] = ['.pub-graph-status', '.pub-more', '.pub-refresh', '.pub-graph-notes', '.global-context-graph-host']
    .map(selector => host.querySelector(selector));
  let signature = null;
  const clear = () => { ctxClearGraph(); graphHost.replaceChildren(); signature = null; };
  const offer = label => { more.hidden = false; more.textContent = label; };
  const paint = () => {
    if (!live()) return;
    const {error} = collection;
    notes.replaceChildren(); more.hidden = true; refresh.hidden = false; refresh.disabled = collection.loading;
    if (collection.status === 'idle') {
      clear(); refresh.hidden = true;
      status.textContent = error ? PUB_COPY.loadFailed : 'Loading…';
      if (error) { offer(PUB_COPY.again); status.dataset.pubError = 'transient'; }
      else delete status.dataset.pubError;
      return;
    }
    if (collection.status !== 'ready') {
      clear(); refresh.hidden = true;
      status.innerHTML = pubUnavailableHtml(collection.status);
      status.querySelector('.pub-retry').onclick = reload;
      return;
    }
    const {totals, empty} = collection.first || collection.last;
    if (empty) {
      clear();
      status.textContent = 'Nothing has been added to Context yet.';
      status.dataset.pubState = 'empty';
      return;
    }
    delete status.dataset.pubState;
    const model = contextPublishedGraphModel(collection.items);
    const items = n => `${n} item${n === 1 ? '' : 's'}`;
    model.countLabel = (objects, connections) => `${items(objects)} · ${connections} connection${connections === 1 ? '' : 's'}`;
    status.textContent = collection.hasMore || model.loadedNodes < totals.nodes ? `${model.loadedNodes} of ${totals.nodes} items shown · ${PUB_COPY.more}` : items(totals.nodes);
    if (collection.items.some(node => node.relationships_truncated)) notes.textContent = `${PUB_COPY.more}: some items have more connections than are shown. Open an item for the rest.`;
    if (error) {
      const message = document.createElement('div');
      message.className = 'bad pub-error';
      message.setAttribute('role', 'alert');
      message.dataset.pubError = error.integrity ? 'integrity' : 'transient';
      message.textContent = error.integrity ? PUB_COPY.changed : PUB_COPY.loadFailed;
      notes.append(message);
      offer(error.integrity ? PUB_COPY.reload : PUB_COPY.again);
    } else if (collection.hasMore) offer(PUB_COPY.loadMore);
    // unchanged data keeps the mounted graph; a new one restores its view from storageKey
    const next = JSON.stringify([collection.items, totals]);
    if (next === signature && _ctxGraph && graphHost.firstChild) return;
    signature = next;
    ctxClearGraph();
    _ctxGraph = contextGraph(graphHost, model.graph, {knowledgeGraph: model, storageKey, caption,
      onOpen: node => { const ref = node.item?.ref; if (ref) nav.open(ref); }});
  };
  async function load() {
    if (collection.loading) return;
    more.disabled = true;
    await collection.load(live);
    more.disabled = false;
    paint();
    if (live() && collection.status === 'ready' && typeof uiSpeed !== 'undefined') uiSpeed.ready('context');
  }
  async function reload() {
    if (collection.status === 'idle' && !collection.items.length) { collection.restart(); paint(); return load(); }
    more.disabled = refresh.disabled = true;
    await collection.refresh(live);
    more.disabled = false;
    paint();
  }
  more.onclick = () => { if (collection.error?.integrity || collection.error?.refresh) reload(); else load(); };
  refresh.onclick = reload;
  load();
}

function pubStoredHtml(label, stored) {
  const box = body => `<div class="pub-stored" data-pub-stored="${label}"><b>${label}:</b> ${body}</div>`;
  if (stored === null) return box('<span class="pub-none">None</span>');
  const end = (name, id) => typeof id === 'string' && id ? `<div class="cs pub-end">${name}: ${pubRefButton(`node:${id}`, pubNeutral.node)}</div>` : '';
  return box(`${esc(stored.text ?? stored.summary)}${pubAttributes(stored.attributes)}${end('From', stored.from_id)}${end('To', stored.to_id)}`);
}
// kind: 'source' (change counts) or 'item'
function pubHistoryHtml(history, kind) {
  const details = ({before, after, developments}) => {
    const both = before && after;
    const moved = both ? [['Source changed', 'from_id'], ['Destination changed', 'to_id']]
      .filter(([, key]) => (before[key] ?? null) !== (after[key] ?? null)).map(([text]) => `<div class="cs pub-unchanged">${text}</div>`) : [];
    const same = both && (before.text ?? before.summary) === (after.text ?? after.summary);
    return `<details class="pub-history-details"><summary>What changed</summary>
    ${moved.join('')}
    ${same && !moved.length ? '<div class="cs pub-unchanged">The text is unchanged; see the details below.</div>' : ''}
    ${pubStoredHtml('Before', before)}${pubStoredHtml('After', after)}
    ${developments.map(d => `<div class="cs pub-development">${esc(String(d.date))}: ${esc(d.description)}</div>`).join('')}</details>`;
  };
  const rows = history.items.map(entry => {
    const open = `<div class="card n pub-history${entry.operation === 'remove' ? ' pub-tombstone' : ''}" data-pub-history="${esc(entry.event_id)}">`;
    const head = `<div class="ct"><span class="kd">${{add: 'Added', remove: 'Removed'}[entry.operation] || 'Updated'}</span><span class="tt">${esc(pubWhen(entry.recorded_at))}</span></div>`;
    return kind === 'source' ? `${open}${head}
        <div class="cs">${entry.change_count} change${entry.change_count === 1 ? '' : 's'}</div></div>` : `${open}
        ${head}
        <div class="cb">${esc(entry.explanation)}</div>
        <div class="cs">${pubRefButton(entry.source.ref, pubName(entry.source.title, 'source'))}</div>
        ${details(entry)}</div>`;
  }).join('');
  return `<div class="sec pub-history-section"><div class="sh">History</div>
    ${rows ? `<div class="cards">${rows}</div>` : '<div class="empty">No history yet.</div>'}
    ${history.error ? '' : pubContinues(history, 'pub-history-more')}
    ${history.error ? pubErrorHtml(history.error, 'pub-history-') : ''}</div>`;
}

function pubEvidenceHtml(support) {
  const rows = support.items.map(item => `<div class="card n pub-evidence"><div class="ct"><span class="kd">Source</span>
    <span class="tt">${pubRefButton(item.source.ref, pubName(item.source.title, 'source'))}</span></div>
    <div class="cs">${esc(pubWhen(item.recorded_at))}</div></div>`).join('');
  return `<div class="sec pub-support"><div class="sh">Sources</div>
    ${rows ? `<div class="cards">${rows}</div>` : '<div class="empty">No sources.</div>'}${support.truncated ? `<div class="pub-trunc">${PUB_COPY.more}</div>` : ''}</div>`;
}

function pubObjectBody(view) {
  const data = view.object, object = data.object, {kind} = object;
  const title = pubName(kind === 'source' ? object.title : object.summary, kind);
  const truncated = flag => flag ? `<div class="pub-trunc">${PUB_COPY.more}</div>` : '';
  const crumbs = view.nav.crumbs.map(c => `<button type="button" class="quiet pub-crumb" data-pub-go="${esc(c.go)}">${esc(c.label)}</button><span class="sep">›</span>`).join('');
  let main = `<div class="crumbs">${crumbs}<span class="cur">${esc(title)}</span></div><div class="th"><h2>${esc(title)}</h2><div class="pa"><span class="kd">${esc(pubNeutral[kind])}</span></div></div>`;
  if (kind === 'node') {
    main += `${pubAttributes(object.attributes)}<div class="sec pub-relationships"><div class="sh">Relationships</div>
        ${data.relationships.length ? `<div class="cards">${data.relationships.map(edge => pubEdgeLine(edge, object.ref)).join('')}</div>` : '<div class="empty">None</div>'}
        ${truncated(data.relationships_truncated)}</div>${pubExpandHtml(view)}${pubEvidenceHtml(data.support)}`;
  } else if (kind === 'edge') {
    const end = (label, node) => `<div class="card n"><div class="ct"><span class="kd">${label}</span><span class="tt">${pubRefButton(node.ref, pubName(node.summary, 'node'))}</span></div></div>`;
    main += `${pubAttributes(object.attributes)}<div class="sec pub-endpoints"><div class="sh">Connects</div><div class="cards">
        ${end('From', object.from)}
        ${end('To', object.to)}</div></div>${pubEvidenceHtml(data.support)}`;
  } else {
    const {text, textError} = view, {supports} = data;
    const body = !text ? '<div class="empty pub-state" data-pub-state="no-content">No text is available for this source.</div>'
      : `<pre class="pub-source-text" tabindex="0" aria-label="Source text">${esc(text.text)}</pre>
        ${text.has_more && !textError ? `<button type="button" class="btn-line btn-sm pub-text-more">${PUB_COPY.loadMore}</button>` : ''}
        ${textError ? pubErrorHtml(textError, 'pub-text-') : ''}`;
    main += `${object.created_at ? `<div class="meta pub-source-meta">${esc(pubWhen(object.created_at))}</div>` : ''}${object.withdrawn ? '<div class="bad pub-withdrawn" role="status">Removed. The items it supported keep their history.</div>' : ''}
       <div class="sec pub-content"><div class="sh">Text</div>${body}</div>
       <div class="sec pub-supports"><div class="sh">Supports</div>
         <div class="cards">${supports.items.map(item => item.kind === 'edge' ? pubEdgeLine(item) : pubFindCard(item)).join('') || '<div class="empty">None</div>'}</div>
         ${truncated(supports.truncated)}</div>`;
  }
  return main + pubHistoryHtml(view.history, kind === 'source' ? 'source' : 'item');
}

function pubExpandHtml({expand, changedPublication, ref}) {
  let body;
  if (changedPublication) body = `<div class="bad pub-error" data-pub-error="publication-changed" role="alert">
    ${PUB_COPY.changed} <button type="button" class="btn-line btn-sm pub-reload">Reload</button></div>`;
  else if (expand.status === 'idle') body = '<p class="empty" role="status">Loading…</p>';
  else if (expand.status !== 'ready') body = pubUnavailableHtml(expand.status);
  else body = `
    ${expand.items.length ? `<div class="cards">${expand.items.map(edge => pubEdgeLine(edge, ref)).join('')}</div>` : '<div class="empty">No relationships.</div>'}
    ${expand.error ? '' : pubContinues(expand, 'pub-expand-more')}
    ${expand.error ? pubErrorHtml(expand.error, 'pub-expand-') : ''}`;
  return `<div class="sec pub-neighbourhood"><div class="sh">Connected</div>${body}</div>`;
}

function pubMountObject(host, scope, ref, nav) {
  const {live, read, paged} = pubLive(host, scope, nav);
  const kind = pubRefKind(ref), missing = 'This record is not available.';
  const routeError = (message, attr = '', retry = '') => {
    host.innerHTML = `<section class="pub-view"><div class="empty bad pub-route-error" role="alert"${attr}>${message}</div>${retry}<button type="button" class="btn-line btn-sm pub-back">${esc(nav.backLabel)}</button></section>`;
    host.querySelector('.pub-back').onclick = () => nav.go(nav.crumbs.at(-1).go);
  };
  if (!kind) return routeError(missing);
  // bumped per record load or reload: results of an older one are dropped
  let loadGeneration = 0;
  const same = () => { const mine = loadGeneration; return () => live() && mine === loadGeneration; };
  const integrity = message => Object.assign(new Error(message), {integrity: true});
  const history = paged('context_object', {ref, history_limit: PUB_LIMITS.history}, PUB_LIMITS.history, data => data.history.items, entry => entry.event_id,
    (data, c, used) => {
      if (data.object.ref !== ref) throw integrity('A history page was for a different record.');
      if (used && data.history.total !== c.total) throw integrity('The history changed while paging; restart to read it again.');
      c.total = data.history.total;
    }, data => data.history.page, 'history_cursor');
  const expand = paged('context_expand', {ref, depth: 1, direction: 'both', limit: PUB_LIMITS.expand}, PUB_LIMITS.expand, data => data.relationships, edge => edge.ref,
    (data, c, used) => {
      if (data.origin.ref !== ref || data.depth !== 1 || data.direction !== 'both') throw integrity('A neighbourhood page was for a different request.');
      if (used && data.total !== c.total) throw integrity('The neighbourhood changed while paging; restart to read it again.');
      c.total = data.total;
    });
  const view = {ref, nav, history, expand, object: null, text: null, textPages: 0, textError: null, changedPublication: false, reloadError: null};
  const readObject = () => read('context_object', {ref, history_limit: PUB_LIMITS.history, text_limit: PUB_LIMITS.text});
  const readText = async used => {
    const data = await read('context_object', {ref, text_limit: PUB_LIMITS.text, text_cursor: used});
    if (data.status !== 'ready' || data.object.kind !== 'source' || data.object.ref !== ref) throw integrity('The text page was for a different record or is unavailable.');
    return data;
  };
  // Checks a text page against what is loaded (`prior`, unused for the first) and returns the joined text.
  const nextText = (data, used, prior, revision) => {
    const {content} = data;
    if (used) {
      if (data.revision !== revision) throw integrity('The Context was published again while reading this text. The text loaded so far is kept; reload the record to read the new publication.');
      if (!content || content.offset !== prior.loaded) throw integrity('The next text page does not continue where the loaded text ends.');
      if (content.total_characters !== prior.total_characters) throw integrity('The source text changed while reading it; reload the record.');
      if (content.has_more ? content.next_cursor === used || content.next_cursor === null || !content.text.length : content.next_cursor !== null) throw integrity('The text continuation did not advance.');
    }
    if (!content) return null;
    if (!used && (content.offset !== 0 || content.has_more !== (content.next_cursor !== null))) throw integrity('The first text page is inconsistent.');
    return {text: (used ? prior.text : '') + content.text, loaded: content.offset + Array.from(content.text).length,
      total_characters: content.total_characters, has_more: content.has_more, next_cursor: content.next_cursor};
  };
  const HELD = '.pub-history-more, .pub-history-again, .pub-expand-more, .pub-expand-again, .pub-expand-restart, .pub-retry';
  const TEXT = '.pub-text-more, .pub-text-again';
  const disable = (selector, value) => host.querySelectorAll(selector).forEach(b => { b.disabled = value; });
  const paint = () => {
    if (!live() || !view.object) return;
    pubSet(host, `<section class="pub-view global-context-base global-context-object pub-object" data-pub-kind="${kind}" aria-label="${pubNeutral[kind]}">${PUB_ERRSLOT}${pubObjectBody(view)}</section>`,
      view.reloadError ? pubErrorHtml(view.reloadError, 'pub-', 'reload', '      ') : '');
    pubWireRefs(host, nav);
    const on = (selector, run) => host.querySelectorAll(selector).forEach(b => b.onclick = run);
    disable(`${HELD}, .pub-reload`, !!view.reloading);
    disable(TEXT, !!(view.textBusy || view.reloading));
    on('.pub-history-more, .pub-history-again', () => more(history));
    on('.pub-history-restart, .pub-reload, .pub-text-restart', reload);
    on('.pub-expand-more, .pub-expand-again', () => more(expand));
    on('.pub-expand-restart, .pub-retry', () => { if (view.reloading) return; expand.restart(); more(expand); });
    on(TEXT, runText);
  };
  async function more(collection) {
    if (collection.loading || view.reloading) return;
    const current = same();
    if (collection === expand) view.changedPublication = false;
    await collection.load(current);
    if (!current()) return;
    if (collection === expand && expand.status === 'ready' && expand.revision !== view.object.revision) {
      expand.restart();
      view.changedPublication = true;
    }
    paint();
  }
  async function runText() {
    if (!view.text?.has_more || view.textBusy || view.reloading) return;
    const used = view.text.next_cursor, current = same(), mine = loadGeneration;
    view.textError = null; view.textBusy = true;
    paint();
    try {
      const data = await readText(used);
      if (!current()) return;
      view.text = nextText(data, used, view.text, view.object.revision);
      view.textPages++;
    } catch (error) {
      if (!current()) return;
      view.textError = error;
    } finally { if (mine === loadGeneration) view.textBusy = false; }
    paint();
  }
  // the record cannot be read at all
  function showLoadError(error) {
    view.object = null; host._pubHtml = null;
    const gone = error.code === 'not_found';
    routeError(gone ? missing : PUB_COPY.loadFailed, ` data-pub-error="${gone ? 'not-found' : 'transient'}"`,
      `\n      <button type="button" class="btn-line btn-sm pub-retry-object">${PUB_COPY.again}</button> `);
    host.querySelector('.pub-retry-object').onclick = start;
  }
  function showUnavailable(data) {
    view.object = null; host._pubHtml = null;
    host.innerHTML = `<section class="pub-view">${pubUnavailableHtml(data.status)}</section>`;
    host.querySelector('.pub-retry').onclick = start;
  }
  async function start() {
    loadGeneration++;
    const current = same();
    history.restart(); expand.restart();
    Object.assign(view, {textBusy: false, reloading: false, text: null, textPages: 0, textError: null, object: null, changedPublication: false, reloadError: null});
    host._pubHtml = null;
    host.innerHTML = '<p class="empty pad pub-loading" role="status">Loading…</p>';
    let data;
    try { data = await readObject(); }
    catch (error) { if (current()) showLoadError(error); return; }
    if (!current()) return;
    if (data.status !== 'ready') return showUnavailable(data);
    if (data.object.ref !== ref) return routeError(missing);
    view.object = data;
    try {
      history.apply(data, null);
      if (data.object.kind === 'source') {
        view.text = nextText(data, null, null, data.revision);
        view.textPages = view.text ? 1 : 0;
      }
    } catch (error) { history.error = error; }
    paint();
    if (data.object.kind === 'node') more(expand);
  }
  // The shown record stays until a candidate, read through the same number of pages of one publication, is complete.
  async function reload() {
    if (!view.object) return start();
    if (view.reloading) return;
    const depths = {history: Math.max(1, history.pages), expand: Math.max(1, expand.pages), text: view.textPages};
    const mine = ++loadGeneration, current = same();
    history.invalidate(); expand.invalidate();
    view.reloading = true; view.reloadError = null; view.textBusy = false;
    disable(`.pub-reload, ${HELD}, ${TEXT}`, true);
    try {
      const data = await readObject();
      if (!current()) return;
      if (data.status !== 'ready') return showUnavailable(data);
      if (data.object.ref !== ref) throw integrity('The record changed to a different one.');
      const nextHistory = history.fresh();
      nextHistory.apply(data, null);
      await pubWalk(nextHistory, depths.history, current);
      if (!current()) return;
      let text = null, textPages = 0, nextExpand = null;
      if (data.object.kind === 'source') {
        text = nextText(data, null, null, data.revision);
        textPages = text ? 1 : 0;
        while (current() && text?.has_more && textPages < depths.text) {
          const used = text.next_cursor, page = await readText(used);
          if (!current()) return;
          text = nextText(page, used, text, data.revision);
          textPages++;
        }
        if (!current()) return;
      }
      if (data.object.kind === 'node') {
        nextExpand = expand.fresh();
        await pubWalk(nextExpand, depths.expand, current);
        if (!current()) return;
        if (nextExpand.error) throw nextExpand.error;
        if (nextExpand.status === 'ready' && nextExpand.revision !== data.revision) throw integrity('The neighbourhood belongs to a different publication; reload the record.');
      }
      if (nextHistory.error) throw nextHistory.error;
      view.object = data;
      history.adopt(nextHistory);
      if (nextExpand) expand.adopt(nextExpand);
      Object.assign(view, {text, textPages, textError: null, changedPublication: false});
    } catch (error) {
      if (!current()) return;
      if (accessLost(error) || sourceGone(error)) { showLoadError(error); view.reloading = false; return; }
      view.reloadError = error;
    } finally { if (mine === loadGeneration) view.reloading = false; }
    paint();
  }
  start();
}
