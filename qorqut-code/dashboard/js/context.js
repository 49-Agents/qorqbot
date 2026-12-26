let _ctxTimer = null, _ctxUnwatch = null, _ctxData = null, _ctxGeneration = 0;
const ctxPageCache = new Map();
let _ctxGraph = null;
function ctxClearGraph() { _ctxGraph?.destroy(); _ctxGraph = null; }
const [SVG_BRAIN, SVG_PEOPLE, SVG_HOME, SVG_INBOX] = [
  '<path d="M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18Z"/><path d="M12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18Z"/><path d="M15 13a4.5 4.5 0 0 1-3-4 4.5 4.5 0 0 1-3 4"/><path d="M17.6 6.5a3 3 0 0 0 .4-1.375"/><path d="M6.003 5.125A3 3 0 0 0 6.401 6.5"/><path d="M3.477 10.896a4 4 0 0 1 .585-.396"/><path d="M19.938 10.5a4 4 0 0 1 .585.396"/><path d="M6 18a4 4 0 0 1-1.967-.516"/><path d="M19.967 17.484A4 4 0 0 1 18 18"/>',
  '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
  '<path d="M3 10.5 12 3l9 7.5"/><path d="M5 9.5V21h14V9.5"/><path d="M10 21v-6h4v6"/>',
  '<polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>',
].map(paths => `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">${paths}</svg>`);
// state.ctx is a topic path ("" = root), a .md file path or a "_..." page
const isTopic = p => p != null && !p.endsWith(".md");
const ctxFind = (node, path) => !node ? null : (node.path || "") === path ? node
  : (node.children || []).reduce((hit, child) => hit || ctxFind(child, path), null);
const PERSON_VIEW_RE = /^_people\/([a-z][a-z0-9-]{1,63})$/;
const OBJ_PAGE_RE = /^_obj\/(.{0,200})$/;
const cap = (s, n = 70) => {
  s = String(s || "");
  if (s.length <= n) return s;
  const space = s.lastIndexOf(" ", n - 1);
  return `${s.slice(0, space > n * 0.6 ? space : n - 1).trimEnd()}…`;
};

