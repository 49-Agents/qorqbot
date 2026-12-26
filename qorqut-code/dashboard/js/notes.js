// Notes: free-text blocks and dash items, autosave, activity board and Context snapshots.
// The text surface is the shared lines editor (js/lines-editor.js); this file owns pages, saving and filing.
const ntUploadingIds = new Set();
const ntUploadUncertainIds = new Set();
let ntFilingPoll = null;

// notes view state
let ntSel = null;                   // selected note id, or null for the homepage
let ntNotes = [];                   // cache of the /notes fetch
let ntSearch = "";                  // detail sidebar search (in-memory filter)
let ntNext = null;                  // cursor of the next navigation page (null: every page is loaded)
let ntTotal = null;                 // pages the server counts, when it has told us
let ntLoadedPages = 0;              // pages of NT_PAGE held now: a refresh reloads as many as were scrolled to
let ntPageRequest = null;           // the page request in flight (one at a time)
let ntRead = 0, ntAppliedRead = 0;   // list order belongs to the newest refresh that has landed
const ntPageReads = new Map();       // result order only while lookups for the same page overlap
let ntRenaming = null;              // the row being renamed in place: {id, value, start, end, focused, toBody}
let ntLastRowClick = null;          // {id, at} of the last row click: a second one is a double-click even
                                    // when the first repainted the list out from under the second one
let ntSplitDispose = null;          // releases the navigation divider's observer (see ntSplitMount)
const NT_PAGE = 30;                 // the navigation asks for this many pages of rows at a time
const NT_NAV_W = 280, NT_NAV_MIN = 240, NT_NAV_MAX = 520, NT_NAV_KEY = 'qorqbot.journalNavWidth';
const ntContentZoom = new Map();    // per scope/page, retained during this browser session

// ---- host
// A native mount (the dashboard's right-side agent pane) supplies the element every DOM query is scoped to
// and the explicit scope it edits, so the editor never reads or writes the surrounding page's navigation
// state (tView/state.scope) and never reaches into another pane's elements. Without a mount the editor keeps
// its original contract: this page's own document, with view and scope coming from tView/state.scope.
let ntMount = null;                 // { root, scope, live(), dead }
// Bumped whenever a mount starts or is retired. Every read records it, so a response can only land in
// the editor that started it. The unmounted document path never bumps it and keeps its old contract.
let ntGeneration = 0;
const ntRoot = () => ntMount ? ntMount.root : document;
const nt$ = (sel, el = ntRoot()) => el.querySelector(sel);
const nt$$ = (sel, el = ntRoot()) => el.querySelectorAll(sel);
const ntLive = () => !!ntMount && !ntMount.dead && ntMount.live();
const ntPaneWidth = () => (ntMount ? ntMount.root.getBoundingClientRect().width : innerWidth) || innerWidth;
// remember what was open (a note id, or "" for the homepage) per project
const ntScope = () => ntMount ? ntMount.scope
  : state.scope === 'global' || tView === 'globalNotes' ? '/root' : tView === 'projectNotes' && state.project ? state.project : null;
const ntEndpoint = (scope = ntScope()) => scope === '/root' ? '/root/notes' : `/project/${encodeURIComponent(scope)}/notes`;
const ntActive = () => ntMount ? ntLive() : tView === 'notes' || tView === 'globalNotes' || tView === 'projectNotes';
const ntProjectScope = () => !!ntScope() && ntScope() !== '/root';
// Project notes are ordinary documents of one project. The routes keep the URL slug, but `target_project_id` is the stable
// project UUID from the project directory, resolved from the slug captured when the operation started (never a slug, never the
// currently selected project). Root/private requests carry no target. A project with no known id sends nothing and fails.
const ntProjectId = slug => { const b = (state.projects || []).find(x => x.slug === slug); return b?.id || b?.project_id || null; };
const ntTarget = (slug = ntScope()) => slug && slug !== '/root' ? {target_project_id: ntProjectId(slug)} : {};
const ntTargetMissing = slug => !!slug && slug !== '/root' && !ntProjectId(slug);
// Only the owner writes from this dashboard; other humans read.
const ntReadOnly = () => ntProjectScope() && state.session?.is_owner === false;
const ntListKey = () => ntScope();
const ntPageKey = id => JSON.stringify([ntGeneration, ntScope(), id]);
const ntKey = () => `nt:${ntListKey()}`;
function ntSetSel(id) {
  ntSel = id;
  if (ntScope()) ls(ntKey(), id || "");
}
const ntEditingLocked = id => ntReadOnly() || ntUploadingIds.has(id) || ntUploadUncertainIds.has(id);
let ntLoadedScope = null;
let ntRestoredProject = null;           // list key whose saved selection we've already applied this session
let ntListOff = ls("ntlistoff") === "1";   // sidebar collapsed, persisted
let ntEditState = null;             // { id, project, title0, lines0[], statuses0(json), lines[], statuses{}, dirty, saving, error, conflict }
let ntSaveT = null;                 // the save that waits for a pause in typing

// icons (notes-local; the generic ICO_PIN/ICO_PENCIL used in the context menu below come
// from js/agents.js, same as journal's).
const NT_ICO_PIN_TINY = `<svg class="ntpt" viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/></svg>`;
const NT_ICO_PINOFF = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 17v5"/><path d="M15 9.34V6a2 2 0 0 0 0-4H9.55"/><path d="M9 9.35V6a2 2 0 0 1 2-2h1.53"/><path d="m2 2 20 20"/><path d="M9.51 9.51 5 15.24V16a1 1 0 0 0 1 1h9.53"/></svg>`;

