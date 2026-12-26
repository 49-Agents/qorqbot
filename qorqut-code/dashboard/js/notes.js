const ntUploadingIds = new Set(), ntUploadUncertainIds = new Set();
let ntFilingPoll = null;
let ntSel = null;          // open page id; null is the homepage
let ntNotes = [];
let ntSearch = "";
let ntNext = null, ntTotal = null;   // next-page cursor (null: all loaded); the server's page count
let ntLoadedPages = 0;
let ntPageRequest = null;
let ntRead = 0, ntAppliedRead = 0;   // list order belongs to the newest refresh that landed
const ntPageReads = new Map();   // page key -> {pending, found, missing}: read numbers of overlapping single-page lookups
let ntRenaming = null;     // {id, value, start, end, focused, toBody}
let ntLastRowClick = null;
let ntSplitDispose = null;
const NT_PAGE = 30;
const NT_NAV_W = 280, NT_NAV_MIN = 240, NT_NAV_MAX = 520, NT_NAV_KEY = 'qorqbot.journalNavWidth';
const ntContentZoom = new Map();
// A native mount scopes every DOM query and fixes the scope; without one the page's tView/state.scope apply.
let ntMount = null;        // {root, scope, live(), dead}
let ntGeneration = 0;      // bumped when a mount starts or ends, retiring earlier reads
const ntRoot = () => ntMount ? ntMount.root : document;
const nt$ = (sel, el = ntRoot()) => el.querySelector(sel);
const nt$$ = (sel, el = ntRoot()) => el.querySelectorAll(sel);
const ntLive = () => !!ntMount && !ntMount.dead && ntMount.live();
const ntPaneWidth = () => (ntMount ? ntMount.root.getBoundingClientRect().width : innerWidth) || innerWidth;
const ntScope = () => ntMount ? ntMount.scope
  : state.scope === 'global' || tView === 'globalNotes' ? '/root' : tView === 'projectNotes' && state.project ? state.project : null;
const ntEndpoint = (scope = ntScope()) => scope === '/root' ? '/root/notes' : `/project/${encodeURIComponent(scope)}/notes`;
const ntActive = () => ntMount ? ntLive() : tView === 'notes' || tView === 'globalNotes' || tView === 'projectNotes';
const ntProjectScope = () => !!ntScope() && ntScope() !== '/root';
// Routes use the slug; target_project_id is the project's UUID. A project without one sends nothing and fails.
const ntProjectId = slug => { const found = (state.projects || []).find(p => p.slug === slug); return found?.id || found?.project_id || null; };
const ntTarget = (slug = ntScope()) => slug && slug !== '/root' ? {target_project_id: ntProjectId(slug)} : {};
const ntTargetMissing = slug => !!slug && slug !== '/root' && !ntProjectId(slug);
const ntReadOnly = () => ntProjectScope() && state.session?.is_owner === false;
const ntListKey = () => ntScope();
const ntPageKey = id => JSON.stringify([ntGeneration, ntScope(), id]);
const ntKey = () => `nt:${ntListKey()}`;   // remembers the open page ("" is the homepage)
function ntSetSel(id) {
  ntSel = id;
  if (ntScope()) ls(ntKey(), id || "");
}
const ntEditingLocked = id => ntReadOnly() || ntUploadingIds.has(id) || ntUploadUncertainIds.has(id);
let ntLoadedScope = null;
let ntRestoredProject = null;
let ntListOff = ls("ntlistoff") === "1";
let ntEditState = null;    // {id, project, revision, content_hash, title, title0, lines, lines0, statuses, statuses0 (JSON), dirty, saving, error, conflict}
let ntSaveT = null;