let ctxFullRead = null;
const ctxDataFits = (data, page) => !!data && (ctxIndependentPage(page) || (!data.navigation_only && (!data.graph_only || page === '')));
async function ctxReadFindAll(scope, query = "", signal = pageReads.signal) {
  const collection = pubCollection({limit: PUB_LIMITS.find, items: data => data.items, pageOf: data => data.page, keyOf: item => item.ref,
    read: cursor => pubRead(scope, 'context_find', {query, limit: PUB_LIMITS.find, ...(cursor ? {cursor} : {})}, signal)});
  do {
    await collection.load(() => !signal?.aborted);
    if (signal?.aborted) throw new Error('Request cancelled');
    if (collection.error) throw collection.error;
    if (collection.status !== 'ready' || collection.exhausted) throw new Error('People could not be loaded');
  } while (collection.hasMore);
  return {items: collection.items, revision: collection.revision};
}
async function ctxLoadData(project, full = !ctxIndependentPage(state.ctx)) {
  const navigation = async signal => coreData(await pageReadPost(`/project/${encodeURIComponent(project)}/operations/context_navigation_get`, {}, signal));
  if (!full) return navigation();
  const signal = pageReads.signal, view = state.ctx === '' ? '?view=graph' : '';
  if (ctxFullRead?.project === project && ctxFullRead.signal === signal && ctxFullRead.view === view) return ctxFullRead.promise;
  // the root Graph pages the published graph itself; only the navigation counts are read for it
  const promise = view ? (async () => ({...await navigation(signal), navigation_only: false, graph_only: true, tree: {path: "", children: []}, people: [], inbox: [], dumps: []}))()
    : pageRead(`/project/${encodeURIComponent(project)}/context`);
  const read = ctxFullRead = {project, signal, view, promise};
  try { return await promise; } finally { if (ctxFullRead === read) ctxFullRead = null; }
}
async function renderContext(c) {
  ctxClearGraph();
  clearTimeout(_ctxTimer); _ctxTimer = null;
  if (typeof _ctxUnwatch === 'function') { _ctxUnwatch(); _ctxUnwatch = null; }
  const project = state.project, generation = ++_ctxGeneration;
  c.innerHTML = `<div class="ctxwrap">
    <div class="split ctxsplit"><div class="listcol ctxtree" id="ctxtree">
      <div class="ctop"><input type="search" id="ctxsearch" placeholder="Search context" autocomplete="off"></div>
      <div class="crows" id="ctxrows"></div>
      <div class="cfoot" id="ctxq"></div>
    </div><div class="pane ctxview" id="ctxview"></div></div></div>`;
  const input = $("#ctxsearch");
  if (input) {
    input.oninput = () => {
      clearTimeout(_ctxSearchTimer);
      const query = input.value.trim();
      if (query.length >= 2) _ctxSearchTimer = setTimeout(() => ctxSearch(query), 250);
      else if ($(".ctx-search-results")) ctxGo(state.ctx);
    };
    input.onkeydown = e => {
      if (e.key !== "Escape") return;
      clearTimeout(_ctxSearchTimer);
      input.value = "";
      ctxGo(state.ctx);
    };
  }
  if (state.ctx == null) state.ctx = ls(`ctxpage:${project}`) ?? contextTab0 ?? "_home";
  _ctxData = ctxPageCache.get(project) || null;
  _ctxQueue = null; _ctxPaintError = "";
  ctxTree(_ctxData || {loading: true});
  ctxQueueRefresh();
  const current = () => generation === _ctxGeneration && state.scope !== 'global' && state.project === project && state.tab === 'context' && c.isConnected;
  const loadTree = async () => {
    try {
      const data = await ctxLoadData(project);
      if (!current() || !ctxDataFits(data, state.ctx)) return;
      const changed = state.ctx !== '' && (!_ctxData || ctxSig(data, state.ctx) !== ctxSig(_ctxData, state.ctx));
      ctxPaint(data);
      if (changed && !ctxIndependentPage(state.ctx)) await ctxShow(state.ctx);
      if (current()) ctxWatch();
    } catch (error) {
      if (!current()) return;
      const footer = $('#ctxq', c);
      footer.innerHTML = `<span class="bad" role="alert">${esc(error.message || 'Could not load context.')}</span> <button type="button" class="btn-line btn-sm" data-context-reload>Try again</button>`;
      footer.querySelector('[data-context-reload]').onclick = event => {
        event.currentTarget.disabled = true;
        event.currentTarget.textContent = 'Reloading…';
        loadTree();
      };
    }
  };
  // the page reads its own data; the tree need not delay it
  await Promise.all([loadTree(), ctxShow(state.ctx)]);
  if (current() && !_ctxPaintError && typeof uiSpeed !== 'undefined') uiSpeed.ready('context');
}

let _ctxSearchTimer = null;
function ctxNav() {
  const project = state.project, page = state.ctx;
  return {open: ref => ctxGo(`_obj/${ref}`), go: token => ctxGo(token), current: () => state.project === project && state.ctx === page && state.tab === 'context',
    crumbs: [{label: 'context base', go: '_home'}], homeLabel: 'context base', backLabel: 'Back to context base'};
}
async function ctxSearch(query) {
  const view = $("#ctxview"), project = state.project, selected = state.ctx;
  const typed = () => $("#ctxsearch")?.value.trim() === query;
  if (!view || !typed()) return;
  view.classList.remove('ctxembedded-view', 'global-context-graph-view');
  ctxClearGraph();
  const current = () => state.project === project && state.ctx === selected && state.tab === 'context' && typed();
  pubMountSearch(view, {kind: 'project', id: project}, query, {...ctxNav(), current});
}

const ctxIndependentPage = p => ['_learning', '_tables', '_home', '_people', '_uploads'].includes(p) || p?.startsWith('_obj/') || p?.startsWith('_source/');
// Independent pages refresh themselves, so their signature is the page itself.
const ctxSig = (d, p) => p !== "_people" && ctxIndependentPage(p) ? p
  : p === "_people" ? JSON.stringify([d?.people, d?.graph?.nodes.filter(n => n.type === 'person'), d?.graph?.edges.filter(e => e.source.type === 'person' || e.target.type === 'person')])
  : JSON.stringify([d?.tree, d?.people, p ? null : d?.pillars, d?.graph]);