const NT_ICO_MORE = `<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.7"/><circle cx="12" cy="12" r="1.7"/><circle cx="19" cy="12" r="1.7"/></svg>`;
const NT_ICO_EYE = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>`;

// ---- helpers
const ntWords = c => { const s = String(c || "").trim(); return s ? s.split(/\s+/).length : 0; };
// the list's short date: relativeTime without its " ago" ("3h", "2d", "Nov 17")
const ntShortTime = iso => { const t = relativeTime(iso); return t === "just now" ? "now" : t.replace(/ ago$/, ""); };
// month bucket of an instant in the installation zone: "This month", "October", "December 2025"
function ntMonthLabel(iso) {
  const t = Date.parse(iso || ""); if (isNaN(t)) return "Earlier";
  const parts = at => Object.fromEntries(new Intl.DateTimeFormat("en-US", {year: "numeric", month: "long", timeZone: SJ_ZONE})
    .formatToParts(new Date(at)).map(p => [p.type, p.value]));
  const d = parts(t), now = parts(Date.now());
  if (d.year === now.year && d.month === now.month) return "This month";
  return d.year === now.year ? d.month : `${d.month} ${d.year}`;
}
// the page's own date for the line under the title: its assigned day, else when it was made
function ntPageDate(n) {
  const raw = String(n.date || n.createdAt || ""); if (!raw) return "";
  const literal = /^\d{4}-\d{2}-\d{2}$/.test(raw), t = Date.parse(literal ? `${raw}T00:00:00Z` : raw);
  if (isNaN(t)) return "";
  return new Date(t).toLocaleDateString(undefined, {month: "short", day: "numeric", year: "numeric", timeZone: literal ? "UTC" : SJ_ZONE});
}



// ---- data
// One navigation page of rows: the server's own order (pinned, newest edit, id) and a cursor.
const ntPageUrl = (project, cursor = null) => `${ntEndpoint(project)}?limit=${NT_PAGE}`
  + (project !== '/root' ? `&target_project_id=${encodeURIComponent(ntProjectId(project))}` : '')
  + (cursor ? `&cursor=${encodeURIComponent(cursor)}` : '');
// Keep membership and order from the newer list. A save or a concurrent read can
// already have a higher revision for an individual page. Keep that whole row.
function ntMergeRevisions(list, other) {
  const byId = new Map(other.map(row => [row.id, row]));
  return list.map(row => {
    const newer = byId.get(row.id);
    return newer?.revision > row.revision ? newer : row;
  });
}
function ntPublishList(list) {
  ntNotes = list;
  if (ntScope() === '/root' && typeof focusJournal !== 'undefined') focusJournal.remember(list);
}
async function ntFetch(current = () => true) {
  if (!ntScope()) { ntNotes = []; ntNext = null; ntTotal = null; ntLoadedPages = 0; ntLoadedScope = null; return; }
  const key = ntListKey(), project = ntScope(), owner = ntMount, generation = ntGeneration;
  // Notes that are not on the screen (a phone showing the Chat) let the first content of the page go first.
  if (typeof pageStart !== 'undefined' && owner?.root.isConnected && owner.root.checkVisibility?.() === false) {
    await new Promise(pageStart.later);
    if (ntMount !== owner || ntGeneration !== generation || ntListKey() !== key || !current()) return;
  }
  if (ntTargetMissing(project)) throw new Error('This project is unavailable.');
  const read = ++ntRead, before = ntNotes;
  // The first page, then as many further pages as the owner had already scrolled through: a refresh after an
  // edit leaves the list as far as it was, instead of jumping back to the newest page.
  const wanted = Math.max(1, ntLoadedPages);
  const rows = [], seen = new Set();
  let cursor = null, next = null, total = null, loaded = 0;
  for (let page = 0; page < wanted; page++) {
    const r = await api(ntPageUrl(project, cursor));
    // The read belongs to the editor that started it: once that mount is gone the response can neither
    // replace this list nor be painted into a later mount (both mounts read the same Global scope).
    if (ntMount !== owner || ntGeneration !== generation || ntListKey() !== key || !current()) return;
    if (!Array.isArray(r?.items)) {
      if ([401, 403].includes(r?.httpStatus)) {
        ntAppliedRead = ntRead; // no in-flight snapshot can repopulate a denied list
        ntPageReads.clear();
        ntNotes = []; ntNext = null; ntTotal = null; ntLoadedPages = 0; ntLoadedScope = null;
      }
      throw new Error(r?.error || "Couldn't load notes.");
    }
    for (const row of r.items) if (!seen.has(row.id)) { seen.add(row.id); rows.push(row); }
    loaded++;
    next = r.next_cursor || null; total = Number.isFinite(r.total) ? r.total : total;
    cursor = next;
    if (!cursor) break;
  }
  const superseded = read <= ntAppliedRead;
  if (superseded && ntLoadedScope !== key) return;
  let list = rows;
  if (superseded) list = ntMergeRevisions(ntNotes, rows);
  else if (ntLoadedScope === key && ntNotes !== before) list = ntMergeRevisions(rows, ntNotes);
  const changed = ntLoadedScope !== key || JSON.stringify(ntNotes) !== JSON.stringify(list);
  if (!superseded) {
    ntAppliedRead = read;
    ntLoadedScope = key; ntNext = next; ntTotal = total; ntLoadedPages = loaded;
    // A refresh confirms only the pages it returned. An omitted page can
    // still have overlapping lookups after the selection changes.
    if (ntPageReads.size) for (const id of seen) {
      const reads = ntPageReads.get(ntPageKey(id));
      if (reads) reads.found = Math.max(reads.found, read);
    }
  }
  if (changed) ntPublishList(list);
  // The open page can be older than the loaded pages: a refresh keeps it in the list instead of dropping it.
  if (ntSel && !ntById(ntSel)) await ntEnsurePage(ntSel);
  return changed;
}
const ntById = id => ntNotes.find(n => n.id === id);
// A page remembered from an earlier visit (or named by another view) can be older than the loaded pages: it is
// read by id and kept, so the selection survives the first page. A page the server no longer answers falls back.
async function ntEnsurePage(id) {
  const project = ntScope(), owner = ntMount, generation = ntGeneration, key = ntListKey();
  if (!project || !id) return false;
  if (ntById(id)) return true;
  if (ntTargetMissing(project)) return false;
  const edit = ntEditState, read = ++ntRead, page = ntPageKey(id);
  const reads = ntPageReads.get(page) || {pending: 0, found: 0, missing: 0};
  ntPageReads.set(page, reads);
  reads.pending++;
  let r;
  try {
    r = await api(`${ntEndpoint(project)}/${encodeURIComponent(id)}`
      + (project !== '/root' ? `?target_project_id=${encodeURIComponent(ntProjectId(project))}` : ''));
  } catch (error) { r = {error: true, httpStatus: error?.httpStatus}; }
  if (ntPageReads.get(page) !== reads) return false; // list access was denied
  if (--reads.pending === 0) ntPageReads.delete(page);
  if (ntMount !== owner || ntGeneration !== generation || ntListKey() !== key || read < reads.missing) return false;
  // Only an explicit missing or denied result invalidates earlier successes.
  // A later authorized lookup, list or write can still confirm this page.
  const latest = read > reads.found;
  if ([401, 403, 404].includes(r?.httpStatus)) {
    reads.missing = read;
    if (latest && ntById(id)) ntPublishList(ntNotes.filter(n => n.id !== id));
    return false;
  }
  if (r?.error || r?.id !== id) return false;
  reads.found = Math.max(reads.found, read);
  // The list may have dropped the row while its editor remained writable.
  // Use that editor's acknowledgement even if another page is now selected.
  const saved = edit?.project === project && edit.id === id ? edit.lastSaved : null;
  const row = saved?.id === id && saved.revision > r.revision ? {...saved} : r;
  const cached = ntById(id);
  if (!cached) ntPublishList([row, ...ntNotes]);
  else if (row.revision > cached.revision || (latest && row.revision === cached.revision)) {
    ntPublishList(ntNotes.map(n => n.id === id ? row : n));
  }
  return true;
}
// The next navigation page, appended: one request at a time, and a failed one is simply tried again on the next
// scroll (nothing is toasted). The list is re-painted around the position it was scrolled to.
async function ntLoadMore() {
  if (!ntNext || ntPageRequest) return;
  const key = ntListKey(), project = ntScope(), owner = ntMount, generation = ntGeneration, cursor = ntNext;
  const live = () => ntMount === owner && ntGeneration === generation && ntListKey() === key;
  const request = (async () => {
    const r = await api(ntPageUrl(project, cursor));
    if (!live()) return;
    if (!Array.isArray(r?.items)) throw new Error(r?.error || "Couldn't load more pages.");
    const seen = new Set(ntNotes.map(n => n.id));
    // A retained page keeps its position, but this cursor may have a newer copy.
    if (r.items.some(n => seen.has(n.id))) ntPublishList(ntMergeRevisions(ntNotes, r.items));
    ntNotes = [...ntNotes, ...r.items.filter(n => !seen.has(n.id))];
    ntNext = r.next_cursor || null;
    if (Number.isFinite(r.total)) ntTotal = r.total;
    ntLoadedPages += 1;
  })();
  ntPageRequest = request;
  if (ntActive()) ntPatchSidebar();          // only the faint "Loading…" line, below what is already listed
  try { await request; } catch (_) { /* the next scroll tries again */ }
  if (ntPageRequest === request) ntPageRequest = null;
  if (live() && ntActive()) ntPatchSidebar();
}
// While the search box has text, every remaining page is read (a match in an older page must still be found).
// Clearing the search stops it: the loop checks the box between pages.
async function ntLoadAll() {
  const key = ntListKey(), generation = ntGeneration;
  while (ntNext && ntSearch.trim() && ntGeneration === generation && ntListKey() === key) {
    const before = ntNext;
    await ntLoadMore();
    if (ntNext === before) break;    // that page failed: the next scroll or keystroke tries again
  }
  if (ntActive() && ntGeneration === generation && ntListKey() === key) ntPatchSidebar();
}
async function ntCreate(fields, project = ntScope()) {
  if (ntTargetMissing(project)) { ntSay('This project is unavailable.'); return null; }
  const r = await post(ntEndpoint(project), {...(fields || {}), ...ntTarget(project)});
  if (r && r.error) { ntSay(`The page was not created. ${r.error}`); return null; }
  return r;
}
// The result of something the owner did in the list, at the bottom of the Journal's own pane.
const ntSay = (text, options = {}) => say(text, {at: nt$('#tbody'), error: true, ...options});
// A page save finishes after its tab is closed when its body is small enough for the browser to carry (64 KB at a time).
const ntKeepalive = body => new TextEncoder().encode(JSON.stringify(body)).length < 60000 ? {keepalive: true} : {};
// `refused(reply)` takes a refusal instead of the message at the bottom of the pane: the open page's own save shows it beside the text.
async function ntPatch(project, id, fields, current = () => true, pin, refused = null) {
  const before = ntById(id) || {};
  const reads = ntPageReads.get(ntPageKey(id)), lastRead = ntRead;
  const body = {expected_revision: before.revision, expected_content_hash: before.content_hash, ...ntTarget(project), ...fields};
  let r;
  try {
    if (ntTargetMissing(project)) throw new Error('This project is unavailable.');
    r = await post(`${ntEndpoint(project)}/${encodeURIComponent(id)}`, body, ntKeepalive(body));
  }
  catch(error) { r={error:error.message || 'Could not save this page.'}; }
  const active = current();
  if (r?.error || (!r && pin)) {
    if (refused) { refused(r); return null; }
    const message = pin ? pin.rejected(active) : active && `Not saved. ${r.error}`;
    if (message) ntSay(message);
    return null;
  }
  // A pin belongs to its mounted row even after the editor has changed.
  const row = ntScope() === project && ntById(id);
  if (!active && !(row && pin?.live())) return null;
  // A successful write confirms the row against lookups started before it.
  if (reads && ntScope() === project && r?.id === id) reads.found = Math.max(reads.found, lastRead);
  // Publish the acknowledged row to Focus too, even if it came from a later
  // navigation page. A new list identity lets pending reads detect the write.
  if (row && r?.id === id && row.revision < r.revision) {
    const later = pin && ntPendingPins.get(pin.page);
    const keepIntent = later !== pin && ntPinMatchesRow(later, row);
    Object.assign(row, r);
    if (keepIntent) {
      // The earlier write succeeded. Keep its version under the later toggle.
      later.confirmed = r;
      row.pinned = later.pinned;
    }
    ntPublishList(ntNotes.slice());
    if (!active) ntRenderPin(id);
  }
  return r;
}
// `action` is "delete" (archive the page) or "restore" (bring an archived one back). Resolves the page as it then is, or throws.
async function ntArchiveReq(action, id, version, project) {
  if (ntTargetMissing(project)) throw new Error('This project is unavailable.');
  const r = await post(`${ntEndpoint(project)}/${encodeURIComponent(id)}/${action}`, {expected_revision:version.revision,expected_content_hash:version.content_hash,...ntTarget(project)});
  if (!r || r.error) throw new Error(r?.error || 'Qorqbot did not answer.');
  return r;
}

// ---- entry / flush
// called by tasks.js's tSetView(v) on tab-entry ("notes") and by its 500ms project-change interval
function tPaintNotes() { ntOpenView(); }
function ntLoadingHtml() {
  return `<div class="nt-loading" role="status">
    <div class="nt-loading-label"><span class="nt-loading-dot" aria-hidden="true"></span>Loading notes…</div>
    <div class="nt-loading-paper" aria-hidden="true"><i></i><i></i><i></i><i></i></div>
  </div>`;
}
function ntLoadError() {
  const body = nt$("#tbody"); if (!body) return;
  body.removeAttribute('aria-busy');
  if (ntLoadedScope === ntListKey()) return;   // the pages already listed stay; the next read brings what is new
  body.className = 'tbody nt';
  body.replaceChildren(stateBlock('failed', 'Couldn’t load notes.', {run: ntOpenView}));
}
function ntOpenView() {
  if (ls("ntlistoff") == null && ntPaneWidth() <= 760) ntListOff = true;
  if (ntScope() && ntRestoredProject !== ntListKey()) {
    if (ntLoadedScope !== ntListKey()) { ntNotes = []; ntLoadedScope = null; ntNext = null; ntTotal = null; ntLoadedPages = 0; }
    ntSel = null; ntSearch = '';
    ntRestoredProject = ntListKey();
    const saved = ls(ntKey());
    if (saved) ntSel = saved;
  }
  if (!ntScope()) { ntRender(); return; }
  // A remembered page outside the loaded pages (the navigation holds only the first ones) is read by id, so the
  // list is not painted open on the homepage first and then jumped into the page.
  const wanted = ntSel && !ntById(ntSel) ? ntSel : null;
  if (ntLoadedScope === ntListKey() && !wanted) ntRender();
  else {
    const body = nt$("#tbody");
    if (body) { body.className = 'tbody nt'; body.setAttribute('aria-busy', 'true'); body.innerHTML = ntLoadingHtml(); }
  }
  const key = ntListKey(), generation = ntGeneration;
  const current = () => ntGeneration === generation && ntActive() && ntListKey() === key;
  // Until the session lands the owner is assumed; repaint if this viewer only reads.
  if (ntProjectScope() && !state.session && typeof loadSession === "function")
    loadSession().then(() => { if (current() && ntLoadedScope === key && ntReadOnly() && !ntEditState?.dirty) ntRender(); }).catch(() => {});
  const entry = ntCaptureView();
  ntFetch().then(async changed => {
    if (!current() || ntLoadedScope !== key) return;
    if (entry.edit && !entry.current()) { ntPatchSidebar(); return; }
    if (wanted) {
      const selected = ntSel;
      const landed = await ntEnsurePage(wanted);
      if (!current() || ntLoadedScope !== key || ntSel !== selected) return;
      if (landed || ntById(wanted)) ntSetSel(wanted); else ntSel = null;   // gone: no selection, as before
    }
    // Another read of the same list can land first: it takes the change, and this one still has the "Loading notes" to replace.
    if (changed || wanted || nt$('.nt-loading')) ntRepaint();
  }).catch(() => { if (current()) ntLoadError(); });
}
// Leaving the view releases the editor. Navigation inside it keeps accepting edits until the next page is ready.
async function ntFlush({detach = true} = {}) {
  const s = ntEditState; if (!s) return true;
  clearTimeout(ntSaveT);
  if ((s.dirty || s.saving) && !await ntSaveNow()) return false;
  if (ntEditState !== s || s.dirty || s.saving) return false;
  if (detach) ntEditState = null;
  return true;
}

// ---- render dispatch
function ntRender() {
  const body = nt$("#tbody"); if (!body) return;
  ntSplitDispose?.(); ntSplitDispose = null;   // the divider belongs to the detail being rebuilt
  const arriving = !!body.querySelector('.nt-loading');
  body.removeAttribute('aria-busy');
  if (!ntScope()) { body.className = "tbody"; body.innerHTML = `<div class="tempty"><div class="ic">${SVG_TINBOX}</div><p class="t">Pick a project first.</p></div>`; return; }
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
// A background read came in. The open page is rebuilt only when it has a newer text and nothing unsaved; otherwise just the list
// beside it changes, so a caret resting in the page stays where it is.
function ntRepaint() {
  const s = ntEditState, n = ntSel ? ntById(ntSel) : null;
  if (s && n && s.id === n.id && s.project === ntScope() && nt$('#ntdoc') && (s.dirty || s.saving || s.revision >= n.revision)) ntRenderCurrent();
  else ntRender();
}
// non-typing refreshes (pin, rename): patch sidebar/meta in place, never rebuild the homepage or the
// open lines editor from a background write
function ntRenderCurrent() {
  if (!ntActive()) return;
  if (ntSel == null) { ntRender(); return; }
  ntPatchSidebar(); ntPatchMeta();
}

// ---- authors
function ntAuthorName(n) {
  if (!n.authorId) return "";
  if (n.authorId === state.session?.principal_id) return "you";
  const profile = typeof globalAgentProfile === "function" ? globalAgentProfile(n.authorId) : null;
  if (profile) return profile.display_name || profile.name || "";
  return "";
}
// ---- homepage
// Shared card and activity-board presentation.
function ntCardHtml(n) {
  const words = ntWords(n.content);
  return writingCard({id:n.id, title:n.title, updated:n.updatedAt, detail:`${words} ${words === 1 ? 'word' : 'words'}`, icon:n.pinned ? NT_ICO_PIN_TINY : ''});
}
function ntHomeHtml() {
  const n = ntNotes.length;
  const byUpdated = ntNotes.slice().sort((a, b) => Date.parse(b.updatedAt || 0) - Date.parse(a.updatedAt || 0));
  const pinned = byUpdated.filter(x => x.pinned);
  const today = tToday(), weekAgo = today - 7 * T_DAY;
  const editedToday = byUpdated.filter(x => Date.parse(x.updatedAt || 0) >= today);
  const editedWeek = byUpdated.filter(x => { const t = Date.parse(x.updatedAt || 0); return t < today && t >= weekAgo; });
  const sec = (label, icon, rows) => rows.length ? `<div class="jrsec"><div class="jreyebrow">${icon || ""}${esc(label)}</div><div class="jrgrid">${rows.map(ntCardHtml).join("")}</div></div>` : "";
  // Assigned dates keep daily entries stable when edited later.
  const heatEntries = ntNotes.map(x => ({ date: String(x.date || x.createdAt || "").slice(0, 10) }));
  return `<div class="jrhome notes-home">
    <div class="jrhhead">
      <div><div class="jrsub">${n} ${n === 1 ? "page" : "pages"}</div></div>
      ${ntReadOnly() ? "" : `<button id="ntnew" class="btn-main" type="button">${ICO_PLUS}New page</button>`}
    </div>
    ${writingHeatmapHtml(heatEntries)}
    ${sec("Focus", NT_ICO_PIN_TINY, pinned)}
    ${sec("Edited today", "", editedToday)}
    ${sec("Edited last week", "", editedWeek)}
    ${sec("All notes", "", byUpdated)}
    ${!n ? `<div class="jrfaint jrfaint-lg">No pages yet.</div>` : ""}
  </div>`;
}
function ntWireHome(root) {
  root.querySelectorAll(".jrcard").forEach(c => {
    c.onclick = () => ntSelect(c.dataset.id);
    c.oncontextmenu = e => { e.preventDefault(); ntCtxMenu(e.clientX, e.clientY, c.dataset.id); };
  });
  const nb = root.querySelector("#ntnew"); if (nb) nb.onclick = () => ntCreateNew();
  root.querySelectorAll(".jrhcell[data-key]").forEach(cell => {
    cell.setAttribute("aria-label", cell.getAttribute("data-tip") + ". Open or create a note.");
    cell.onclick = () => ntPickDay(cell.dataset.key);
  });
}

// ---- detail: sidebar list
// Search every note, including entries retained from Journal.
function ntFilterNotes() {
  const capped = ntNotes;
  const q = ntSearch.trim().toLowerCase();
  if (!q) return capped;
  return capped.filter(n => (n.title || "").toLowerCase().includes(q) || (n.content || "").toLowerCase().includes(q));
}
function ntRowHtml(n) {
  // A row being renamed is rendered as its own field: no repaint (a save, a page of rows, the selection) can
  // destroy what is being typed, because the list is painted from that rename state every time.
  const title = ntRenaming && ntRenaming.id === n.id
    ? `<input class="ntrttl-in" type="text" aria-label="Page title" autocomplete="off" spellcheck="false" value="${esc(ntRenaming.value)}">`
    : `<span class="ntrttl">${esc(n.title && n.title.trim() ? n.title : "Untitled")}</span>`;
  return `<div class="ntrow ${n.id === ntSel ? "on" : ""}" data-id="${esc(n.id)}">
    ${title}<span class="ntrtime">${esc(ntShortTime(n.updatedAt))}</span>
    ${ntReadOnly() ? "" : `<button class="ntrowmenu" type="button" data-id="${esc(n.id)}" aria-haspopup="menu" aria-label="Page menu">${NT_ICO_MORE}</button>`}
  </div>`;
}
// Pinned pages first, then the rest by the month they were last edited; the list's order is kept inside each group.
function ntListGroups(notes) {
  const groups = [{label: "Pinned", rows: notes.filter(n => n.pinned)}], months = new Map();
  for (const n of notes) {
    if (n.pinned) continue;
    const label = ntMonthLabel(n.updatedAt);
    if (!months.has(label)) { months.set(label, {label, rows: []}); groups.push(months.get(label)); }
    months.get(label).rows.push(n);
  }
  return groups.filter(g => g.rows.length);
}
function ntListHtml() {
  const filtered = ntFilterNotes();
  let html = ntListGroups(filtered).map(g => `<div class="ntgroup">${esc(g.label)}</div>` + g.rows.map(ntRowHtml).join("")).join("");
  if (!filtered.length) html += `<div class="ntfaint ntfaint-pad">No pages found.</div>`;
  if (ntPageRequest) html += `<div class="ntmore" role="status">Loading…</div>`;   // the next page, quietly
  return html;
}
function ntWireListRows(list) {
  if (!list) return;
  list.querySelectorAll(".ntrow").forEach(row => {
    row.onclick = e => {
      if (e.target.closest(".ntrowmenu, .ntrttl-in")) return;
      // A click selects; the second click of a double-click renames. The row is tracked by id because the
      // selection repaints the list, so the browser's own dblclick may land on a row that no longer exists.
      const now = Date.now(), last = ntLastRowClick;
      ntLastRowClick = {id: row.dataset.id, at: now};
      if (last && last.id === row.dataset.id && now - last.at < 500) { ntStartRename(row.dataset.id); return; }
      ntSelect(row.dataset.id);
    };
    row.ondblclick = e => { if (e.target.closest(".ntrowmenu")) return; ntStartRename(row.dataset.id); };
    row.oncontextmenu = e => { e.preventDefault(); ntCtxMenu(e.clientX, e.clientY, row.dataset.id); };
  });
  list.querySelectorAll(".ntrowmenu").forEach(b => b.onclick = e => {
    e.stopPropagation();
    const at = b.getBoundingClientRect();
    ntCtxMenu(at.left, at.bottom + 4, b.dataset.id);
  });
  const input = list.querySelector(".ntrttl-in");
  if (input) {
    input.oninput = () => { if (ntRenaming) { ntRenaming.value = input.value; ntRenaming.start = input.selectionStart; ntRenaming.end = input.selectionEnd; } };
    input.onkeydown = event => {
      if (event.key === "Enter") { event.preventDefault(); event.stopPropagation(); void ntFinishRename(true, ntRenaming?.toBody); }
      else if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); void ntFinishRename(false, ntRenaming?.toBody); }
    };
    input.onblur = () => {
      // A repaint takes this field out of the document; the same field comes back with the caret from the
      // rename state, so that blur is not the owner leaving it. Only a still-connected field saves.
      const id = ntRenaming?.id;
      queueMicrotask(() => {
        if (!input.isConnected) { ntRestoreRename(); return; }
        if (!ntRenaming || ntRenaming.id !== id) return;
        void ntFinishRename(true);                           // leaving the field saves, like the old dialog's Save
      });
    };
    input.onclick = event => event.stopPropagation();
  }
}
// The list is patched in place (a save, a pin, the next page). A row being renamed is painted from its rename
// state and its caret put back, so a repaint can never swallow the title being typed.
function ntPatchSidebar() {
  const list = nt$("#ntlist"); if (!list) return;
  const scroll = list.scrollTop;
  const live = list.querySelector(".ntrttl-in");
  if (live && ntRenaming && live.closest(".ntrow")?.dataset.id === ntRenaming.id) {
    ntRenaming.value = live.value; ntRenaming.start = live.selectionStart; ntRenaming.end = live.selectionEnd;
    ntRenaming.focused = document.activeElement === live;
  }
  list.innerHTML = ntListHtml();
  list.scrollTop = scroll;
  ntWireListRows(list);
  ntPaintFoot();
  ntRestoreRename();
}
// The field a rename owns gets the caret back after a repaint (or the selection the rename started with).
function ntRestoreRename() {
  const state = ntRenaming; if (!state || !state.focused) return;
  const input = nt$(".ntrttl-in"); if (!input) return;
  input.focus({preventScroll: true});
  try { input.setSelectionRange(state.start, state.end); } catch (_) { /* the list moved on */ }
}
// The navigation's count: every page the server counts, not just the ones loaded so far.
function ntFootHtml() {
  const total = Number.isFinite(ntTotal) ? ntTotal : ntNotes.length;
  return `${total} ${total === 1 ? "page" : "pages"}`;
}
function ntPaintFoot() {
  const foot = nt$("#ntfoot"); if (foot) foot.textContent = ntFootHtml();
}

// ---- detail: editor chrome (meta line, save pill) — patchable without touching the lines editor
function ntMetaHtml(n) {
  const words = ntWords(ntEditState ? ntEditState.lines.join("\n") : n.content);
  // one quiet line: date · words · Pinned
  const facts = [["date", ntPageDate(n)], ["words", `${words} word${words === 1 ? "" : "s"}`], ["pinned", n.pinned ? "Pinned" : ""]]
    .filter(([, text]) => text)
    .map(([kind, text], i) => `${i ? '<span class="sep" aria-hidden="true">·</span>' : ""}<span class="ntmeta-${kind}">${esc(text)}</span>`).join("");
  const filingTag = ntScope() === '/root' ? 'div' : 'span';
  const author = ntProjectScope() ? ntAuthorName(n) : "";
  const category = ntProjectScope() && (author || ntReadOnly()) ? `<span class="ntmeta-category">${[author ? `by ${esc(author)}` : "", ntReadOnly() ? "Read only" : ""].filter(Boolean).join(" · ")}</span> ` : "";
  return `${category}${facts} <${filingTag} id="ntfiling">${ntFilingHtml(n)}</${filingTag}>`;
}
// One small word beside the pages button, only while the open page is not saved. A refusal also gets its reason above the text.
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
// The page as the server has it now, or null: what a page in conflict is compared with, or replaced by.
async function ntReadCurrent(s) {
  const at = nt$('#nterror');
  try {
    const row = await api(`${ntEndpoint(s.project)}/${encodeURIComponent(s.id)}`
      + (s.project !== '/root' ? `?target_project_id=${encodeURIComponent(ntProjectId(s.project))}` : ''));
    if (row?.id === s.id) return ntEditState === s ? row : null;
    throw new Error(row?.error);
  } catch (error) { if (ntEditState === s) ntSay(`Could not read the page. ${error?.message || error?.error || ''}`, {at}); return null; }
}
async function ntKeepMine(s) {
  const row = await ntReadCurrent(s);
  if (!row) return;
  s.revision = row.revision; s.content_hash = row.content_hash;   // the owner has seen that there is another text and chose this one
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
  const n = ntById(ntSel); if (!n) return;
  const meta = nt$("#ntmeta"); if (meta) meta.innerHTML = ntMetaHtml(n);
  ntPaintUpload();
}

// ---- detail: full build (selection change / tab open / create-new only)
function ntDetailHtml(n) {
  return `<div class="nted">
    <div class="ntside ${ntListOff ? "off" : ""}" id="ntside" aria-label="Journal pages" ${ntListOff ? "hidden inert" : ""}>
      <div class="ntsidectrl">
        <input id="ntsearch" class="ntsearch-in" placeholder="Search pages…" aria-label="Search pages" value="${esc(ntSearch)}" autocomplete="off" spellcheck="false">
        ${ntReadOnly() ? "" : `<button id="ntnew2" class="nticon ntnewpage" type="button" aria-label="New page" title="New page">${ICO_PLUS}</button>`}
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
            ${ntReadOnly() ? "" : `<span id="ntuploadwrap">${ntUploadButton(n)}</span>`}
            ${ntScope() === "/root" ? `<button id="ntvisibility" class="nticon ntvisibility${n.ordubashyVisible !== false ? ' on' : ''}" type="button" role="switch" aria-checked="${n.ordubashyVisible !== false}" aria-label="Allow Ordubaşı to review this entry" title="${n.ordubashyVisible !== false ? 'Visible to Ordubaşı' : 'Hidden from Ordubaşı'}">${agentGlyph({role:{id:'ordubashy'}},18)}</button>` : ""}
            ${ntReadOnly() ? "" : `<button id="ntdel" class="nticon" type="button" aria-label="Archive page" data-tip="Archive page">${aicon('archive','currentColor',16)}</button>`}
          </div>
        </div>
        <div class="ntmeta" id="ntmeta">${ntMetaHtml(n)}</div>
        ${ntScope() === "/root" ? "" : `<div id="nt-work" class="small" aria-label="Related context"></div>`}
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
// The navigation's width: a divider over its right border, dragged like the Explorer's list/reader split
// (agentSplitMount in js/agent-explorer.js). The width is applied to the Journal root as --nt-side-w, kept in
// localStorage, reset to the default by a double-click, Home or Escape, and stepped by the arrow keys.
function ntSplitMount(layout, side) {
  if (!layout || !side) return () => {};
  const root = ntRoot();
  const handle = document.createElement('div');
  handle.className = 'ntsplit';
  handle.setAttribute('role', 'separator');
  handle.setAttribute('aria-orientation', 'vertical');
  handle.setAttribute('aria-label', 'Resize navigation');
  handle.tabIndex = 0;
  layout.appendChild(handle);
  let width = null;
  try { const saved = Number.parseFloat(localStorage.getItem(NT_NAV_KEY)); if (Number.isFinite(saved) && saved > 0) width = saved; } catch (_) { /* works without storage */ }
  // Never wider than 60% of the Journal, and never over the reader it leaves: the same shape as the Explorer's.
  const bounds = () => {
    const total = root.clientWidth || layout.clientWidth || 0, min = NT_NAV_MIN;
    return {min, max: Math.max(min, Math.min(NT_NAV_MAX, Math.round(total * 0.6)))};
  };
  const clamp = value => { const b = bounds(); return Math.min(b.max, Math.max(b.min, Math.round(value))); };
  const sync = () => {
    const b = bounds(), shown = clamp(width === null ? NT_NAV_W : width);
    root.style.setProperty('--nt-side-w', shown + 'px');
    handle.setAttribute('aria-valuemin', String(b.min));
    handle.setAttribute('aria-valuemax', String(b.max));
    handle.setAttribute('aria-valuenow', String(Math.round(side.getBoundingClientRect().width) || shown));
  };
  const save = () => { try { if (width === null) localStorage.removeItem(NT_NAV_KEY); else localStorage.setItem(NT_NAV_KEY, String(width)); } catch (_) { /* works without storage */ } };
  const set = value => { width = value === null ? null : clamp(value); sync(); save(); };
  let drag = null;
  handle.addEventListener('pointerdown', event => {
    if (event.button > 0) return;
    event.preventDefault();
    drag = {x: event.clientX, w: side.getBoundingClientRect().width};
    try { handle.setPointerCapture(event.pointerId); } catch (_) { /* not every pointer can be captured */ }
    handle.classList.add('dragging'); layout.classList.add('nt-resizing');
  });
  handle.addEventListener('pointermove', event => { if (drag) set(drag.w + event.clientX - drag.x); });
  const end = () => { drag = null; handle.classList.remove('dragging'); layout.classList.remove('nt-resizing'); };
  handle.addEventListener('pointerup', end); handle.addEventListener('pointercancel', end); handle.addEventListener('lostpointercapture', end);
  handle.addEventListener('dblclick', () => set(NT_NAV_W));
  handle.addEventListener('keydown', event => {
    const now = side.getBoundingClientRect().width;
    if (event.key === 'ArrowLeft') set(now - 16);
    else if (event.key === 'ArrowRight') set(now + 16);
    else if (event.key === 'Home' || event.key === 'Escape') set(NT_NAV_W);
    else return;
    event.preventDefault();
  });
  const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(sync) : null;
  if (observer) observer.observe(root); else window.addEventListener('resize', sync);
  sync();
  return () => { observer?.disconnect(); window.removeEventListener('resize', sync); handle.remove(); };
}
function ntWireDetail(root, n) {
  const editor = root.querySelector('#nteditor'), content = root.querySelector('#ntlinewrap');
  const navigation = root.querySelector('#ntside'), toggle = root.querySelector('#ntnavtoggle');
  const setNavigation = collapsed => {
    ntListOff = collapsed; ls('ntlistoff', collapsed ? '1' : '0');
    navigation.hidden = collapsed; navigation.inert = collapsed;
    navigation.classList.toggle('off', collapsed);
    toggle.setAttribute('aria-expanded', String(!collapsed));
    toggle.setAttribute('aria-label', `${collapsed ? 'Show' : 'Hide'} Journal pages`);
    requestAnimationFrame(() => { ntGrow(root.querySelector('#nttitle')); ntEditor?.placeBalls(); });
  };
  toggle.onclick = () => setNavigation(!ntListOff);
  navigation.onkeydown = event => {
    if(event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); setNavigation(true); toggle.focus(); }
  };
  // The navigation's divider is part of the Journal host only: the project Notes tab keeps its fixed drawer.
  ntSplitDispose?.(); ntSplitDispose = null;
  if (ntMount && ntRoot().matches?.('.agent-journal-host')) ntSplitDispose = ntSplitMount(root.querySelector('.nted'), navigation);
  const zoomKey = JSON.stringify([ntScope(), n.id]);
  content.style.zoom = (ntContentZoom.get(zoomKey) || 100) / 100;
  editor.onkeydown = e => {
    if (!(e.ctrlKey || e.metaKey) || e.altKey || e.isComposing) return;
    if (!['+', '=', '-', '0'].includes(e.key)) return;
    e.preventDefault(); e.stopPropagation();
    const current = ntContentZoom.get(zoomKey) || 100;
    const next = e.key === '0' ? 100 : Math.max(50, Math.min(200, current + (e.key === '-' ? -10 : 10)));
    ntContentZoom.set(zoomKey, next);
    content.style.zoom = next / 100;
    ntEditor?.placeBalls();
  };
  // Blank paper and read-only text also focus the notebook, without moving an editing caret.
  editor.onpointerdown = e => {
    if (!e.target.isContentEditable && !e.target.closest('input, textarea, button, a, summary'))
      editor.focus({preventScroll: true});
  };
  if(ntScope()!=='/root')workRelatedChips(root.querySelector('#nt-work'),ntScope(),'notes',n.id,()=>ntFlush());
  const lines = (n.content || "").split("\n");
  const statuses = Object.assign({}, n.statuses || {});
  // A draft that outlived its editor (a failed save, or a teardown outside the leave guard) is reopened
  // as the owner left it instead of being replaced by the stored revision.
  const kept = ntEditState && ntEditState.dirty && !ntEditState.saving
    && ntEditState.id === n.id && ntEditState.project === ntScope() ? ntEditState : null;
  ntEditState = kept || {
    id: n.id, project: ntScope(), revision:n.revision, content_hash:n.content_hash, title0: n.title || "", lines0: lines.slice(), statuses0: JSON.stringify(statuses),
    lines: lines.slice(), statuses, dirty: false, saving: false,
  };
  ntEditState.title = kept ? kept.title || "" : n.title || "";
  if (ntScope() === '/root' && ntGetUploadAttempt(n.id)) ntUploadUncertainIds.add(n.id);
  const titleEl = nt$("#nttitle");
  titleEl.value = ntEditState.title; titleEl.readOnly = ntReadOnly() || ntUploadUncertainIds.has(n.id); ntGrow(titleEl);
  // The title shares the editor's undo history: each step restores both, and the caret returns to whichever had it.
  const es = ntEditState;
  ntEditor?.destroy();
  ntEditor = ntLinesEditor({
    state: es, host: nt$("#ntlines"), paper: nt$("#ntlinewrap"), overlay: nt$("#ntoverlay"), docId: "ntdoc", gutterId: "ntgutter",
    locked: () => ntEditingLocked(ntSel),
    changed: () => { if (ntEditState !== es) return; es.dirty = true; ntSchedule(); },
    save: () => ntSaveNow(),
    blur: () => ntFocusLeft(es),
    extra: {
      get: () => titleEl.value,
      focus: () => document.activeElement === titleEl ? {title: true, start: titleEl.selectionStart, end: titleEl.selectionEnd} : null,
      set: (title, f) => {
        titleEl.value = title; es.title = title; ntGrow(titleEl);
        if (!f?.title) return false;
        titleEl.focus(); titleEl.setSelectionRange(Math.min(f.start || 0, title.length), Math.min(f.end || 0, title.length));
        return true;
      },
    },
  });
  // The text surface handles its own undo keys; these cover the title.
  root.onkeydown = e => {
    if (!e.target.closest('#nttitle')) return;
    const mod = e.ctrlKey || e.metaKey, key = e.key.toLowerCase();
    if (mod && !e.altKey && (key === 'z' || key === 'y')) {
      if (e.isComposing) return;
      e.preventDefault(); e.stopPropagation();
      ntEditor.undoRedo(key === 'y' || e.shiftKey);
    }
  };
  root.onpointerdown = () => ntEditor.rememberSelection();
  root.onbeforeinput = e => {
    if (!e.target.closest('#nttitle')) return;
    if (e.inputType === 'historyUndo' || e.inputType === 'historyRedo') {
      e.preventDefault(); ntEditor.undoRedo(e.inputType === 'historyRedo');
    } else if (!e.defaultPrevented) ntEditor.rememberSelection();
  };

  titleEl.oninput = () => { ntGrow(titleEl); ntEditState.title = titleEl.value; ntEditState.dirty = true; ntSchedule(); };
  titleEl.onkeydown = e => {
    if (e.key === "Enter") { e.preventDefault(); titleEl.blur(); }
    else if ((e.ctrlKey || e.metaKey) && (e.key === "s" || e.key === "S")) { e.preventDefault(); ntSaveNow(); }
  };
  titleEl.onblur = () => setTimeout(() => ntFocusLeft(es), 0);

  const create = root.querySelector("#ntnew2"); if (create) create.onclick = () => ntCreateNew(true);
  const archive = root.querySelector("#ntdel"); if (archive) archive.onclick = () => void ntArchive(n.id);
  const visibility = root.querySelector("#ntvisibility");
  if (visibility) visibility.onclick = async () => {
    visibility.disabled = true;
    try { await ntToggleVisibility(n.id); } finally { visibility.disabled = false; }
  };

  const search = root.querySelector("#ntsearch");
  let searchT = null;
  const searchGeneration = ntGeneration;
  search.oninput = () => { clearTimeout(searchT); searchT = setTimeout(() => {
    if (ntGeneration !== searchGeneration) return;
    ntSearch = search.value; ntPatchSidebar();
    // A match in an older page must still be found: while the box has text, the rest of the pages are read.
    if (ntSearch.trim()) void ntLoadAll();
  }, 80); };
  // The next page is read as the list is scrolled near its end (one request at a time; see ntLoadMore).
  const pages = root.querySelector("#ntlist");
  if (pages) pages.onscroll = () => {
    if (ntNext && !ntPageRequest && pages.scrollTop + pages.clientHeight >= pages.scrollHeight - 200) void ntLoadMore();
  };
  ntWireListRows(root.querySelector("#ntlist"));
  ntRestoreRename();    // a full repaint re-creates the field a rename owns: put its caret back

  ntWireUpload(); ntWatchFiling();
  ntPaintSaveState();   // a draft kept from before still says that it is not saved, and is tried again
  if (kept && !kept.conflict) ntSaveIn(NT_SAVE_MS);
}