const NT_ICO_PIN_TINY = `<svg class="ntpt" viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/></svg>`;
const NT_ICO_PINOFF = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 17v5"/><path d="M15 9.34V6a2 2 0 0 0 0-4H9.55"/><path d="M9 9.35V6a2 2 0 0 1 2-2h1.53"/><path d="m2 2 20 20"/><path d="M9.51 9.51 5 15.24V16a1 1 0 0 0 1 1h9.53"/></svg>`;
const NT_ICO_MORE = `<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.7"/><circle cx="12" cy="12" r="1.7"/><circle cx="19" cy="12" r="1.7"/></svg>`;
const NT_ICO_EYE = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>`;

const ntWords = c => (String(c || "").match(/\S+/g) || []).length;
const ntShortTime = iso => { const t = relativeTime(iso); return t === "just now" ? "now" : t.replace(/ ago$/, ""); };
function ntMonthLabel(iso) {
  const at = Date.parse(iso || "");
  if (isNaN(at)) return "Earlier";
  const format = ms => new Date(ms).toLocaleDateString("en-US", {year: "numeric", month: "long", timeZone: SJ_ZONE});
  const label = format(at), now = format(Date.now()), [month, year] = label.split(" ");
  return label === now ? "This month" : now.endsWith(year) ? month : label;
}
function ntPageDate(n) {
  const raw = String(n.date || n.createdAt || ""), literal = /^\d{4}-\d{2}-\d{2}$/.test(raw);
  const at = Date.parse(literal ? `${raw}T00:00:00Z` : raw);
  if (isNaN(at)) return "";
  return new Date(at).toLocaleDateString(undefined, {month: "short", day: "numeric", year: "numeric", timeZone: literal ? "UTC" : SJ_ZONE});
}

const ntPageUrl = (project, cursor = null) => `${ntEndpoint(project)}?limit=${NT_PAGE}`
  + (project !== '/root' ? `&target_project_id=${encodeURIComponent(ntProjectId(project))}` : '')
  + (cursor ? `&cursor=${encodeURIComponent(cursor)}` : '');
// Membership and order come from `list`; a row with a higher revision in `other` wins whole.
function ntMergeRevisions(list, other) {
  const byId = new Map(other.map(row => [row.id, row]));
  return list.map(row => byId.get(row.id)?.revision > row.revision ? byId.get(row.id) : row);
}
function ntPublishList(list) {
  ntNotes = list;
  if (ntScope() === '/root' && typeof focusJournal !== 'undefined') focusJournal.remember(list);
}
// Resolves true when the list changed, undefined when the read was dropped.
async function ntFetch(current = () => true) {
  const project = ntScope(), owner = ntMount, generation = ntGeneration;
  if (!project) { [ntNotes, ntNext, ntTotal, ntLoadedPages, ntLoadedScope] = [[], null, null, 0, null]; return; }
  // Notes that are not on the screen (a phone showing the Chat) let the first content of the page go first.
  if (typeof pageStart !== 'undefined' && owner?.root.isConnected && owner.root.checkVisibility?.() === false) {
    await new Promise(pageStart.later);
    if (ntMount !== owner || ntGeneration !== generation || ntListKey() !== project || !current()) return;
  }
  if (ntTargetMissing(project)) throw new Error('This project is unavailable.');
  const read = ++ntRead, before = ntNotes, wanted = Math.max(1, ntLoadedPages), rows = new Map();
  let cursor = null, total = null, loaded = 0;
  // Re-read as many pages as were scrolled to, so a refresh does not jump back.
  do {
    const r = await api(ntPageUrl(project, cursor));
    if (ntMount !== owner || ntGeneration !== generation || ntListKey() !== project || !current()) return;
    if (!Array.isArray(r?.items)) {
      if ([401, 403].includes(r?.httpStatus)) {
        ntAppliedRead = ntRead;
        ntPageReads.clear();
        [ntNotes, ntNext, ntTotal, ntLoadedPages, ntLoadedScope] = [[], null, null, 0, null];
      }
      throw new Error(r?.error || "Couldn't load notes.");
    }
    for (const row of r.items) if (!rows.has(row.id)) rows.set(row.id, row);
    cursor = r.next_cursor || null;
    if (Number.isFinite(r.total)) total = r.total;
  } while (++loaded < wanted && cursor);
  const superseded = read <= ntAppliedRead;
  if (superseded && ntLoadedScope !== project) return;
  let list = [...rows.values()];
  if (superseded) list = ntMergeRevisions(ntNotes, list);
  else if (ntLoadedScope === project && ntNotes !== before) list = ntMergeRevisions(list, ntNotes);
  const changed = ntLoadedScope !== project || JSON.stringify(ntNotes) !== JSON.stringify(list);
  if (!superseded) {
    ntAppliedRead = read;
    [ntLoadedScope, ntNext, ntTotal, ntLoadedPages] = [project, cursor, total, loaded];
    for (const id of rows.keys()) {
      const reads = ntPageReads.get(ntPageKey(id));
      if (reads) reads.found = Math.max(reads.found, read);
    }
  }
  if (changed) ntPublishList(list);
  if (ntSel && !ntById(ntSel)) await ntEnsurePage(ntSel);
  return changed;
}
const ntById = id => ntNotes.find(n => n.id === id);
// Reads one page by id into the list. Only an explicit missing/denied answer removes it.
async function ntEnsurePage(id) {
  const project = ntScope(), owner = ntMount, generation = ntGeneration;
  if (!project || !id) return false;
  if (ntById(id)) return true;
  if (ntTargetMissing(project)) return false;
  const edit = ntEditState, read = ++ntRead, key = ntPageKey(id);
  const reads = ntPageReads.get(key) || {pending: 0, found: 0, missing: 0};
  ntPageReads.set(key, reads);
  reads.pending++;
  let r;
  try {
    r = await api(`${ntEndpoint(project)}/${encodeURIComponent(id)}` + (project !== '/root' ? `?target_project_id=${encodeURIComponent(ntProjectId(project))}` : ''));
  } catch (error) { r = {error: true, httpStatus: error?.httpStatus}; }
  if (ntPageReads.get(key) !== reads) return false;
  if (--reads.pending === 0) ntPageReads.delete(key);
  if (ntMount !== owner || ntGeneration !== generation || ntListKey() !== project || read < reads.missing) return false;
  const latest = read > reads.found;
  if ([401, 403, 404].includes(r?.httpStatus)) {
    reads.missing = read;
    if (latest && ntById(id)) ntPublishList(ntNotes.filter(n => n.id !== id));
    return false;
  }
  if (r?.error || r?.id !== id) return false;
  reads.found = Math.max(reads.found, read);
  const saved = edit?.project === project && edit.id === id ? edit.lastSaved : null;
  const row = saved?.id === id && saved.revision > r.revision ? {...saved} : r;
  const cached = ntById(id);
  if (!cached) ntPublishList([row, ...ntNotes]);
  else if (row.revision > cached.revision || (latest && row.revision === cached.revision)) ntPublishList(ntNotes.map(n => n.id === id ? row : n));
  return true;
}
async function ntLoadMore() {
  if (!ntNext || ntPageRequest) return;
  const project = ntScope(), owner = ntMount, generation = ntGeneration, cursor = ntNext;
  const live = () => ntMount === owner && ntGeneration === generation && ntListKey() === project;
  const request = ntPageRequest = (async () => {
    const r = await api(ntPageUrl(project, cursor));
    if (!live()) return;
    if (!Array.isArray(r?.items)) throw new Error(r?.error || "Couldn't load more pages.");
    const seen = new Set(ntNotes.map(n => n.id));
    if (r.items.some(n => seen.has(n.id))) ntPublishList(ntMergeRevisions(ntNotes, r.items));
    ntNotes = [...ntNotes, ...r.items.filter(n => !seen.has(n.id))];
    ntNext = r.next_cursor || null;
    if (Number.isFinite(r.total)) ntTotal = r.total;
    ntLoadedPages += 1;
  })();
  if (ntActive()) ntPatchSidebar();
  try { await request; } catch (_) {}
  if (ntPageRequest === request) ntPageRequest = null;
  if (live() && ntActive()) ntPatchSidebar();
}
async function ntLoadAll() {
  const scope = ntListKey(), generation = ntGeneration;
  const here = () => ntGeneration === generation && ntListKey() === scope;
  while (ntNext && ntSearch.trim() && here()) {
    const before = ntNext;
    await ntLoadMore();
    if (ntNext === before) break;
  }
  if (ntActive() && here()) ntPatchSidebar();
}
async function ntCreate(fields, project = ntScope()) {
  if (ntTargetMissing(project)) { ntSay('This project is unavailable.'); return null; }
  const r = await post(ntEndpoint(project), {...fields, ...ntTarget(project)});
  if (r?.error) { ntSay(`The page was not created. ${r.error}`); return null; }
  return r;
}
const ntSay = (text, options = {}) => say(text, {at: nt$('#tbody'), error: true, ...options});
// keepalive lets a save finish after the tab closes; browsers cap such bodies at 64 KB.
const ntKeepalive = body => new TextEncoder().encode(JSON.stringify(body)).length < 60000 ? {keepalive: true} : {};
// `refused(reply)` replaces the toast. Resolves the server's row, or null when refused.
async function ntPatch(project, id, fields, current = () => true, pin, refused = null) {
  const before = ntById(id) || {}, reads = ntPageReads.get(ntPageKey(id)), lastRead = ntRead;
  const body = {expected_revision: before.revision, expected_content_hash: before.content_hash, ...ntTarget(project), ...fields};
  let r;
  try {
    if (ntTargetMissing(project)) throw new Error('This project is unavailable.');
    r = await post(`${ntEndpoint(project)}/${encodeURIComponent(id)}`, body, ntKeepalive(body));
  } catch (error) { r = {error: error.message || 'Could not save this page.'}; }
  const active = current();
  if (r?.error || (!r && pin)) {
    if (refused) { refused(r); return null; }
    const message = pin ? pin.rejected(active) : active && `Not saved. ${r.error}`;
    if (message) ntSay(message);
    return null;
  }
  const row = ntScope() === project && ntById(id);
  if (!active && !(row && pin?.live())) return null;
  if (reads && ntScope() === project && r?.id === id) reads.found = Math.max(reads.found, lastRead);
  if (row && r?.id === id && row.revision < r.revision) {
    const later = pin && ntPendingPins.get(pin.page);
    const keepIntent = later !== pin && ntPinMatchesRow(later, row);
    Object.assign(row, r);
    if (keepIntent) {   // a later toggle stays shown, now based on this version
      later.confirmed = r;
      row.pinned = later.pinned;
    }
    ntPublishList(ntNotes.slice());
    if (!active) ntRenderPin(id);
  }
  return r;
}
async function ntArchiveReq(action, id, version, project) {
  if (ntTargetMissing(project)) throw new Error('This project is unavailable.');
  const r = await post(`${ntEndpoint(project)}/${encodeURIComponent(id)}/${action}`,
    {expected_revision: version.revision, expected_content_hash: version.content_hash, ...ntTarget(project)});
  if (!r || r.error) throw new Error(r?.error || 'Qorqbot did not answer.');
  return r;
}

function tPaintNotes() { ntOpenView(); }
function ntLoadingHtml() {
  return `<div class="nt-loading" role="status">
    <div class="nt-loading-label"><span class="nt-loading-dot" aria-hidden="true"></span>Loading notes…</div>
    <div class="nt-loading-paper" aria-hidden="true"><i></i><i></i><i></i><i></i></div>
  </div>`;
}
function ntLoadError() {
  const body = nt$("#tbody");
  if (!body) return;
  body.removeAttribute('aria-busy');
  if (ntLoadedScope === ntScope()) return;
  body.className = 'tbody nt';
  body.replaceChildren(stateBlock('failed', 'Couldn’t load notes.', {run: ntOpenView}));
}
function ntOpenView() {
  const scope = ntScope(), generation = ntGeneration;
  if (ls("ntlistoff") == null && ntPaneWidth() <= 760) ntListOff = true;
  if (scope && ntRestoredProject !== scope) {
    if (ntLoadedScope !== scope) [ntNotes, ntNext, ntTotal, ntLoadedPages, ntLoadedScope] = [[], null, null, 0, null];
    ntSearch = '';
    ntRestoredProject = scope;
    ntSel = ls(ntKey()) || null;
  }
  if (!scope) return ntRender();
  const wanted = ntSel && !ntById(ntSel) ? ntSel : null;
  if (ntLoadedScope === scope && !wanted) ntRender();
  else {
    const body = nt$("#tbody");
    if (body) {
      body.className = 'tbody nt';
      body.setAttribute('aria-busy', 'true');
      body.innerHTML = ntLoadingHtml();
    }
  }
  const current = () => ntGeneration === generation && ntActive() && ntListKey() === scope;
  if (ntProjectScope() && !state.session && typeof loadSession === "function")
    loadSession().then(() => { if (current() && ntLoadedScope === scope && ntReadOnly() && !ntEditState?.dirty) ntRender(); }).catch(() => {});
  const entry = ntCaptureView();
  ntFetch().then(async changed => {
    if (!current() || ntLoadedScope !== scope) return;
    if (entry.edit && !entry.current()) return ntPatchSidebar();
    if (wanted) {
      const selected = ntSel, landed = await ntEnsurePage(wanted);
      if (!current() || ntLoadedScope !== scope || ntSel !== selected) return;
      if (landed || ntById(wanted)) ntSetSel(wanted); else ntSel = null;
    }
    // Another read may have taken the change while "Loading notes" is still up.
    if (changed || wanted || nt$('.nt-loading')) ntRepaint();
  }).catch(() => { if (current()) ntLoadError(); });
}
async function ntFlush({detach = true} = {}) {
  const s = ntEditState;
  if (!s) return true;
  clearTimeout(ntSaveT);
  if ((s.dirty || s.saving) && !await ntSaveNow()) return false;
  if (ntEditState !== s || s.dirty || s.saving) return false;
  if (detach) ntEditState = null;
  return true;
}

function ntRender() {
  const body = nt$("#tbody");
  if (!body) return;
  ntSplitDispose?.(); ntSplitDispose = null;
  const arriving = !!body.querySelector('.nt-loading');
  body.removeAttribute('aria-busy');
  if (!ntScope()) {
    body.className = "tbody";
    body.innerHTML = `<div class="tempty"><div class="ic">${SVG_TINBOX}</div><p class="t">Pick a project first.</p></div>`;
    return;
  }
  if (ntSel == null) {
    body.className = "tbody nt nt-home";
    body.innerHTML = ntHomeHtml();
    ntWireHome(body);
  } else {
    const n = ntById(ntSel);
    if (!n) { ntSel = null; return ntRender(); }
    body.className = "tbody nt nt-detail";
    body.innerHTML = ntDetailHtml(n);
    ntWireDetail(body, n);
  }
  if (arriving) body.classList.add('nt-arriving');
}
// After a background read: rebuild the open page only for newer text with nothing unsaved, so a resting caret stays.
function ntRepaint() {
  const s = ntEditState, n = ntSel ? ntById(ntSel) : null;
  if (s && n && s.id === n.id && s.project === ntScope() && nt$('#ntdoc') && (s.dirty || s.saving || s.revision >= n.revision)) ntRenderCurrent();
  else ntRender();
}
function ntRenderCurrent() {
  if (!ntActive()) return;
  if (ntSel == null) return ntRender();
  ntPatchSidebar();
  ntPatchMeta();
}

function ntAuthorName(n) {
  if (!n.authorId) return "";
  if (n.authorId === state.session?.principal_id) return "you";
  const profile = typeof globalAgentProfile === "function" ? globalAgentProfile(n.authorId) : null;
  return profile?.display_name || profile?.name || "";
}
function ntCardHtml(n) {
  const words = ntWords(n.content);
  return writingCard({id: n.id, title: n.title, updated: n.updatedAt, detail: `${words} ${words === 1 ? 'word' : 'words'}`, icon: n.pinned ? NT_ICO_PIN_TINY : ''});
}
function ntHomeHtml() {
  const count = ntNotes.length, edited = n => Date.parse(n.updatedAt || 0);
  const recent = ntNotes.slice().sort((a, b) => edited(b) - edited(a));
  const today = tToday(), weekAgo = today - 7 * T_DAY;
  const section = (label, rows, icon = "") => rows.length ? `<div class="jrsec"><div class="jreyebrow">${icon}${esc(label)}</div><div class="jrgrid">${rows.map(ntCardHtml).join("")}</div></div>` : "";
  // assigned dates, so later edits do not move a daily entry
  const days = ntNotes.map(n => ({date: String(n.date || n.createdAt || "").slice(0, 10)}));
  return `<div class="jrhome notes-home">
    <div class="jrhhead">
      <div><div class="jrsub">${count} ${count === 1 ? "page" : "pages"}</div></div>
      ${ntReadOnly() ? "" : `<button id="ntnew" class="btn-main" type="button">${ICO_PLUS}New page</button>`}
    </div>
    ${writingHeatmapHtml(days)}
    ${section("Focus", recent.filter(n => n.pinned), NT_ICO_PIN_TINY)}
    ${section("Edited today", recent.filter(n => edited(n) >= today))}
    ${section("Edited last week", recent.filter(n => edited(n) < today && edited(n) >= weekAgo))}
    ${section("All notes", recent)}
    ${!count ? `<div class="jrfaint jrfaint-lg">No pages yet.</div>` : ""}
  </div>`;
}
function ntWireHome(root) {
  root.querySelectorAll(".jrcard").forEach(card => {
    card.onclick = () => ntSelect(card.dataset.id);
    card.oncontextmenu = e => { e.preventDefault(); ntCtxMenu(e.clientX, e.clientY, card.dataset.id); };
  });
  const create = root.querySelector("#ntnew");
  if (create) create.onclick = () => ntCreateNew();
  root.querySelectorAll(".jrhcell[data-key]").forEach(cell => {
    cell.setAttribute("aria-label", cell.getAttribute("data-tip") + ". Open or create a note.");
    cell.onclick = () => ntPickDay(cell.dataset.key);
  });
}

function ntFilterNotes() {
  const query = ntSearch.trim().toLowerCase();
  return query ? ntNotes.filter(n => [n.title, n.content].some(text => (text || "").toLowerCase().includes(query))) : ntNotes;
}
function ntRowHtml(n) {
  // The rename field is painted from ntRenaming, so no repaint loses what is being typed.
  const title = ntRenaming && ntRenaming.id === n.id
    ? `<input class="ntrttl-in" type="text" aria-label="Page title" autocomplete="off" spellcheck="false" value="${esc(ntRenaming.value)}">`
    : `<span class="ntrttl">${esc(n.title?.trim() ? n.title : "Untitled")}</span>`;
  return `<div class="ntrow ${n.id === ntSel ? "on" : ""}" data-id="${esc(n.id)}">
    ${title}<span class="ntrtime">${esc(ntShortTime(n.updatedAt))}</span>
    ${ntReadOnly() ? "" : `<button class="ntrowmenu" type="button" data-id="${esc(n.id)}" aria-haspopup="menu" aria-label="Page menu">${NT_ICO_MORE}</button>`}
  </div>`;
}
// Pinned first, then by month of last edit, in list order.
function ntListGroups(notes) {
  const groups = new Map([["Pinned", []]]);
  for (const n of notes) {
    const label = n.pinned ? "Pinned" : ntMonthLabel(n.updatedAt);
    if (!groups.has(label)) groups.set(label, []);
    groups.get(label).push(n);
  }
  return Array.from(groups, ([label, rows]) => ({label, rows})).filter(group => group.rows.length);
}
function ntListHtml() {
  const filtered = ntFilterNotes();
  return ntListGroups(filtered).map(({label, rows}) => `<div class="ntgroup">${esc(label)}</div>` + rows.map(ntRowHtml).join("")).join("")
    + (filtered.length ? "" : `<div class="ntfaint ntfaint-pad">No pages found.</div>`)
    + (ntPageRequest ? `<div class="ntmore" role="status">Loading…</div>` : "");
}
function ntWireListRows(list) {
  if (!list) return;
  list.querySelectorAll(".ntrow").forEach(row => {
    const {id} = row.dataset;
    row.onclick = e => {
      if (e.target.closest(".ntrowmenu, .ntrttl-in")) return;
      // Double-click is tracked by id: the first click repaints the list away.
      const now = Date.now(), last = ntLastRowClick;
      ntLastRowClick = {id, at: now};
      if (last?.id === id && now - last.at < 500) ntStartRename(id);
      else ntSelect(id);
    };
    row.ondblclick = e => { if (!e.target.closest(".ntrowmenu")) ntStartRename(id); };
    row.oncontextmenu = e => { e.preventDefault(); ntCtxMenu(e.clientX, e.clientY, id); };
  });
  list.querySelectorAll(".ntrowmenu").forEach(button => button.onclick = e => {
    e.stopPropagation();
    const at = button.getBoundingClientRect();
    ntCtxMenu(at.left, at.bottom + 4, button.dataset.id);
  });
  const input = list.querySelector(".ntrttl-in");
  if (!input) return;
  input.oninput = () => { if (ntRenaming) Object.assign(ntRenaming, {value: input.value, start: input.selectionStart, end: input.selectionEnd}); };
  input.onkeydown = event => {
    if (event.key !== "Enter" && event.key !== "Escape") return;
    event.preventDefault();
    event.stopPropagation();
    void ntFinishRename(event.key === "Enter", ntRenaming?.toBody);
  };
  input.onblur = () => {
    // A repaint also blurs: only leaving a still-connected field saves.
    const id = ntRenaming?.id;
    queueMicrotask(() => {
      if (!input.isConnected) ntRestoreRename();
      else if (ntRenaming && ntRenaming.id === id) void ntFinishRename(true);
    });
  };
  input.onclick = event => event.stopPropagation();
}
function ntPatchSidebar() {
  const list = nt$("#ntlist");
  if (!list) return;
  const scroll = list.scrollTop, live = list.querySelector(".ntrttl-in");
  if (live && ntRenaming && live.closest(".ntrow")?.dataset.id === ntRenaming.id)
    Object.assign(ntRenaming, {value: live.value, start: live.selectionStart, end: live.selectionEnd, focused: document.activeElement === live});
  list.innerHTML = ntListHtml();
  list.scrollTop = scroll;
  ntWireListRows(list);
  ntPaintFoot();
  ntRestoreRename();
}
function ntRestoreRename() {
  const rename = ntRenaming, input = rename?.focused && nt$(".ntrttl-in");
  if (!input) return;
  input.focus({preventScroll: true});
  try { input.setSelectionRange(rename.start, rename.end); } catch (_) {}
}
function ntFootHtml() {
  const total = Number.isFinite(ntTotal) ? ntTotal : ntNotes.length;
  return `${total} ${total === 1 ? "page" : "pages"}`;
}
function ntPaintFoot() {
  const foot = nt$("#ntfoot");
  if (foot) foot.textContent = ntFootHtml();
}

function ntMetaHtml(n) {
  const words = ntWords(ntEditState ? ntEditState.lines.join("\n") : n.content);
  const facts = [["date", ntPageDate(n)], ["words", `${words} word${words === 1 ? "" : "s"}`], ["pinned", n.pinned ? "Pinned" : ""]].filter(([, text]) => text)
    .map(([kind, text], i) => `${i ? '<span class="sep" aria-hidden="true">·</span>' : ""}<span class="ntmeta-${kind}">${esc(text)}</span>`).join("");
  const tag = ntScope() === '/root' ? 'div' : 'span';
  const author = ntProjectScope() ? ntAuthorName(n) : "";
  const category = ntProjectScope() && (author || ntReadOnly())
    ? `<span class="ntmeta-category">${[author && `by ${esc(author)}`, ntReadOnly() && "Read only"].filter(Boolean).join(" · ")}</span> ` : "";
  return `${category}${facts} <${tag} id="ntfiling">${ntFilingHtml(n)}</${tag}>`;
}
function ntPaintSaveState() {
  const s = ntEditState, word = nt$("#ntsavestate"), box = nt$('#nterror');
  const text = !s ? "" : s.error ? "Not saved" : s.dirty || s.saving ? "Saving…" : "";
  if (word && word.textContent !== text) { word.textContent = text; word.classList.toggle('failed', text === "Not saved"); }
  if (!box) return;
  box.hidden = !s?.error;
  if (box.hidden) return;
  box.querySelector('span').textContent = s.conflict ? 'This page was changed somewhere else, so your text is not saved.' : `Your text is not saved. ${s.error}`;
  const [retry, other] = box.querySelectorAll('button');
  retry.textContent = s.conflict ? 'Keep my text' : 'Try again';
  retry.onclick = () => void (s.conflict ? ntKeepMine(s) : ntSaveNow());
  other.hidden = !s.conflict;
  other.onclick = () => void ntTakeOther(s);
}
// The server's copy of a page in conflict, or null.
async function ntReadCurrent(s) {
  const at = nt$('#nterror');
  try {
    const row = await api(`${ntEndpoint(s.project)}/${encodeURIComponent(s.id)}`
      + (s.project !== '/root' ? `?target_project_id=${encodeURIComponent(ntProjectId(s.project))}` : ''));
    if (row?.id !== s.id) throw new Error(row?.error);
    return ntEditState === s ? row : null;
  } catch (error) {
    if (ntEditState === s) ntSay(`Could not read the page. ${error?.message || error?.error || ''}`, {at});
    return null;
  }
}
async function ntKeepMine(s) {
  const row = await ntReadCurrent(s);
  if (!row) return;
  s.revision = row.revision; s.content_hash = row.content_hash;
  await ntSaveNow();
}
async function ntTakeOther(s) {
  const row = await ntReadCurrent(s);
  if (!row) return;
  clearTimeout(ntSaveT);
  ntEditState = null;
  if (ntById(s.id)) ntPublishList(ntNotes.map(n => n.id === s.id ? row : n));
  if (ntActive()) ntRender();
}
function ntPatchMeta() {
  const n = ntById(ntSel);
  if (!n) return;
  const meta = nt$("#ntmeta");
  if (meta) meta.innerHTML = ntMetaHtml(n);
  ntPaintUpload();
}

function ntDetailHtml(n) {
  const readOnly = ntReadOnly(), root = ntScope() === '/root', visible = n.ordubashyVisible !== false;
  return `<div class="nted">
    <div class="ntside ${ntListOff ? "off" : ""}" id="ntside" aria-label="Journal pages" ${ntListOff ? "hidden inert" : ""}>
      <div class="ntsidectrl">
        <input id="ntsearch" class="ntsearch-in" placeholder="Search pages…" aria-label="Search pages" value="${esc(ntSearch)}" autocomplete="off" spellcheck="false">
        ${readOnly ? "" : `<button id="ntnew2" class="nticon ntnewpage" type="button" aria-label="New page" title="New page">${ICO_PLUS}</button>`}
      </div>
      <div class="ntdivider"></div>
      <div class="ntlist" id="ntlist">${ntListHtml()}</div>
      <div class="ntfoot" id="ntfoot">${ntFootHtml()}</div>
    </div>
    <div class="nteditor" id="nteditor" tabindex="-1">
      <div class="ntedinner">
        <div class="ntedhead">
          <button id="ntnavtoggle" class="nticon ntnavtoggle" type="button" aria-controls="ntside" aria-expanded="${!ntListOff}" aria-label="${ntListOff ? 'Show' : 'Hide'} Journal pages">${aicon('list','currentColor',16)}</button>
          <span id="ntsavestate" class="ntsavestate"></span>
          <textarea id="nttitle" class="nttitlein" rows="1" placeholder="Untitled"></textarea>
          <div class="ntedctrls" id="ntedctrls">
            ${readOnly ? "" : `<span id="ntuploadwrap">${ntUploadButton(n)}</span>`}
            ${root ? `<button id="ntvisibility" class="nticon ntvisibility${visible ? ' on' : ''}" type="button" role="switch" aria-checked="${visible}" aria-label="Allow Ordubaşı to review this entry" title="${visible ? 'Visible to Ordubaşı' : 'Hidden from Ordubaşı'}">${agentGlyph({role:{id:'ordubashy'}},18)}</button>` : ""}
            ${readOnly ? "" : `<button id="ntdel" class="nticon" type="button" aria-label="Archive page" data-tip="Archive page">${aicon('archive','currentColor',16)}</button>`}
          </div>
        </div>
        <div class="ntmeta" id="ntmeta">${ntMetaHtml(n)}</div>
        ${root ? "" : `<div id="nt-work" class="small" aria-label="Related context"></div>`}
        <div id="nterror" class="ferr" role="alert" hidden><span></span><button class="btn-line btn-sm" type="button">Try again</button><button class="btn-line btn-sm" type="button" hidden>Use the other version</button></div>
        <div class="nthr"></div>
        <div class="nteditorhint">Enter: new block · Shift+Enter: continue this block</div>
        <div class="ntlinewrap" id="ntlinewrap">
          <div class="ntlines" id="ntlines"></div>
          <div class="ntoverlay" id="ntoverlay" hidden>
            <div class="ntoh">What's on your mind today?</div>
            <div class="nto2">Capture a thought, idea, or reflection.</div>
          </div>
        </div>
      </div>
    </div>
  </div>`;
}
function ntSplitMount(layout, side) {
  if (!layout || !side) return () => {};
  const root = ntRoot(), handle = document.createElement('div');
  handle.className = 'ntsplit';
  for (const [name, value] of [['role', 'separator'], ['aria-orientation', 'vertical'], ['aria-label', 'Resize navigation']]) handle.setAttribute(name, value);
  handle.tabIndex = 0;
  layout.appendChild(handle);
  let width = null, drag = null;
  try { const saved = Number.parseFloat(localStorage.getItem(NT_NAV_KEY)); if (saved > 0 && saved < Infinity) width = saved; } catch (_) {}
  const bounds = () => [NT_NAV_MIN, Math.max(NT_NAV_MIN, Math.min(NT_NAV_MAX, Math.round((root.clientWidth || layout.clientWidth || 0) * 0.6)))];
  const clamp = value => { const [min, max] = bounds(); return Math.min(max, Math.max(min, Math.round(value))); };
  const sideWidth = () => side.getBoundingClientRect().width;
  const sync = () => {
    const [min, max] = bounds(), shown = clamp(width === null ? NT_NAV_W : width);
    root.style.setProperty('--nt-side-w', shown + 'px');
    handle.setAttribute('aria-valuemin', String(min));
    handle.setAttribute('aria-valuemax', String(max));
    handle.setAttribute('aria-valuenow', String(Math.round(sideWidth()) || shown));
  };
  const set = value => {
    width = clamp(value);
    sync();
    try { localStorage.setItem(NT_NAV_KEY, String(width)); } catch (_) {}
  };
  const end = () => { drag = null; handle.classList.remove('dragging'); layout.classList.remove('nt-resizing'); };
  const handlers = {
    pointerdown: event => {
      if (event.button > 0) return;
      event.preventDefault();
      drag = {x: event.clientX, w: sideWidth()};
      try { handle.setPointerCapture(event.pointerId); } catch (_) {}
      handle.classList.add('dragging'); layout.classList.add('nt-resizing');
    },
    pointermove: event => { if (drag) set(drag.w + event.clientX - drag.x); },
    pointerup: end, pointercancel: end, lostpointercapture: end,
    dblclick: () => set(NT_NAV_W),
    keydown: event => {
      const next = {ArrowLeft: () => sideWidth() - 16, ArrowRight: () => sideWidth() + 16, Home: () => NT_NAV_W, Escape: () => NT_NAV_W}[event.key];
      if (!next) return;
      set(next());
      event.preventDefault();
    },
  };
  for (const [type, handler] of Object.entries(handlers)) handle.addEventListener(type, handler);
  const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(sync) : null;
  if (observer) observer.observe(root); else window.addEventListener('resize', sync);
  sync();
  return () => { observer?.disconnect(); window.removeEventListener('resize', sync); handle.remove(); };
}
function ntWireDetail(root, n) {
  const $ = selector => root.querySelector(selector);
  const editor = $('#nteditor'), content = $('#ntlinewrap'), navigation = $('#ntside'), toggle = $('#ntnavtoggle');
  const setNavigation = collapsed => {
    ntListOff = collapsed;
    ls('ntlistoff', collapsed ? '1' : '0');
    navigation.hidden = navigation.inert = collapsed;
    navigation.classList.toggle('off', collapsed);
    toggle.setAttribute('aria-expanded', String(!collapsed));
    toggle.setAttribute('aria-label', `${collapsed ? 'Show' : 'Hide'} Journal pages`);
    requestAnimationFrame(() => { ntGrow($('#nttitle')); ntEditor?.placeBalls(); });
  };
  toggle.onclick = () => setNavigation(!ntListOff);
  navigation.onkeydown = event => {
    if (event.key !== 'Escape') return;
    event.preventDefault(); event.stopPropagation();
    setNavigation(true);
    toggle.focus();
  };
  ntSplitDispose?.(); ntSplitDispose = null;
  if (ntMount && ntRoot().matches?.('.agent-journal-host')) ntSplitDispose = ntSplitMount($('.nted'), navigation);
  const zoomKey = JSON.stringify([ntScope(), n.id]), zoom = () => ntContentZoom.get(zoomKey) || 100;
  content.style.zoom = zoom() / 100;
  editor.onkeydown = e => {
    if (!(e.ctrlKey || e.metaKey) || e.altKey || e.isComposing || !['+', '=', '-', '0'].includes(e.key)) return;
    e.preventDefault(); e.stopPropagation();
    ntContentZoom.set(zoomKey, e.key === '0' ? 100 : Math.max(50, Math.min(200, zoom() + (e.key === '-' ? -10 : 10))));
    content.style.zoom = zoom() / 100;
    ntEditor?.placeBalls();
  };
  editor.onpointerdown = e => {
    if (!e.target.isContentEditable && !e.target.closest('input, textarea, button, a, summary')) editor.focus({preventScroll: true});
  };
  if (ntScope() !== '/root') workRelatedChips($('#nt-work'), ntScope(), 'notes', n.id, () => ntFlush());
  const lines = (n.content || "").split("\n"), statuses = {...n.statuses};
  const kept = ntEditState?.dirty && !ntEditState.saving && ntEditState.id === n.id && ntEditState.project === ntScope() ? ntEditState : null;
  const es = ntEditState = kept || {id: n.id, project: ntScope(), revision: n.revision, content_hash: n.content_hash,
    title0: n.title || "", lines0: lines.slice(), statuses0: JSON.stringify(statuses), lines, statuses, dirty: false, saving: false};
  es.title = kept ? kept.title || "" : n.title || "";
  if (ntScope() === '/root' && ntGetUploadAttempt(n.id)) ntUploadUncertainIds.add(n.id);
  const titleEl = nt$("#nttitle");
  titleEl.value = es.title;
  titleEl.readOnly = ntReadOnly() || ntUploadUncertainIds.has(n.id);
  ntGrow(titleEl);
  ntEditor?.destroy();
  ntEditor = ntLinesEditor({
    state: es, host: nt$("#ntlines"), paper: nt$("#ntlinewrap"), overlay: nt$("#ntoverlay"), docId: "ntdoc", gutterId: "ntgutter",
    locked: () => ntEditingLocked(ntSel),
    changed: () => { if (ntEditState === es) { es.dirty = true; ntSchedule(); } },
    save: () => ntSaveNow(),
    blur: () => ntFocusLeft(es),
    extra: {
      get: () => titleEl.value,
      focus: () => document.activeElement === titleEl ? {title: true, start: titleEl.selectionStart, end: titleEl.selectionEnd} : null,
      set: (title, focus) => {
        titleEl.value = es.title = title;
        ntGrow(titleEl);
        if (!focus?.title) return false;
        titleEl.focus();
        titleEl.setSelectionRange(Math.min(focus.start || 0, title.length), Math.min(focus.end || 0, title.length));
        return true;
      },
    },
  });
  const inTitle = e => e.target.closest('#nttitle');
  root.onkeydown = e => {
    const key = e.key?.toLowerCase();
    if (!inTitle(e) || !(e.ctrlKey || e.metaKey) || e.altKey || (key !== 'z' && key !== 'y') || e.isComposing) return;
    e.preventDefault(); e.stopPropagation();
    ntEditor.undoRedo(key === 'y' || e.shiftKey);
  };
  root.onpointerdown = () => ntEditor.rememberSelection();
  root.onbeforeinput = e => {
    if (!inTitle(e)) return;
    if (e.inputType === 'historyUndo' || e.inputType === 'historyRedo') {
      e.preventDefault();
      ntEditor.undoRedo(e.inputType === 'historyRedo');
    } else if (!e.defaultPrevented) ntEditor.rememberSelection();
  };
  titleEl.oninput = () => { ntGrow(titleEl); ntEditState.title = titleEl.value; ntEditState.dirty = true; ntSchedule(); };
  titleEl.onkeydown = e => {
    if (e.key === "Enter") { e.preventDefault(); titleEl.blur(); }
    else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") { e.preventDefault(); ntSaveNow(); }
  };
  titleEl.onblur = () => setTimeout(() => ntFocusLeft(es), 0);

  const click = (selector, action) => { const el = $(selector); if (el) el.onclick = action; };
  click("#ntnew2", () => ntCreateNew(true));
  click("#ntdel", () => void ntArchive(n.id));
  const visibility = $("#ntvisibility");
  click("#ntvisibility", async () => {
    visibility.disabled = true;
    try { await ntToggleVisibility(n.id); } finally { visibility.disabled = false; }
  });
  const search = $("#ntsearch"), generation = ntGeneration;
  let timer = null;
  search.oninput = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      if (ntGeneration !== generation) return;
      ntSearch = search.value;
      ntPatchSidebar();
      if (ntSearch.trim()) void ntLoadAll();
    }, 80);
  };
  const list = $("#ntlist");
  if (list) list.onscroll = () => { if (ntNext && !ntPageRequest && list.scrollTop + list.clientHeight >= list.scrollHeight - 200) void ntLoadMore(); };
  ntWireListRows(list);
  ntRestoreRename();
  ntWireUpload();
  ntWatchFiling();
  ntPaintSaveState();
  if (kept && !kept.conflict) ntSaveIn(NT_SAVE_MS);
}

let ntEditor = null;
const NT_SAVE_MS = 1000, NT_RETRY_MS = 15000;
function ntGrow(ta) { ta.style.height = "auto"; ta.style.height = ta.scrollHeight + "px"; }
function ntSaveIn(ms) { clearTimeout(ntSaveT); ntSaveT = setTimeout(() => void ntSaveNow(), ms); }
function ntSchedule() {
  ntEditor?.record();
  ntPaintSaveState();
  ntPaintUpload();
  if (!ntEditState?.conflict) ntSaveIn(NT_SAVE_MS);   // a conflict waits for the owner's choice
}
function ntFocusLeft(es) {
  if (ntEditState !== es || !es.dirty || es.conflict) return;
  if (document.hasFocus() && nt$('#tbody')?.contains(document.activeElement)) return;
  void ntSaveNow();
}
async function ntSaveNow() {
  const s = ntEditState;
  if (!s) return false;
  const before = s.saving ? s.savePromise : s.rowWrite;   // one write of a page at a time: it yields the next revision
  if (before) {
    const saving = s.saving;
    await before;
    if (ntEditState !== s || (saving && s.error)) return false;
    return ntSaveNow();
  }
  clearTimeout(ntSaveT);
  const titleEl = nt$("#nttitle");
  if (!titleEl) return;
  ntPruneStatuses(s);
  const title = titleEl.value, content = s.lines.join("\n"), statuses = JSON.stringify(s.statuses);
  s.error = null; s.conflict = false;
  if (title === s.title0 && content === s.lines0.join("\n") && statuses === s.statuses0) { s.dirty = false; ntPaintSaveState(); return true; }
  s.saving = true;
  ntPaintSaveState();
  let refusal = null;
  s.savePromise = ntPatch(s.project, s.id, {title, content, statuses: JSON.parse(statuses), expected_revision: s.revision, expected_content_hash: s.content_hash},
    undefined, undefined, reply => { refusal = reply; s.error = reply.error; });
  const r = await s.savePromise;
  if (ntEditState !== s) return;
  s.saving = false;
  if (r) {
    Object.assign(s, {lastSaved: r, title0: title, title, lines0: content.split('\n'), statuses0: statuses, revision: r.revision, content_hash: r.content_hash});
    s.dirty = titleEl.value !== title || s.lines.join('\n') !== content || JSON.stringify(s.statuses) !== statuses;
    if (s.dirty) ntSchedule();
    ntPatchMeta();
    ntPatchSidebar();
  } else {
    s.dirty = true;
    s.error ||= 'Qorqbot did not answer.';
    s.conflict = refusal?.httpStatus === 409 || ['revision_conflict', 'conflict'].includes(refusal?.coreError?.code);
    if (!s.conflict) ntSaveIn(NT_RETRY_MS);
  }
  ntPaintSaveState();
  return !!r && !s.dirty;
}
const ntUnsaved = () => !!ntEditState && (ntEditState.dirty || ntEditState.saving);
const ntSaveLeaving = () => { if (ntEditState?.dirty && !ntEditState.conflict) void ntSaveNow(); };
document.addEventListener('visibilitychange', () => { if (document.hidden) ntSaveLeaving(); });
window.addEventListener('pagehide', ntSaveLeaving);
window.addEventListener('beforeunload', event => {
  if (!ntUnsaved()) return;
  ntSaveLeaving();
  event.preventDefault();
  event.returnValue = '';
});

function ntSelect(id) { return ntNavigate({id}); }
function ntCreateNew(rename = false) {
  return ntNavigate({create: {title: ntProjectScope() ? 'Project note' : 'Daily'}, rename});
}
function ntCaptureView() {
  const project = ntScope(), generation = ntGeneration, selected = ntSel, edit = ntEditState, editor = ntEditor;
  const current = () => ntActive() && ntGeneration === generation && ntScope() === project && ntSel === selected && ntEditState === edit && ntEditor === editor;
  return {project, selected, edit, current};
}
async function ntNavigate({id, create, rename}) {
  if (!create && id === ntSel) return;
  const {project, selected, edit, current} = ntCaptureView();
  if (!await ntFlush({detach: false}) || !current()) return;
  if (create) {
    try {
      const made = await ntCreate(create, project);
      if (!current() || !made?.id) return;
      id = made.id;
      await ntFetch(current);
    } catch (_) {
      if (current()) ntSay(id ? 'The page was created, but the list could not be read. Try again.' : 'The page was not created. Try again.');
      return;
    }
    if (!current()) return;
  }
  if (id && !ntById(id) && !await ntEnsurePage(id)) id = null;
  if (!current()) return;
  if ((edit?.dirty || edit?.saving) && !await ntSaveNow()) return;
  if (!current() || edit?.dirty || edit?.saving) return;
  if (edit?.lastSaved && edit.project === project && edit.id === selected) {
    const row = ntById(selected);
    if (row && row.revision < edit.lastSaved.revision) Object.assign(row, edit.lastSaved);
  }
  ntEditState = null;
  ntSetSel(id);
  ntRender();
  if (id && rename) ntStartRename(id, {toBody: true});
}

const ntPendingPins = new Map();
function ntPinMatchesRow(pin, row) {
  return pin?.row === row && pin.pinned === row.pinned && pin.confirmed.revision === row.revision && pin.confirmed.content_hash === row.content_hash;
}
function ntRenderPin(id) {
  if (!ntSel || ntSel === id) ntRenderCurrent();
  else ntPatchSidebar();
}
async function ntTogglePin(n) {
  const {id} = n, page = ntPageKey(id), previous = ntPendingPins.get(page);
  // Repeated toggles all roll back to the last confirmed row.
  const confirmed = ntPinMatchesRow(previous, n) ? previous.confirmed : {pinned: n.pinned, revision: n.revision, content_hash: n.content_hash};
  const pin = {page, row: n, pinned: !n.pinned, confirmed, live: () => ntActive() && ntPageKey(id) === page};
  ntPendingPins.set(page, pin);
  n.pinned = pin.pinned;
  ntRenderPin(id);
  pin.rejected = current => {
    if (!pin.live() || ntPendingPins.get(page) !== pin) return;
    ntPendingPins.delete(page);
    const row = ntById(id);
    if (!row) return;
    if (row.pinned === pin.pinned) {
      if (!ntPinMatchesRow(pin, row)) return;
      row.pinned = pin.confirmed.pinned;
    }
    ntRenderPin(id);
    if (ntSel && !nt$(`#ntside:not([hidden]) .ntrow[data-id="${CSS.escape(id)}"]`)) return;
    if ((!ntSel || ntSel === id) && !current) return;
    return `Couldn’t ${pin.pinned ? 'pin' : 'unpin'} ${row.title?.trim() || 'the page'}. Try again.`;
  };
  try { await ntUpdateRow(n, {pinned: pin.pinned}, pin); }
  finally { if (ntPendingPins.get(page) === pin) ntPendingPins.delete(page); }
}
async function ntUpdateRow(n, fields, pin) {
  const {project, selected, edit, current} = ntCaptureView();
  const {id} = n, open = edit && selected === id && edit.id === id && edit.project === project;
  if (open && edit.saving) {
    while (edit.saving && current()) await edit.savePromise;
    if (!current()) return;
    n = ntById(id);
    if (!n) return;
    if (pin && ntPendingPins.get(pin.page) === pin) {
      pin.row = n;
      pin.confirmed = {pinned: n.pinned, revision: n.revision, content_hash: n.content_hash};
      n.pinned = pin.pinned;
      ntRenderPin(id);
    }
  }
  const {revision, content_hash} = n;
  const write = (async () => {
    const r = await ntPatch(project, id, {...fields, expected_revision: revision, expected_content_hash: content_hash}, current, pin);
    if (current() && r && open && r.id === id && edit.revision === revision && edit.content_hash === content_hash) {
      Object.assign(edit, {lastSaved: r, revision: r.revision, content_hash: r.content_hash});
      if ('title' in fields) {
        edit.title0 = edit.title = r.title;
        const field = nt$("#nttitle");
        if (field) { field.value = r.title; ntGrow(field); }
      }
    }
    return r;
  })();
  if (open) {
    const pending = edit.rowWrite = Promise.allSettled([edit.rowWrite, write]).then(() => { if (edit.rowWrite === pending) edit.rowWrite = null; });
  }
  const r = await write;
  if (!current() || !r) return;
  if ('title' in fields) ntPatchSidebar();
  const refresh = () => current() && (!pin || ntPendingPins.get(pin.page) === pin);
  if (refresh()) await ntFetch(refresh);
  if (current()) ntRenderCurrent();
}
function ntStartRename(id, {toBody = false} = {}) {
  const n = ntById(id);
  if (!n || ntReadOnly()) return;
  const value = n.title || "";
  ntRenaming = {id, value, start: 0, end: value.length, focused: true, toBody};
  ntPatchSidebar();
  ntRestoreRename();
}
async function ntFinishRename(save, moveToBody = false) {
  const rename = ntRenaming;
  if (!rename) return;
  const n = ntById(rename.id), input = nt$(".ntrttl-in");
  const value = (input ? input.value : String(rename.value || "")).trim();
  ntRenaming = null;
  ntPatchSidebar();
  if (moveToBody) requestAnimationFrame(() => { try { ntEditor?.focusLine(0, 0); } catch (_) {} });
  if (!save || !n || value === (n.title || "").trim()) return;
  return ntUpdateRow(n, {title: value});
}
async function ntArchive(id) {
  const project = ntScope(), generation = ntGeneration, here = () => ntGeneration === generation && ntActive() && ntScope() === project;
  if (ntSel === id && !await ntFlush({detach: false})) return void ntSay('The page has unsaved text, so it was not archived.');
  const n = ntById(id);
  if (!n || !here()) return;
  let archived;
  try { archived = await ntArchiveReq('delete', id, n, project); }
  catch (error) { if (here()) ntSay(`The page was not archived. ${error.message}`); return; }
  if (!here()) return;
  const open = ntSel === id;
  if (open) {
    const ordered = ntListGroups(ntFilterNotes()).flatMap(group => group.rows);
    const at = ordered.findIndex(x => x.id === id);
    ntEditState = null;
    ntSetSel(at < 0 ? null : (ordered[at + 1] || ordered[at - 1])?.id || null);
  }
  ntPublishList(ntNotes.filter(x => x.id !== id));
  if (ntTotal) ntTotal -= 1;
  if (open || !ntSel) ntRender(); else ntRenderCurrent();
  ntSay('Archived.', {error: false, ms: 9000, action: {label: 'Undo', run: async () => {
    try { await ntArchiveReq('restore', id, archived, project); }
    catch (error) { throw new Error(`The page is still archived. ${error.message}`); }
    if (!here()) return;
    await ntFetch();
    if (open && here() && ntById(id)) await ntSelect(id); else if (here()) ntRenderCurrent();
  }}});
  try { await ntFetch(here); if (here()) ntRepaint(); } catch (_) {}
}
async function ntToggleVisibility(id) {
  const project = ntScope(), generation = ntGeneration, here = () => ntGeneration === generation && ntActive() && ntScope() === project;
  if (ntSel === id && !await ntFlush({detach: false})) return;
  const n = ntById(id);
  if (!n || !here()) return;
  const hide = n.ordubashyVisible !== false;
  await ntUpdateRow(n, {ordubashy_visible: !hide});
  const button = nt$("#ntvisibility"), row = ntById(id);
  if (!here() || !row || (row.ordubashyVisible === false) !== hide) return;
  if (button && ntSel === id) { button.classList.toggle('on', !hide); button.setAttribute('aria-checked', String(!hide)); }
  ntSay(hide ? 'Ordubashy no longer reads this page.' : 'Ordubashy can read this page.', {error: false});
}
function ntCtxMenu(x, y, id) {
  const n = ntById(id);
  if (!n || ntReadOnly()) return;
  const items = [
    {label: "Rename", icon: ICO_PENCIL, onClick: () => ntStartRename(n.id)},
    {label: n.pinned ? "Unpin" : "Pin", icon: n.pinned ? NT_ICO_PINOFF : ICO_PIN, onClick: () => ntTogglePin(n)},
  ];
  if (!ntMount?.root.closest?.(".agent-journal-host")) items.push({label: "Add to Context", icon: ICO_UPLOAD, onClick: () => ntDoUpload(n.id)});
  if (ntProjectScope() && typeof recordMoveOpen === 'function') items.push({label: "Move to project…", icon: RECORD_MOVE_ICON,
    onClick: () => recordMoveOpen({kind: 'note', record: {id: n.id, title: n.title}, sourceSlug: ntScope(), sourceProjectId: ntProjectId(ntScope()),
      onMoved: async () => { await ntFetch(); if (ntSel === n.id) ntSetSel(null); ntRender(); }})});
  if (ntScope() === '/root') items.push({label: n.ordubashyVisible === false ? "Show to Ordubashy" : "Hide from Ordubashy", icon: NT_ICO_EYE,
    onClick: () => void ntToggleVisibility(n.id)});
  items.push({label: "Archive", icon: aicon('archive', 'currentColor', 16), onClick: () => void ntArchive(n.id)});
  ctxMenu(x, y, items);
}
async function ntPickDay(date) {
  const existing = ntNotes.find(n => String(n.date || n.createdAt || "").slice(0, 10) === date);
  if (existing) return ntSelect(existing.id);
  if (ntReadOnly()) return;
  return ntNavigate({create: {date, ...(ntProjectScope() ? {title: 'Project note'} : {})}});
}