let _ctxLastSig = "";
let _ctxHeld = null;   // the read a hidden tab skipped; the tab's return runs it once
onTabBack(() => {
  const held = _ctxHeld; _ctxHeld = null;
  if (held) void held();
}, {focus: false});
function ctxWatch() {
  if (typeof _ctxUnwatch === 'function') _ctxUnwatch();
  const project = state.project, tree = $("#ctxtree");
  const mounted = () => state.tab === "context" && state.project === project && tree.isConnected;
  // one pending timer: a read started by a change event or the tab's return replaces the timed one
  const arm = ms => { clearTimeout(_ctxTimer); _ctxTimer = setTimeout(tick, ms); };
  const tick = async () => {
    if (!mounted()) return;
    if (document.hidden) { _ctxHeld = tick; return; }
    _ctxHeld = null;
    let data;
    try { data = await ctxLoadData(project); } catch (_) { if (mounted()) arm(60000); return; }
    if (!mounted()) return;
    if (!ctxDataFits(data, state.ctx)) return arm(100);   // raced a navigation mid-read
    ctxPaint(data);
    if (isTopic(state.ctx) && ctxSig(data, state.ctx) !== _ctxLastSig) ctxShow(state.ctx);
    ctxQueueRefresh();
    arm(60000);
  };
  // a read held for the replaced watch now belongs to this one
  if (_ctxHeld) _ctxHeld = tick;
  _ctxUnwatch = typeof onChange === 'function' ? onChange(['documents', 'jobs_routines', 'context_queue'], changeScope(project), tick) : null;
  arm(60000);
}

// The footer speaks only about the Context queue
let _ctxQueue = null, _ctxPaintError = "", _ctxQueueRead = 0;
function ctxQueueDraw() {
  const footer = $("#ctxq");
  if (!footer || footer.querySelector("[data-context-reload]")) return;
  footer.innerHTML = [
    _ctxPaintError && `<span class="bad">${esc(_ctxPaintError)}</span>`,
    _ctxQueue?.error ? `<span class="bad" role="alert" data-src-queue-error>${esc(_ctxQueue.error)}</span>` : _ctxQueue && srcQueueHtml(_ctxQueue.queue),
  ].filter(Boolean).join(`<span class="dot">·</span>`);
}
async function ctxQueueRefresh() {
  const project = state.project, generation = _ctxGeneration, read = ++_ctxQueueRead;
  let next = {error: "Context needs attention"};
  try {
    const data = await srcReadProcesses({kind: "project", id: project});
    if (!data?.error && srcQueueValid(data?.context_queue)) next = {queue: data.context_queue};
  } catch (_) {}
  if (read !== _ctxQueueRead || generation !== _ctxGeneration || state.project !== project) return;
  _ctxQueue = next;
  ctxQueueDraw();
  if ($("#ctxrows")) ctxTree(_ctxData || {loading: true});
}

function ctxPaint(d) {
  if (!d.error) ctxPageCache.set(state.project, d);
  _ctxData = d;
  _ctxPaintError = d.error ? String(d.error) : "";
  ctxQueueDraw();
  ctxTree(d);
}

function ctxTree(d) {
  const page = state.ctx;
  const row = (kind, on, path, icon, label, extra = '') =>
    `<div class="item ${kind} ${on ? 'on' : ''}" data-p="${path}"><div class="nm">${icon}<span class="tt">${label}</span>${extra}</div></div>`;
  const graphNodes = d.graph?.nodes || [];
  const count = ([type, label, path]) => `<button type="button" data-count-page="${path}"><b>${d.loading || d.counts?.[type] == null && !graphNodes.length ? "—"
    : d.counts?.[type] ?? graphNodes.filter(n => n.type === type || n.kind === type).length}</b><span>${label}</span></button>`;
  const queue = _ctxQueue?.queue;
  const badge = queue && (queue.blocked || queue.completion_conflict || queue.queue_blocked) ? `<span class="bdot bad"></span>`
    : queue && (queue.queued || queue.processing || queue.discard_requested || queue.publication_pending_completion) ? `<span class="bdot acc"></span>` : "";
  const rows = $("#ctxrows");
  rows.innerHTML = [
    row('ov', page === '_home' || (page != null && OBJ_PAGE_RE.test(page)), '_home', SVG_HOME, 'Home'),
    row('ov', page === '_learning', '_learning', SVG_BRAIN, 'Learning'),
    `<div class="ctx-counts">${[['table', 'Tables', '_tables'], ['person', 'People', '_people']].map(count).join('')}</div>`,
    row('ov', !page, '', aicon('share-2', 'currentColor', 15), 'Graph'),
    `<button type="button" class="item bt ${page === '_tables' ? 'on' : ''}" data-p="_tables"><div class="nm">${aicon('database', 'currentColor', 15)}<span class="tt">Tables</span></div></button>`,
    row('bt', page === '_people' || (page != null && PERSON_VIEW_RE.test(page)), '_people', SVG_PEOPLE, 'People'),
    row('bt', page === '_uploads', '_uploads', SVG_INBOX, 'Uploads', badge),
  ].join("");
  rows.querySelectorAll("[data-count-page]").forEach(el => el.onclick = () => ctxGo(el.dataset.countPage));
  rows.querySelectorAll(".item").forEach(el => el.onclick = () => ctxGo(el.dataset.p));
}