// The lines editor itself (blocks, task lines, status balls, bold, dividers, undo) is js/lines-editor.js, shared with Focus notes.
let ntEditor = null;                // the open page's lines editor

// ---- saving: a second after the last key, and at once when the focus leaves the Journal or the page goes to the background.
// Ctrl/Cmd+S and Ctrl/Cmd+Enter save too. The server keeps one version for a stretch of writing, not one per save.
const NT_SAVE_MS = 1000, NT_RETRY_MS = 15000;
function ntGrow(ta) { ta.style.height = "auto"; ta.style.height = ta.scrollHeight + "px"; }
function ntSaveIn(ms) { clearTimeout(ntSaveT); ntSaveT = setTimeout(() => void ntSaveNow(), ms); }
function ntSchedule() {
  ntEditor?.record();
  ntPaintSaveState(); ntPaintUpload();
  // A page in conflict waits for the owner's choice; saving it again would only be refused again.
  if (!ntEditState?.conflict) ntSaveIn(NT_SAVE_MS);
}
// Focus that only moved within the Journal (its list, a page being renamed) is not leaving: the pause in typing saves that.
function ntFocusLeft(es) {
  if (ntEditState !== es || !es.dirty || es.conflict) return;
  if (document.hasFocus() && nt$('#tbody')?.contains(document.activeElement)) return;
  void ntSaveNow();
}
async function ntSaveNow() {
  const s = ntEditState; if (!s) return false;
  // One write of a page at a time: the save, rename or pin under way gives this one its revision.
  const before = s.saving ? s.savePromise : s.rowWrite;
  if (before) {
    const saving = s.saving;
    await before;
    if (ntEditState !== s || (saving && s.error)) return false;
    return ntSaveNow();
  }
  clearTimeout(ntSaveT);
  const titleEl = nt$("#nttitle"); if (!titleEl) return;
  ntPruneStatuses(s);
  const title = titleEl.value, content = s.lines.join("\n");
  const statusesJson = JSON.stringify(s.statuses);
  if (title === s.title0 && content === s.lines0.join("\n") && statusesJson === s.statuses0) { s.dirty = false; s.error = null; s.conflict = false; ntPaintSaveState(); return true; }
  s.saving = true; s.error = null; s.conflict = false; ntPaintSaveState();
  let refusal = null;
  s.savePromise = ntPatch(s.project, s.id, { title, content, statuses: JSON.parse(statusesJson),expected_revision:s.revision,expected_content_hash:s.content_hash },
    undefined, undefined, reply => { refusal = reply; s.error = reply.error; });
  const r = await s.savePromise;
  if (ntEditState !== s) return;   // navigated away while saving
  s.saving = false;
  if (r) {
    s.lastSaved = r;
    s.title0 = title; s.title = title; s.lines0 = content.split('\n'); s.statuses0 = statusesJson; s.revision=r.revision; s.content_hash=r.content_hash;
    s.dirty = titleEl.value!==title || s.lines.join('\n')!==content || JSON.stringify(s.statuses)!==statusesJson;
    if(s.dirty)ntSchedule();
    ntPatchMeta(); ntPatchSidebar();
  } else {
    s.dirty = true; s.error ||= 'Qorqbot did not answer.';
    s.conflict = refusal?.httpStatus === 409 || ['revision_conflict', 'conflict'].includes(refusal?.coreError?.code);
    if (!s.conflict) ntSaveIn(NT_RETRY_MS);   // a restart or a lost connection ends by itself
  }
  ntPaintSaveState();
  return !!r && !s.dirty;
}
// The page is hidden or closed: what is typed is sent at once, and the browser finishes the request. Leaving with something still
// unsaved asks first.
const ntUnsaved = () => !!ntEditState && (ntEditState.dirty || ntEditState.saving);
const ntSaveLeaving = () => { if (ntEditState?.dirty && !ntEditState.conflict) void ntSaveNow(); };
document.addEventListener('visibilitychange', () => { if (document.hidden) ntSaveLeaving(); });
window.addEventListener('pagehide', ntSaveLeaving);
window.addEventListener('beforeunload', event => {
  if (!ntUnsaved()) return;
  ntSaveLeaving();
  event.preventDefault(); event.returnValue = '';
});