function ntUploadButton(n) {
  const edit = ntEditState?.id === n.id ? ntEditState : null, busy = ntUploadingIds.has(n.id);
  let disabled, label;
  if (ntScope() === '/root') {
    disabled = busy || !String((edit ? edit.lines.join("\n") : n.content) || "").trim();
    label = ntGetUploadAttempt(n.id) ? "Retry" : "Add to Context";
  } else {
    disabled = busy || (!edit?.dirty && (!n.content.trim() || (n.uploadId && !n.changedSinceUpload)));
    label = n.uploadId ? "Send updated version" : "Add to Context";
  }
  return `<button class="btn-line btn-sm" id="ntupload" type="button"${disabled ? " disabled" : ""}>${ICO_UPLOAD}${busy ? "Submitting…" : label}</button>`;
}
function ntFilingHtml(n) {
  const dirty = ntEditState?.id === n.id && ntEditState.dirty;
  if (ntScope() === '/root') return (n.filerSubmissions || []).map(submission => {
    const id = esc(submission.uploadId);
    return `<div class="ntfilingrow" data-upload-id="${id}">${srcFilingLine(submission.filing, {changed: submission.changedSinceSubmission || dirty})}`
      + `<a class="ntmetalink" target="_blank" rel="noopener" href="#/global/context/library/${encodeURIComponent(submission.uploadId)}">View in Context</a>`
      + `${submission.filing?.retryable === true ? `<button class="ntmetalink ntretryfiler" type="button" data-upload-id="${id}">Retry</button>` : ""}</div>`;
  }).join("");
  if (!n.uploadId) return "";
  const f = n.filing;
  return `${srcFilingLine(f, {changed: n.changedSinceUpload || dirty})}
    ${f ? '<button class="ntmetalink" id="ntviewcontext" type="button">View in Context</button>' : ""}
    ${f?.retryable === true ? '<button class="ntmetalink" id="ntretry" type="button">Retry</button>' : ""}`;
}
function ntWireUpload() {
  const n = ntById(ntSel);
  if (!n) return;
  const button = nt$("#ntupload");
  if (button) button.onclick = () => ntDoUpload(n.id);
  if (ntScope() === '/root') {
    nt$$('.ntretryfiler').forEach(retry => retry.onclick = () => ntRetryFiling(retry.dataset.uploadId));
    return;
  }
  const view = nt$("#ntviewcontext");
  if (view) view.onclick = async () => {
    const project = ntScope();
    if (!await ntFlush() || ntScope() !== project) return;
    state.ctx = "_source/" + n.uploadId;
    goTab("context");
  };
  const retry = nt$("#ntretry");
  if (retry) retry.onclick = () => ntRetryFiling(n.uploadId);
}
function ntRetryFiling(uploadId) {
  const where = ntScope(), scope = where === '/root' ? {kind: 'root'} : {kind: 'project', id: where};
  const noteId = ntSel, wrap = nt$("#ntuploadwrap"), generation = ntGeneration, note = ntById(noteId);
  const shown = (where === '/root' ? note?.filerSubmissions?.find(item => item.uploadId === uploadId)?.filing : note?.filing)?.document_revision;
  const live = () => ntGeneration === generation && ntActive() && ntScope() === where && ntSel === noteId && !!wrap?.isConnected && nt$("#ntuploadwrap") === wrap;
  return srcAct({scope, op: 'context_retry', target: uploadId, live,
    inspect: srcRevisionInspect(scope, uploadId, shown), success: 'Requested.',
    report: (text, tone) => { if (tone !== 'info' && live()) ntSay(text, {at: wrap}); },
    refresh: async quiet => { if (quiet === true || !live()) return; await ntFetch(); if (!live()) return; ntPaintUpload(); ntWatchFiling(); }});
}
function ntPaintUpload() {
  if (!ntActive()) return;
  const n = ntById(ntSel);
  if (!n) return;
  const wrap = nt$("#ntuploadwrap"), status = nt$("#ntfiling");
  if (wrap) wrap.innerHTML = ntUploadButton(n);
  if (status) status.innerHTML = ntFilingHtml(n);
  ntWireUpload();
}
// Global keeps the exact request until its outcome is known, so a retry repeats the same key and version.
async function ntDoUpload(id) {
  if (ntUploadingIds.has(id)) return;
  const scope = ntScope(), generation = ntGeneration, root = scope === '/root';
  let locked = [], uncertain = false, attempt = null;
  const settle = () => { if (root) ntClearUploadAttempt(id); ntUploadUncertainIds.delete(id); };
  ntUploadingIds.add(id);
  ntPaintUpload();
  try {
    attempt = root ? ntGetUploadAttempt(id) : null;
    if (attempt) ntUploadUncertainIds.add(id);
    else {
      if (ntEditState && !await ntSaveNow()) return;
      if (ntGeneration !== generation || ntScope() !== scope || ntEditState?.dirty) return;
      const n = ntById(id);
      if (!n) return;
      attempt = {idempotency_key: newRequestId(), document_id: id, expected_revision: n.revision, expected_content_hash: n.content_hash};
      if (root) ntPutUploadAttempt(id, attempt);
    }
    locked = [...nt$$('#nttitle')];
    locked.forEach(el => el.readOnly = true);
    ntEditor?.setEditable(false);
    const request = {...attempt, ...ntTarget(scope)};
    delete request.document_id;
    const r = ntTargetMissing(scope) ? {error: 'This project is unavailable.'} : await post(`${ntEndpoint(scope)}/${encodeURIComponent(id)}/upload`, request);
    if (r?.error || r?.status === 'error') {
      settle();
      ntSay(`The page was not added to the Context queue. ${typeof r.error === 'string' ? r.error : ''}`);
      return;
    }
    if (r?.status === "signoff_required") {
      settle();
      ntSay('This waits for your approval.', {error: false});
      return;
    }
    if (!['accepted', 'ok'].includes(r?.status)) throw new Error('The filing response was uncertain.');
    settle();
    if (ntGeneration !== generation || ntScope() !== scope) return;
    await ntFetch();
    if (!root) {
      const fresh = ntById(id), es = ntEditState;
      if (fresh && es?.id === id && es.project === scope) { es.revision = fresh.revision; es.content_hash = fresh.content_hash; }
    }
    ntSay('Added to the Context queue.', {error: false});
    ntWatchFiling();
  } catch (error) {
    uncertain = root && !!attempt;
    if (uncertain) ntUploadUncertainIds.add(id);
    ntSay(uncertain ? 'It is not known whether the page reached the Context queue. Press Retry to check.' : 'The page was not added to the Context queue. Try again.');
  } finally {
    ntUploadingIds.delete(id);
    if (!uncertain) { locked.forEach(el => el.readOnly = false); ntEditor?.setEditable(!ntEditingLocked(id)); }
    ntPaintUpload();
  }
}
function ntUploadAttemptStorageKey(id) { return `nt-filer-upload:${id}`; }
function ntGetUploadAttempt(id) {
  try { const value = JSON.parse(localStorage.getItem(ntUploadAttemptStorageKey(id))); return value?.idempotency_key && value.document_id === id ? value : null; }
  catch (_) { return null; }
}
function ntPutUploadAttempt(id, value) { try { localStorage.setItem(ntUploadAttemptStorageKey(id), JSON.stringify(value)); } catch (_) {} }
function ntClearUploadAttempt(id) { try { localStorage.removeItem(ntUploadAttemptStorageKey(id)); } catch (_) {} }
function ntWatchFiling() {
  clearTimeout(ntFilingPoll);
  ntFilingPoll = null;
  const scope = ntScope(), generation = ntGeneration;
  const busy = ntNotes.some(n => scope === '/root' ? (n.filerSubmissions || []).some(sub => srcActive(sub.filing)) : srcActive(n.filing));
  if (!ntActive() || !busy) return;
  ntFilingPoll = setTimeout(async () => {
    if (ntGeneration !== generation || ntScope() !== scope || !ntActive()) return;
    try { await ntFetch(); ntPaintUpload(); } catch (_) {}
    if (ntGeneration === generation) ntWatchFiling();
  }, 3000);
}
onChange(['context_queue'], null, async () => {
  if (!ntActive() || !ntNotes.some(n => n.uploadId || (n.filerSubmissions || []).length)) return;
  const scope = ntScope(), generation = ntGeneration;
  try { await ntFetch(); if (ntGeneration === generation && ntActive() && ntScope() === scope) { ntPaintUpload(); ntWatchFiling(); } } catch (_) {}
});