async function ctxGo(p) {
  if (!$("#ctxview")?.isConnected || state.tab !== 'context') return;
  clearTimeout(_ctxSearchTimer);
  const search = $("#ctxsearch");
  if (search) search.value = '';
  state.ctx = p;
  ctxTree(_ctxData || {loading: true});
  return ctxShow(p);
}

async function ctxShow(p) {
  if (p === "_tasks") p = state.ctx = "";
  ls(`ctxpage:${state.project}`, ["_tables", "_people", "_learning", "_uploads", "_home"].includes(p) ? p : "");
  const pane = $("#ctxview");
  pane?.classList.toggle('ctxembedded-view', p === '_tables');
  ctxClearGraph();
  pane?.classList.remove('global-context-graph-view');
  pubMountGeneration++;
  jClearTimers();
  if (!ctxDataFits(_ctxData, p) && !ctxIndependentPage(p)) {
    const project = state.project, current = () => state.project === project && state.ctx === p && pane.isConnected;
    pane.innerHTML = '<p class="empty pad" role="status">Loading context…</p>';
    try {
      const data = await ctxLoadData(project, true);
      if (!current()) return;
      ctxPaint(data); ctxWatch();
    } catch (_) {
      if (current()) pane.replaceChildren(stateBlock('failed', 'Could not load this page.', {run: () => ctxShow(p)}));
      return;
    }
  }
  // keeps the watcher from reloading a page that refreshes itself
  if (p !== "_people" && ctxIndependentPage(p)) _ctxLastSig = ctxSig(_ctxData, p);
  if (p === "_learning") {
    if (typeof openLearning === "function") return openLearning();
    const view = $("#ctxview");
    if (view) view.innerHTML = `<div class="empty">learning.js not loaded</div>`;
    return;
  }
  if (p === '_tables') {
    pane.innerHTML = '<div id="ctxembedded"></div>';
    return renderTables(pane.firstElementChild);
  }
  const object = p != null && OBJ_PAGE_RE.exec(p);
  if (p === "_home" || object) {
    const view = $("#ctxview"), scope = {kind: 'project', id: state.project};
    return object ? pubMountObject(view, scope, object[1], ctxNav()) : pubMountHome(view, scope, ctxNav());
  }
  if (p === "_people") return openPeople();
  if (p === "_uploads") return openUploads();
  const source = p != null && /^_source\/(.*)$/.exec(p);
  if (source) return openSource(source[1]);
  const person = p != null && PERSON_VIEW_RE.exec(p);
  if (person) return openPerson(person[1]);
  return isTopic(p) ? openTopic(p) : openCtx(p);
}

function ctxCrumbs(p, fileName) {
  const parts = p ? p.split("/") : [];
  const links = parts.map((part, i) => `<span class="sep">›</span><a data-p="${esc(parts.slice(0, i + 1).join("/").replace(/^\/+/, ""))}">${esc(part)}</a>`);
  return `<div class="crumbs"><a data-p="">context</a>${links.join("")}${fileName ? `<span class="sep">›</span><span class="cur">${esc(fileName)}</span>` : ""}</div>`;
}
function wireCrumbs(v) { v.querySelectorAll(".crumbs a").forEach(a => a.onclick = () => ctxGo(a.dataset.p)); }