// ---- selection / navigation / create
function ntSelect(id) { return ntNavigate({id}); }
function ntCreateNew(rename = false) {
  return ntNavigate({create: {title: ntProjectScope() ? 'Project note' : 'Daily'}, rename});
}
function ntCaptureView() {
  const project = ntScope(), generation = ntGeneration, selected = ntSel, edit = ntEditState, editor = ntEditor;
  const current = () => ntActive() && ntGeneration === generation && ntScope() === project
    && ntSel === selected && ntEditState === edit && ntEditor === editor;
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
  // A page opened from elsewhere can be older than the loaded pages: read it, or open nothing.
  if (id && !ntById(id) && !await ntEnsurePage(id)) id = null;
  // Save typing during creation or loading against the original page. Only detach at the synchronous handoff.
  if (!current()) return;
  if ((edit?.dirty || edit?.saving) && !await ntSaveNow()) return;
  if (!current() || edit?.dirty || edit?.saving) return;
  // The create refresh can replace the row before or after a keyboard save finishes.
  // Keep the acknowledged version for reopening, without overwriting a newer server row.
  if (edit?.lastSaved && edit.project === project && edit.id === selected) {
    const row = ntById(selected);
    if (row && row.revision < edit.lastSaved.revision) Object.assign(row, edit.lastSaved);
  }
  ntEditState = null;
  ntSetSel(id);
  ntRender();
  // The "+" opens the new page's navigation row for renaming straight away.
  if (id && rename) ntStartRename(id, {toBody: true});
}