function journalMount(root, options = {}) {
  if (!root) return null;
  if (ntMount) journalDispose();
  const mount = ntMount = {root, scope: options.scope || '/root', dead: false,
    live: typeof options.isCurrent === 'function' ? options.isCurrent : () => root.isConnected};
  ntGeneration++;
  clearTimeout(ntSaveT); clearTimeout(ntFilingPoll); ntFilingPoll = null;
  if (ntLoadedScope !== mount.scope) [ntNotes, ntNext, ntTotal, ntLoadedPages, ntLoadedScope] = [[], null, null, 0, null];
  ntSel = null; ntSearch = ''; ntRestoredProject = null;
  if (ntEditState && !ntEditState.dirty) ntEditState = null;
  root.innerHTML = '<section id="tbody" class="tbody nt" aria-label="Journal"></section>';
  ntOpenView();
  const current = () => ntMount === mount && !mount.dead;
  return {
    root,
    fetch: () => current() ? ntFetch() : Promise.resolve(null),
    select: id => current() ? ntSelect(id) : Promise.resolve(),
    flush: () => current() ? ntFlush() : Promise.resolve(true),
    dirty: () => current() && !!ntEditState && (ntEditState.dirty || ntEditState.saving),
    dispose: () => current() ? journalDispose() : false,
  };
}
// Stops being live at once; an edit in flight is still saved, and an unsavable draft is kept.
function journalDispose() {
  const mount = ntMount;
  if (!mount) return false;
  mount.dead = true;
  ntGeneration++;
  ntEditor?.destroy(); ntEditor = null;
  ntSplitDispose?.(); ntSplitDispose = null;
  ntRenaming = null;
  clearTimeout(ntSaveT); clearTimeout(ntFilingPoll); ntFilingPoll = null;
  const edit = ntEditState;
  const finish = saved => {
    if (ntMount === mount) {
      ntMount = null;
      if (saved || !ntEditState || !(ntEditState.dirty || ntEditState.saving)) ntEditState = null;
    }
    mount.root.replaceChildren();
  };
  if (edit && (edit.dirty || edit.saving)) ntFlush().then(finish, () => finish(false));
  else finish(true);
  return true;
}