function openTopic(p) {
  ctxClearGraph();
  const view = $("#ctxview"), data = _ctxData || {}, project = state.project;
  if (!p) {
    _ctxLastSig = ctxSig(data, p);
    view.classList.add('global-context-graph-view');
    return pubMountGraph(view, {kind: 'project', id: project}, ctxNav(), {storageKey: `ctxgraph:published:v1:project:${project}`, caption: 'Project context'});
  }
  const node = ctxFind(data.tree, p);
  if (!node) { view.innerHTML = `<div class="empty">no such topic</div>`; return; }
  _ctxLastSig = ctxSig(data, p);
  view.innerHTML = `${ctxCrumbs(p)}<div id="topicmap"></div>`;
  _ctxGraph = contextGraph($("#topicmap"), ctxRelationshipGraph(data.graph, node.document_id), {storageKey: `ctxgraph:v4:${project}:${p}`,
    onOpen: n => contextOpenItem(project, n.item), onSelect: (n, host) => contextReviewPanel(host, project, {type: n.item.type, id: n.item.id})});
  wireCrumbs(view);
}

async function openPerson(slug) {
  const v = $("#ctxview"), d = _ctxData || {};
  let person = (d.people || []).find(p => p.slug === slug);
  if (!person) { v.innerHTML = `<div class="empty">no such person</div>`; return; }
  const answer = await api(`/project/${state.project}/context/person/${slug}`);
  if (state.ctx !== `_people/${slug}`) return;
  person = {...person, ...answer};
  const section = (title, body) => `<div class="sec"><div class="sh">${title}</div>${body}</div>`;
  const contact = person.contact || {}, aliases = person.aka || [], mentions = person.mentions || [];
  const facts = [person.affiliation || "external", person.role, person.org, contact.email, contact.phone].filter(Boolean).join(" · ");
  const mention = path => {
    const slash = path.lastIndexOf("/"), file = path.slice(slash + 1), node = slash > 0 ? ctxFind(d.tree, path.slice(0, slash)) : null;
    const title = node?.titles?.[file] || file, body = node?.summaries?.[file] || node?.previews?.[file] || "";
    return `<div class="card n" data-p="${esc(path)}" title="${esc(title)}"><div class="ct"><svg class="fi" width="13" height="13" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"><path d="M3 1.5h5l3 3v8h-8z"/><path d="M8 1.5v3h3"/></svg><span class="tt">${esc(cap(title))}</span></div><div class="cb">${esc(body)}</div><div class="cs">${esc(path)}</div></div>`;
  };
  v.innerHTML = [
    `<div class="crumbs"><a data-p="">context</a><span class="sep">›</span><a data-p="_people">People</a><span class="sep">›</span><span class="cur">${esc(person.name)}</span></div>
    <div class="th"><h2>${esc(person.name)}</h2>
      <div class="pa"><button type="button" class="btn-line btn-sm" id="ctxpedit">Edit details</button><button type="button" class="btn-line btn-sm" id="ctxpnotes">Edit notes</button></div></div>`,
    facts && `<div class="meta">${esc(facts)}</div>`,
    aliases.length && `<div class="aka">${aliases.map(a => `<span class="chip">${esc(a)}</span>`).join("")}</div>`,
    person.about && `<p class="about">${esc(person.about)}</p>`,
    contact.notes && section('How to contact', `<p class="about">${esc(contact.notes)}</p>`),
    section('Notes', renderPersonNotes(answer?.notes_text || "")),
    mentions.length && section('Mentioned in', `<div class="cards">${mentions.map(mention).join("")}</div>`),
  ].filter(Boolean).join("");
  if (d.graph) {
    const related = document.createElement('div');
    related.className = 'work-associations';
    v.appendChild(related);
    contextRelatedChips(related, state.project, {type: 'person', id: person.document_id}).catch(e => { related.textContent = uiFailure(e, {load: true}); });
  }
  wireCrumbs(v);
  v.querySelectorAll(".card").forEach(el => el.onclick = () => ctxGo(el.dataset.p));
  const edit = $("#ctxpedit"), notes = $("#ctxpnotes");
  if (edit) edit.onclick = () => editPersonDetails(state.project, person.document_id, () => openPerson(slug)).catch(e => say(uiFailure(e, {load: true}), {at: edit, error: true}));
  if (notes) notes.onclick = () => ctxGo(`_people/${slug}.md`);
}