// ---- pin / rename / delete
const ntPendingPins = new Map();
function ntPinMatchesRow(pin, row) {
  return pin?.row === row && pin.pinned === row.pinned
    && pin.confirmed.revision === row.revision && pin.confirmed.content_hash === row.content_hash;
}
function ntRenderPin(id) {
  if (!ntSel || ntSel === id) ntRenderCurrent();
  else ntPatchSidebar();
}
async function ntTogglePin(n) {
  const {id, pinned, revision, content_hash} = n;
  const page = ntPageKey(id), previous = ntPendingPins.get(page);
  // A second toggle sees the first one's optimistic flag. Both roll back to the confirmed row.
  const confirmed = ntPinMatchesRow(previous, n) ? previous.confirmed : {pinned, revision, content_hash};
  const pin = {page, row: n, pinned: !pinned, confirmed, live: () => ntActive() && ntPageKey(id) === page};
  ntPendingPins.set(page, pin);
  n.pinned = pin.pinned;
  ntRenderPin(id);
  pin.rejected = current => {
    if (!pin.live() || ntPendingPins.get(page) !== pin) return;
    ntPendingPins.delete(page);
    const row = ntById(id);
    if (!row) return;
    // Only undo our own optimistic change. A refresh may already have
    // restored the flag, changed the title or confirmed the requested pin.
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
  const id = n.id, open = edit && selected === id && edit.id === id && edit.project === project;
  if (open && edit.saving) {
    // The page's own save lands first and gives this change its revision.
    while (edit.saving && current()) await edit.savePromise;
    if (!current()) return;
    n = ntById(id);
    if (!n) return;
    if (pin && ntPendingPins.get(pin.page) === pin) {
      pin.row = n; pin.confirmed = {pinned: n.pinned, revision: n.revision, content_hash: n.content_hash};
      n.pinned = pin.pinned; ntRenderPin(id);
    }
  }
  const {revision, content_hash} = n;
  const request = {...fields, expected_revision: revision, expected_content_hash: content_hash};
  const write = (async () => {
    const r = await ntPatch(project, id, request, current, pin);
    // A sidebar row can be newer than the draft. Only advance the editor that saw
    // this exact base, and apply a rename together with its version before the next save.
    if (current() && r && open && r.id === id && edit.revision === revision && edit.content_hash === content_hash) {
      edit.lastSaved = r;
      edit.revision = r.revision; edit.content_hash = r.content_hash;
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
  // A refresh from an earlier toggle must not replace a later pending choice.
  const refresh = () => current() && (!pin || ntPendingPins.get(pin.page) === pin);
  if (refresh()) await ntFetch(refresh);
  if (current()) ntRenderCurrent();
}
// Rename in place, in the navigation itself: a double-click on a row (or the menu's Rename) turns its title into
// an input with the text selected. Enter or leaving the field saves, Escape cancels, and an empty title is saved
// as it is (the row then reads "Untitled", exactly as the old dialog did). The title field it used to open is
// hidden in the Journal, so this is the only place a page is named.
function ntStartRename(id, {toBody = false} = {}) {
  const n = ntById(id);
  if (!n || ntReadOnly()) return;
  const title = n.title || "";
  // The row is painted as a field holding the title, selected, from here until the rename ends.
  ntRenaming = {id, value: title, start: 0, end: title.length, focused: true, toBody};
  ntPatchSidebar();
  ntRestoreRename();
}
// Enter (save) or Escape (cancel) end the rename; leaving the field saves it. The untouched title is not sent,
// and a refused save leaves the stored title alone without a toast.
async function ntFinishRename(save, moveToBody = false) {
  const state = ntRenaming; if (!state) return;
  const n = ntById(state.id);
  const input = nt$(".ntrttl-in");
  const value = input ? input.value.trim() : String(state.value || "").trim();
  ntRenaming = null;
  ntPatchSidebar();                                       // the stored title is back until the save answers
  if (moveToBody) requestAnimationFrame(() => { try { ntEditor?.focusLine(0, 0); } catch (_) { /* no open page */ } });
  if (!save || !n || value === (n.title || "").trim()) return;
  return ntUpdateRow(n, {title: value});
}
// Archives at once; the line at the bottom of the pane brings the page back.
async function ntArchive(id) {
  const project = ntScope(), generation = ntGeneration, here = () => ntGeneration === generation && ntActive() && ntScope() === project;
  if (ntSel === id && !await ntFlush({detach: false})) { ntSay('The page has unsaved text, so it was not archived.'); return; }
  const n = ntById(id); if (!n || !here()) return;
  let archived;
  try { archived = await ntArchiveReq('delete', id, n, project); }
  catch (error) { if (here()) ntSay(`The page was not archived. ${error.message}`); return; }
  if (!here()) return;
  let nextId = null;
  if (ntSel === id) {
    const ordered = ntListGroups(ntFilterNotes()).flatMap(g => g.rows);
    const idx = ordered.findIndex(x => x.id === id);
    if (idx >= 0) nextId = (ordered[idx + 1] || ordered[idx - 1] || {}).id || null;
  }
  const open = ntSel === id;
  if (open) { ntEditState = null; ntSetSel(nextId); }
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
  try { await ntFetch(here); if (here()) ntRepaint(); } catch (_) { /* the list is already right; the next read confirms it */ }
}
// A page hidden from Ordubashy is left out of what it may read in the Journal.
async function ntToggleVisibility(id) {
  const project = ntScope(), generation = ntGeneration, here = () => ntGeneration === generation && ntActive() && ntScope() === project;
  if (ntSel === id && !await ntFlush({detach: false})) return;
  const n = ntById(id); if (!n || !here()) return;
  const hide = n.ordubashyVisible !== false;
  await ntUpdateRow(n, {ordubashy_visible: !hide});
  const button = nt$("#ntvisibility"), row = ntById(id);
  if (!here() || !row || (row.ordubashyVisible === false) !== hide) return;
  if (button && ntSel === id) { button.classList.toggle('on', !hide); button.setAttribute('aria-checked', String(!hide)); }
  ntSay(hide ? 'Ordubashy no longer reads this page.' : 'Ordubashy can read this page.', {error: false});
}
function ntCtxMenu(x, y, id) {
  const n = ntById(id); if (!n || ntReadOnly()) return;
  ctxMenu(x, y, [
    { label: "Rename", icon: ICO_PENCIL, onClick: () => ntStartRename(n.id) },
    { label: n.pinned ? "Unpin" : "Pin", icon: n.pinned ? NT_ICO_PINOFF : ICO_PIN, onClick: () => ntTogglePin(n) },
    ...(ntMount && ntMount.root.closest && ntMount.root.closest(".agent-journal-host") ? [] : [{ label: "Add to Context", icon: ICO_UPLOAD, onClick: () => ntDoUpload(n.id) }]),
    ...(ntProjectScope() && typeof recordMoveOpen === 'function' ? [{ label: "Move to project…", icon: RECORD_MOVE_ICON,
      onClick: () => recordMoveOpen({kind: 'note', record: {id: n.id, title: n.title}, sourceSlug: ntScope(), sourceProjectId: ntProjectId(ntScope()),
        onMoved: async () => { await ntFetch(); if (ntSel === n.id) ntSetSel(null); ntRender(); }}) }] : []),
    ...(ntScope() === '/root' ? [{ label: n.ordubashyVisible === false ? "Show to Ordubashy" : "Hide from Ordubashy", icon: NT_ICO_EYE,
      onClick: () => void ntToggleVisibility(n.id) }] : []),
    { label: "Archive", icon: aicon('archive','currentColor',16), onClick: () => void ntArchive(n.id) },
  ]);
}


async function ntPickDay(date) {
  const existing = ntNotes.find(n => String(n.date || n.createdAt || "").slice(0, 10) === date);
  if (existing) return ntSelect(existing.id);
  if (ntReadOnly()) return;
  return ntNavigate({create: {date, ...(ntProjectScope() ? {title: 'Project note'} : {})}});
}
function ntUploadButton(n) {
  const dirty = ntEditState?.id === n.id && ntEditState.dirty;
  const busy = ntUploadingIds.has(n.id);
  if (ntScope() === '/root') {
    const attempt = ntGetUploadAttempt(n.id);
    const content = ntEditState?.id === n.id ? ntEditState.lines.join("\n") : n.content;
    const disabled = busy || !String(content || "").trim();
    const label = busy ? "Submitting…" : attempt ? "Retry" : "Add to Context";
    return `<button class="btn-line btn-sm" id="ntupload" type="button"${disabled ? " disabled" : ""}>${ICO_UPLOAD}${label}</button>`;
  }
  const disabled = busy || (!dirty && (!n.content.trim() || (n.uploadId && !n.changedSinceUpload)));
  const label = busy ? "Submitting…" : n.uploadId ? "Send updated version" : "Add to Context";
  return `<button class="btn-line btn-sm" id="ntupload" type="button"${disabled ? " disabled" : ""}>${ICO_UPLOAD}${label}</button>`;
}
function ntFilingHtml(n) {
  if (ntScope() === '/root') {
    return (n.filerSubmissions || []).map(submission => {
      const changed = submission.changedSinceSubmission || (ntEditState?.id === n.id && ntEditState.dirty);
      const route = `#/global/context/library/${encodeURIComponent(submission.uploadId)}`;
      return `<div class="ntfilingrow" data-upload-id="${esc(submission.uploadId)}">${srcFilingLine(submission.filing, {changed})}<a class="ntmetalink" target="_blank" rel="noopener" href="${route}">View in Context</a>${submission.filing?.retryable === true ? `<button class="ntmetalink ntretryfiler" type="button" data-upload-id="${esc(submission.uploadId)}">Retry</button>` : ""}</div>`;
    }).join("");
  }
  if (!n.uploadId) return "";
  const f = n.filing;
  const changed = n.changedSinceUpload || (ntEditState?.id === n.id && ntEditState.dirty);
  return `${srcFilingLine(f, {changed})}
    ${f ? '<button class="ntmetalink" id="ntviewcontext" type="button">View in Context</button>' : ""}
    ${f?.retryable === true ? '<button class="ntmetalink" id="ntretry" type="button">Retry</button>' : ""}`;
}
function ntWireUpload() {
  const n = ntById(ntSel); if (!n) return;
  const button = nt$("#ntupload"); if (button) button.onclick = () => ntDoUpload(n.id);
  if (ntScope() === '/root') {
    nt$$('.ntretryfiler').forEach(retry => retry.onclick = () => ntRetryFiling(retry.dataset.uploadId));
    return;
  }
  const view = nt$("#ntviewcontext"); if (view) view.onclick = async () => {
    const project = ntScope();
    if (!await ntFlush() || ntScope() !== project) return;
    state.ctx = "_source/" + n.uploadId;
    goTab("context");
  };
  const retry = nt$("#ntretry"); if (retry) retry.onclick = () => ntRetryFiling(n.uploadId);
}
// Exact retry of one submitted source: current document revision is inspected first; an uncertain outcome repeats the same request.
function ntRetryFiling(uploadId) {
  const where = ntScope(), scope = where === '/root' ? {kind: 'root'} : {kind: 'project', id: where};
  const noteId = ntSel, listKey = ntListKey(), wrap = nt$("#ntuploadwrap"), generation = ntGeneration;
  const note = ntById(noteId), shown = (where === '/root' ? (note?.filerSubmissions || []).find(item => item.uploadId === uploadId)?.filing : note?.filing)?.document_revision;   // what the owner is looking at
  // Bound to this note, this editor's lifetime, its list and the exact wrap on screen: leaving for another
  // note or mount sends nothing and repaints nothing.
  const live = () => ntGeneration === generation && ntActive() && ntScope() === where && ntListKey() === listKey && ntSel === noteId && !!wrap && wrap.isConnected && nt$("#ntuploadwrap") === wrap;
  return srcAct({scope, op: 'context_retry', target: uploadId, live,
    inspect: srcRevisionInspect(scope, uploadId, shown), success: 'Requested.',
    report: (text, tone) => { if (tone !== 'info' && live()) ntSay(text, {at: wrap}); },
    refresh: async quiet => { if (quiet === true || !live()) return; await ntFetch(); if (!live()) return; ntPaintUpload(); ntWatchFiling(); }});
}
function ntPaintUpload() {
  if (!ntActive()) return;
  const n = ntById(ntSel); if (!n) return;
  const wrap = nt$("#ntuploadwrap"); if (wrap) wrap.innerHTML = ntUploadButton(n);
  const status = nt$("#ntfiling"); if (status) status.innerHTML = ntFilingHtml(n);
  ntWireUpload();
}
async function ntDoUpload(id) {
  if (ntUploadingIds.has(id)) return;
  const scope = ntScope(), generation = ntGeneration;
  let locked = [], uncertain = false, attempt = null;
  ntUploadingIds.add(id); ntPaintUpload();
  try {
    attempt = ntScope() === '/root' ? ntGetUploadAttempt(id) : null;
    if (!attempt) {
      if (ntEditState && !await ntSaveNow()) return;
      if (ntGeneration !== generation || ntScope() !== scope || ntEditState?.dirty) return;
      const n = ntById(id); if (!n) return;
      attempt = {idempotency_key: newRequestId(), document_id: id,
        expected_revision: n.revision, expected_content_hash: n.content_hash};
      if (scope === '/root') ntPutUploadAttempt(id, attempt);
    } else {
      // The exact original key and revision/hash survive a lost response, even if the editor was reloaded.
      ntUploadUncertainIds.add(id);
    }
    locked = [...nt$$('#nttitle')];
    locked.forEach(el => el.readOnly = true);
    ntEditor?.setEditable(false);
    // The entry ID is already bound by the route. Keep it in local storage so
    // the retry can validate its identity, but send only the supported body.
    const request = {...attempt, ...ntTarget(scope)};
    delete request.document_id;
    const r = ntTargetMissing(scope) ? {error: 'This project is unavailable.'} : await post(`${ntEndpoint(scope)}/${encodeURIComponent(id)}/upload`, request);
    if (r?.error || r?.status === 'error') {
      if (scope === '/root') ntClearUploadAttempt(id);
      ntUploadUncertainIds.delete(id);
      ntSay(`The page was not added to the Context queue. ${typeof r.error === 'string' ? r.error : ''}`);
      return;
    }
    if (r?.status === "signoff_required") {
      if (scope === '/root') ntClearUploadAttempt(id);
      ntUploadUncertainIds.delete(id);
      ntSay('This waits for your approval.', {error: false}); return;
    }
    if (!['accepted', 'ok'].includes(r?.status)) throw new Error('The filing response was uncertain.');
    if (scope === '/root') ntClearUploadAttempt(id);
    ntUploadUncertainIds.delete(id);
    if (ntGeneration !== generation || ntScope() !== scope) return;
    await ntFetch();
    if (scope !== '/root') {
      const fresh = ntById(id), es = ntEditState;
      if (fresh && es?.id === id && es.project === scope) { es.revision = fresh.revision; es.content_hash = fresh.content_hash; }
    }
    ntSay('Added to the Context queue.', {error: false});
    ntWatchFiling();
  } catch (error) {
    uncertain = scope === '/root' && Boolean(attempt);
    if (uncertain) ntUploadUncertainIds.add(id);
    ntSay(uncertain ? 'It is not known whether the page reached the Context queue. Press Retry to check.' : 'The page was not added to the Context queue. Try again.');
  }
  finally {
    ntUploadingIds.delete(id);
    if (!uncertain) { locked.forEach(el => el.readOnly = false); ntEditor?.setEditable(!ntEditingLocked(id)); }
    ntPaintUpload();
  }
}
function ntUploadAttemptStorageKey(id) { return `nt-filer-upload:${id}`; }
function ntGetUploadAttempt(id) {
  try { const value = JSON.parse(localStorage.getItem(ntUploadAttemptStorageKey(id)) || 'null'); return value?.idempotency_key && value.document_id === id ? value : null; }
  catch (_) { return null; }
}
function ntPutUploadAttempt(id, value) { try { localStorage.setItem(ntUploadAttemptStorageKey(id), JSON.stringify(value)); } catch (_) {} }
function ntClearUploadAttempt(id) { try { localStorage.removeItem(ntUploadAttemptStorageKey(id)); } catch (_) {} }
function ntWatchFiling() {
  clearTimeout(ntFilingPoll);
  ntFilingPoll = null;
  const scope = ntScope(), generation = ntGeneration;
  const active = ntNotes.some(n => scope === '/root'
    ? (n.filerSubmissions || []).some(sub => srcActive(sub.filing))
    : srcActive(n.filing));
  if (!ntActive() || !active) return;
  ntFilingPoll = setTimeout(async () => {
    if (ntGeneration !== generation || ntScope() !== scope || !ntActive()) return;
    try {await ntFetch(); ntPaintUpload();} catch (_) { /* retry on the next poll */ }
    if (ntGeneration === generation) ntWatchFiling();
  }, 3000);
}
// A Context queue change in any namespace may alter a submitted snapshot's status; this only rereads it (view-only, no timer).
onChange(['context_queue'], null, async () => {
  if (!ntActive() || !ntNotes.some(n => n.uploadId || (n.filerSubmissions || []).length)) return;
  const scope = ntScope(), generation = ntGeneration;
  try { await ntFetch(); if (ntGeneration === generation && ntActive() && ntScope() === scope) { ntPaintUpload(); ntWatchFiling(); } } catch (_) { /* the next event or the filing poll retries */ }
});

// ---- native mount (the dashboard's agent pane)
// The pane mounts the same Global Journal in its own host element instead of booting a second dashboard document.
// The mount owns the root, the explicit scope and the lifetime: async paints stop through `live` as soon as the
// pane leaves the view, and every timer, observer and listener is released by `dispose`. One Journal is mounted
// per document, so the editor's element ids stay unique and its queries always resolve inside this host.
function journalMount(root, options = {}) {
  if (!root) return null;
  if (ntMount) journalDispose();
  const mount = {
    root, scope: options.scope || '/root', dead: false,
    live: typeof options.isCurrent === 'function' ? options.isCurrent : () => root.isConnected,
  };
  ntMount = mount;
  ntGeneration++;   // a new editor: reads started by any earlier one can no longer land in it
  // Keep the last successful list for this same scope so reopening paints immediately.
  // Responses still belong to their original generation; drafts and timers remain mount-owned.
  clearTimeout(ntSaveT); clearTimeout(ntFilingPoll); ntFilingPoll = null;
  if (ntLoadedScope !== mount.scope) { ntNotes = []; ntLoadedScope = null; ntNext = null; ntTotal = null; ntLoadedPages = 0; }
  ntSel = null; ntSearch = ''; ntRestoredProject = null;
  if (ntEditState && !ntEditState.dirty) ntEditState = null;   // an unsaved draft stays until its own entry is shown
  root.innerHTML = '<section id="tbody" class="tbody nt" aria-label="Journal"></section>';
  ntOpenView();
  // The mount's own API is bound to this lifetime: a retired mount reads, saves and repaints nothing.
  const current = () => ntMount === mount && !mount.dead;
  return {
    root,
    fetch: () => current() ? ntFetch() : Promise.resolve(null),
    select: id => current() ? ntSelect(id) : Promise.resolve(),
    flush: () => current() ? ntFlush() : Promise.resolve(true),
    dirty: () => current() && !!ntEditState && (ntEditState.dirty || ntEditState.saving),
    dispose: () => (current() ? journalDispose() : false),
  };
}
// Tear the mounted Journal down: it stops being live first (no repaint or poll can land afterwards), then its
// timers, resize observer and host DOM go. An edit still in flight is saved; a draft that cannot be saved is
// kept so reopening its entry shows the owner's text instead of the stored revision.
function journalDispose() {
  const mount = ntMount;
  if (!mount) return false;
  mount.dead = true;
  ntGeneration++;   // retire the read generation with the mount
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