// "### ..." lines head each note; the rest is light markdown
function renderPersonNotes(text) {
  if (!text?.trim()) return `<div class="empty">no notes yet</div>`;
  const inline = line => esc(line).replace(/`([^`]+)`/g, '<code>$1</code>').replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  const block = line => /^#{1,6} /.test(line) ? `<h3>${inline(line.replace(/^#{1,6} /, ""))}</h3>`
    : line.startsWith("- ") ? `<div class="li">${inline(line.slice(2))}</div>` : `<p>${inline(line)}</p>`;
  const out = [];
  let pending = [];
  const flush = () => {
    if (pending.length) out.push(`<div class="sum">${pending.map(line => line.trim()).filter(Boolean).map(block).join("")}</div>`);
    pending = [];
  };
  for (const line of text.split("\n")) {
    if (/^###\s+/.test(line)) { flush(); out.push(`<div class="nh">${esc(line.replace(/^###\s+/, ""))}</div>`); }
    else pending.push(line);
  }
  flush();
  return out.join("");
}

async function openPeople() {
  const v = $("#ctxview"), project = state.project;
  const current = () => state.project === project && state.ctx === "_people" && v.isConnected;
  v.innerHTML = '<p class="empty pad" role="status">Loading people…</p>';
  let items;
  try { items = (await ctxReadFindAll({kind: "project", id: project}, "")).items.map(pubPerson).filter(Boolean); }
  catch (_) {
    if (current()) v.replaceChildren(stateBlock('failed', 'Could not load people.', {run: openPeople}));
    return;
  }
  if (!current()) return;
  _ctxLastSig = JSON.stringify(items);
  v.innerHTML = `<div class="jrhome"><div class="jrhhead"><h2>People</h2><span class="stamp">${items.length} people</span></div><div class="jrgrid">${items.map(person => writingCard({id: person.ref, title: person.name, updated: person.updated_at, role: person.role, org: person.org})).join('')}</div>${items.length ? '' : '<p class="jrfaint">No people yet.</p>'}</div>`;
  v.querySelectorAll('.jrcard').forEach(el => el.onclick = () => ctxGo(`_obj/${el.dataset.id}`));
}

function openUploads() {
  const v = $("#ctxview"), project = state.project;
  v.classList.remove("ctxembedded-view", "global-context-graph-view");
  v.innerHTML = `<div class="crumbs"><a data-p="">context</a><span class="sep">›</span><span class="cur">Uploads</span></div><div class="th"><h2>Uploads</h2></div>
    <div data-src-lists></div>`;
  wireCrumbs(v);
  srcMountList(v.querySelector("[data-src-lists]"), {kind: "project", id: project}, [{kind: "context_upload", label: "Uploads"}, {kind: "context_dump", label: "Dumps"}],
    {live: () => state.project === project && state.ctx === "_uploads" && state.tab === "context" && v.isConnected, open: id => ctxGo(`_source/${id}`)});
}
function openSource(id) {
  const v = $("#ctxview"), project = state.project;
  v.classList.remove("ctxembedded-view", "global-context-graph-view");
  srcMountSource(v, {kind: "project", id: project}, id, {live: () => state.project === project && state.ctx === `_source/${id}` && state.tab === "context",
    crumbs: `<div class="crumbs"><a data-p="">context</a><span class="sep">›</span><a data-p="_uploads">Uploads</a><span class="sep">›</span><span class="cur">Source</span></div>`,
    wireCrumbs, openObject: ref => ctxGo(`_obj/${ref}`)});
}

const CTX_META = ["title", "by", "notes", "from", "at", "part", "also", "filed_by", "topic", "processed", "result", "attempts", "error", "last_attempt"];

// Autosave of the open file: 4 s idle, then a visible 8 s countdown.
let _jState = null, _jIdleT = null, _jTickT = null;
function jClearTimers() { clearTimeout(_jIdleT); clearTimeout(_jTickT); _jIdleT = _jTickT = null; }
const jGrow = ta => { ta.style.height = "auto"; ta.style.height = `${ta.scrollHeight}px`; };
function jSchedule() {
  jClearTimers();
  _jIdleT = setTimeout(() => jCountdown(8), 4000);
}
function jCountdown(n) {
  if (n <= 0) return jSave();
  const el = $("#jsave");
  if (el) el.textContent = `saving in ${n}s…`;
  _jTickT = setTimeout(() => jCountdown(n - 1), 1000);
}
async function jSave() {
  const s = _jState, ta = $("#jta"), el = $("#jsave");
  if (!s || !ta || s.saving || s.project !== state.project) return;
  const submitted = ta.value;
  jClearTimers();
  s.saving = true;
  if (el) el.textContent = "saving…";
  try {
    const r = await post(`/project/${encodeURIComponent(s.project)}/context/save`, {path: s.path, text: s.fm + s.sep + submitted,
      expected_revision: s.revision, expected_content_hash: s.content_hash});
    if (_jState !== s) return;   // navigated away while saving
    if (r.error) { say(`Not saved. ${r.error}`, {at: ta, error: true}); if (el) el.textContent = "not saved"; return; }
    if (r.warn) say(r.warn, {at: ta});
    s.revision = r.document.revision; s.content_hash = r.document.content_hash;
    s.dirty = ta.value !== submitted; s.body0 = submitted;
    if (s.dirty) jSchedule();
    if (el) { el.textContent = "saved"; setTimeout(() => { if ($("#jsave") === el && el.textContent === "saved") el.textContent = ""; }, 2000); }
  } catch (e) {
    // stays dirty, so the next input, blur or Ctrl+S retries
    say(uiFailure(e), {at: ta, error: true});
    const label = $("#jsave");
    if (_jState === s && label) label.textContent = "not saved";
  } finally {
    s.saving = false;
  }
}

async function openCtx(p) {
  const project = state.project, v = $("#ctxview");
  const r = await api(`/project/${encodeURIComponent(project)}/context/file?p=${encodeURIComponent(p)}`);
  if (state.project !== project || state.ctx !== p || !v.isConnected) return;
  if (r.error) { v.innerHTML = `<div class="empty">${esc(r.error)}</div>`; return; }
  const readOnly = p === "INDEX.md";
  // lossless split: fm + sep + body reassembles the file byte for byte
  const end = r.text.startsWith("---\n") ? r.text.indexOf("\n---\n", 4) : -1;
  const fm = end < 0 ? "" : r.text.slice(0, end + 5), rest = r.text.slice(fm.length);
  const sep = fm ? /^\n*/.exec(rest)[0] : "", body = rest.slice(sep.length);
  const meta = {};
  for (const line of fm.slice(4, -5).split("\n")) {
    const colon = line.indexOf(":");
    if (colon > 0) meta[line.slice(0, colon).trim()] = line.slice(colon + 1).trim().replace(/^"(.*)"$/, "$1");
  }
  const parts = p.split("/"), name = parts.at(-1);
  const chip = (label, value, cls = "chip") => `<span class="${cls}"><b>${esc(label)}</b>${esc(value)}</span>`;
  const material = r.material?.material_type ? r.material : null;
  const chips = CTX_META.filter(k => meta[k]).map(k => chip(k, meta[k], `chip ${k === "error" ? "bad" : ""}`)).join("") +
    (material ? `${chip('type', material.material_type)}${chip('origin', material.origin)}${(material.tags || []).map(tag => `<span class="chip">${esc(tag)}</span>`).join('')}` : '');
  v.innerHTML = `${ctxCrumbs(parts.length > 1 && !p.startsWith("_") ? parts.slice(0, -1).join("/") : "", name)}
    <div class="jcol"><div class="jhead"><h2 class="jt">${esc(meta.title || (p.endsWith("/_topic.md") ? "description" : name))}</h2>${readOnly ? `<span class="ro">authored template index · static</span>` : `<span class="jsave" id="jsave"></span><button class="btn-main btn-sm" id="jsavebtn" type="button">Save</button><button class="btn-line btn-sm" id="jdiscard" type="button">Discard</button>`}</div>
    ${chips ? `<div class="chips">${chips}</div>` : ""}<hr class="jhr">
    <div id="ctx-work" class="small" aria-label="Related work"></div>
    ${readOnly ? `<div class="jbody">${esc(body)}</div>` : `<textarea class="jta" id="jta" spellcheck="false" placeholder="Start writing…"></textarea>`}</div>`;
  wireCrumbs(v);
  if (r.document_id) workRelatedChips(v.querySelector('#ctx-work'), project, 'documents', r.document_id, async () => {
    if (_jState?.dirty) { await jSave(); if (_jState?.dirty) return false; }
    return true;
  });
  if (readOnly) return;
  const ta = $("#jta");
  ta.value = body;
  jGrow(ta);
  _jState = {project, path: p, revision: r.revision, content_hash: r.content_hash, fm, sep, body0: body, dirty: false, saving: false};
  const saveIfDirty = () => { if (_jState?.dirty) jSave(); };
  ta.oninput = () => { _jState.dirty = true; jGrow(ta); jSchedule(); };
  ta.onkeydown = e => {
    if (!e.ctrlKey && !e.metaKey) return;
    if (e.key === "s" || e.key === "S") e.preventDefault();
    else if (e.key !== "Enter") return;
    jSave();
  };
  ta.onblur = event => { if (!event.relatedTarget?.closest('#jdiscard')) saveIfDirty(); };
  $("#jsave").onclick = saveIfDirty;
  $("#jsavebtn").onclick = () => jSave();
  $("#jdiscard").onclick = () => {   // back to the last saved text; nothing is sent
    if (!_jState) return;
    jClearTimers();
    ta.value = _jState.body0; _jState.dirty = false; jGrow(ta);
    const el = $("#jsave");
    if (el) { el.textContent = "discarded"; setTimeout(() => { if ($("#jsave") === el && el.textContent === "discarded") el.textContent = ""; }, 2000); }
  };
}

async function editPersonDetails(project, id, after) {
  const {item} = await workCall(project, 'context_items_get', {item: {type: 'person', id}});
  const contact = item.contact || {};
  const field = (name, label, type, max) => `<label>${label}<input name="${name}" type="${type}" maxlength="${max}" value="${esc(contact[name] || '')}"></label>`;
  const option = (value, label) => `<option value="${value}" ${item.affiliation === value ? 'selected' : ''}>${label}</option>`;
  const body = `<div class="data-form">
    <label>Affiliation<select name="affiliation">${option('external', 'External')}${option('internal', 'Internal')}</select></label>
    ${field('email', 'Email', 'email', 320)}${field('phone', 'Phone', 'tel', 100)}
    <label>How to contact<textarea name="contact-notes" rows="3" maxlength="4000">${esc(contact.notes || '')}</textarea></label>
    <label>Summary<textarea name="summary" rows="4">${esc(item.summary || '')}</textarea></label>
    <p class="data-form-error" role="alert"></p></div>`;
  let attempt;
  const save = async (close, el) => {
    const button = el.querySelector('.mfoot .primary');
    button.disabled = true;
    try {
      const value = name => el.querySelector(`[name="${name}"]`).value;
      const email = el.querySelector('[name="email"]');
      if (!email.checkValidity()) { email.reportValidity(); return; }
      const changes = {};
      if (value('affiliation') !== item.affiliation) changes.affiliation = value('affiliation');
      if (value('summary') !== (item.summary || '')) changes.summary = value('summary');
      const edited = Object.entries({email: value('email'), phone: value('phone'), notes: value('contact-notes')})
        .filter(([key, text]) => text !== (contact[key] || ''));
      if (edited.length) changes.contact = Object.fromEntries(edited);
      if (Object.keys(changes).length) {
        const binding = JSON.stringify(changes);
        if (attempt?.binding !== binding) attempt = {binding, key: newRequestId()};
        await workCall(project, 'context_people_update', {document_id: id, changes}, {expected_revision: item.revision, idempotency_key: attempt.key});
      }
      close();
      if (state.project === project) await after?.();
    } catch (e) { el.querySelector('.data-form-error').textContent = e.message; }
    finally { if (button.isConnected) button.disabled = false; }
  };
  modal({stack: true, title: esc(item.label || item.name || 'Person'), body, actions: [{label: 'Save', primary: true, onClick: save}]});
}
