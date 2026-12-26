// The Learning page: factual Context learnings to decide, plus a read-only paged archive of older "delta" records. The
// archive is read a page at a time: an oversized page arrives as byte chunks (content_cursor) before it is parsed, and only
// then are the evidence and history cursors followed.
const LN_TAGS = {fact: ["Fact", COLORS.blue], decision: ["Decision", COLORS.plum], rule: ["Rule", COLORS.red], idea: ["Idea", COLORS.amber], question: ["Question", COLORS.teal]};
const lnTag = key => {
  const known = LN_TAGS[key];
  return known ? {label: known[0], hex: known[1]} : {label: String(key || "other"), hex: "var(--fg-3)"};
};
const lnSvg = inner => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">${inner}</svg>`;
const LN_SCOPE_BY_KEY = Object.fromEntries([
  ["project", "This project", '<path d="m2 7 4.41-4.41A2 2 0 0 1 7.83 2h8.34a2 2 0 0 1 1.42.59L22 7"/><path d="M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"/><path d="M15 22v-4a2 2 0 0 0-2-2h-2a2 2 0 0 0-2 2v4"/><path d="M2 7h20"/>'],
  ["agent", "This agent", AICONS.bot],
  ["agent_kind", "This agent kind", '<path d="M12.83 2.18a2 2 0 0 0-1.66 0L2.6 6.08a1 1 0 0 0 0 1.83l8.58 3.91a2 2 0 0 0 1.66 0l8.58-3.9a1 1 0 0 0 0-1.83Z"/><path d="m6.08 12.9-3.49 1.59a1 1 0 0 0 0 1.81l8.58 3.91a2 2 0 0 0 1.66 0l8.58-3.9a1 1 0 0 0 0-1.83l-3.51-1.6"/>'],
  ["global", "All projects", AICONS.globe],
].map(([key, label, paths]) => [key, {key, label, ico: lnSvg(paths)}]));
const LN_BUCKETS = {context: {label: "Context", hex: COLORS.teal}, delta: {label: "Delta", hex: COLORS.plum}};
const LN_STATE_HEX = {accepted: "#30D158", "in-progress": "#30D158", rejected: "#FF453A", "rejected-in-work": "#FF453A"};
const lnCanRevert = it => ["accepted", "rejected"].includes(it?.state) && !it.intake_pending && !it.filing?.upload_id;

// notes: draft notes per id (saved until the decision goes through); said: last failure per id; busy: ids being written
let _ln = lnFresh(null, {});
const lnWorkspace = () => state.scope === 'global' ? 'global' : state.project;
const lnBase = () => state.scope === 'global' ? '/root/learnings' : `/project/${state.project}/learnings`;
const lnActive = () => state.scope === 'global' ? state.globalTab === 'context' && location.hash.split('/')[3] === 'learning' : state.ctx === '_learning';
const lnDraftKey = () => `lnnotes:${lnWorkspace()}`;
function lnDraftsLoad() { try { return JSON.parse(ls(lnDraftKey()) || "{}") || {}; } catch (_) { return {}; } }
function lnDraftsSave() { ls(lnDraftKey(), JSON.stringify(_ln.notes)); }
function lnFresh(project = lnWorkspace(), notes = lnDraftsLoad()) {
  return {project, items: [], notes, noteOpen: {}, said: {}, busy: {}, q: "", view: "review", hist: null};
}
const LN_HISTORY_LIMIT = 50;
const LN_CONTENT_CHUNKS_PER_ACTION = 40;   // a longer page is resumed with "Keep loading"
// The global route may end in a record id, whose history it opens.
function lnLinkedHistoryId() {
  if (state.scope !== 'global') return '';
  try { return decodeURIComponent(location.hash.split('/')[4] || ''); } catch (_) { return ''; }
}

const lnOpenItem = it => !!it && (!it.state || it.state === "open");
const lnNote = it => it?.decision?.note || "";
const lnErr = r => r?.error?.message || r?.error || "No reply from the server";
const lnReason = e => explainFailure(String(e?.code || ""), e?.message, e?.httpStatus, e?.details);
const lnWho = actor => String(actor || "").replace(/^(agent|human|system):/, "");
// `t`: ISO string or epoch seconds
function lnRel(t) {
  const ms = typeof t === "number" ? t * 1000 : Date.parse(t);
  if (isNaN(ms)) return "";
  const delta = ms - Date.now(), size = Math.abs(delta);
  if (size < 60e3) return "now";
  const span = size < 3600e3 ? `${Math.round(size / 60e3)}m` : size < 129600e3 ? `${Math.round(size / 3600e3)}h` : `${Math.round(size / 86400e3)}d`;
  return delta < 0 ? `${span} ago` : `in ${span}`;
}
function lnSourceAge(t) {
  const at = Date.parse(t || "");
  if (!Number.isFinite(at)) return "";
  const minutes = Math.max(0, Math.floor((Date.now() - at) / 60000));
  if (minutes < 1) return "just now";
  const [n, unit] = minutes < 60 ? [minutes, "minute"] : minutes < 1440 ? [Math.floor(minutes / 60), "hour"] : [Math.floor(minutes / 1440), "day"];
  return `${n} ${unit}${n === 1 ? "" : "s"} ago`;
}
// the people a learning's text names
function lnTouches(item, people) {
  const text = String(item?.text || "");
  const named = name => new RegExp(`\\b${String(name).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\b`, "i").test(text);
  return (people || []).filter(p => [p.name].concat(p.aka || []).filter(Boolean).some(named)).map(p => ({label: p.name, kind: "person"}));
}
// every word of the query must appear somewhere on the card
function lnMatch(item, q, people, draft) {
  const words = String(q || "").toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return true;
  const it = item || {}, observed = it.observed || {};
  const hay = [it.text, it.tag, it.scope, it.bucket, it.state, it.agent_note, observed.agent, observed.agent_kind, lnNote(it), draft, it.id, it.learning_id, it.evidence?.owner_quote,
    ...lnTouches(it, people).map(x => x.label)].filter(Boolean).join(" ").toLowerCase();
  return words.every(word => hay.includes(word));
}

const lnIsHistorical = it => it?.bucket === "delta";
const LN_STATE_LABEL = {open: "Open", accepted: "Accepted", rejected: "Rejected", "in-progress": "In progress", implemented: "Implemented", "rejected-in-work": "Rejected in work"};
const lnStateLabel = v => LN_STATE_LABEL[v] || String(v || "open");
const lnHistoryId = it => String(it?.learning_id || it?.id || "");
const lnSourceKey = s => `${String(s?.run || "")}\u0000${String(s?.session || "")}`;
const lnEventKey = e => String(e?.id || e?.event_id || "");
const lnHistFresh = () => ({items: [], count: null, next_cursor: null, complete: false, read_only: true, busy: false, error: "", failed: null, detail: null});

// Appends the entries whose identity is not shown yet; entries without one are never dropped.
function lnMergeKeyed(existing, incoming, key) {
  const out = Array.isArray(existing) ? existing.slice() : [];
  const seen = new Set(out.map(key));
  for (const entry of Array.isArray(incoming) ? incoming : []) {
    const identity = key(entry);
    if (identity && seen.has(identity)) continue;
    if (identity) seen.add(identity);
    out.push(entry);
  }
  return out;
}
function lnDetailFresh(id) {
  return {id, item: null, sources: [], history: [], evidence_complete: false, references_complete: false, history_complete: false,
    original_transcripts_included: null, next_evidence_cursor: null, next_history_cursor: null, loading: true, busy: "", error: "", streams: {}};
}
// Only the collections the page names are touched.
function lnApplyDetailPage(detail, page) {
  const owns = Array.isArray(page?.page_collections) ? page.page_collections
    : [["sources", "evidence"], ["history", "history"]].filter(([key]) => page && Object.hasOwn(page, key)).map(([, name]) => name);
  const flags = (...keys) => { for (const key of keys) if (page[key] !== undefined) detail[key] = !!page[key]; };
  if (page?.item) detail.item = page.item;
  if (page?.original_transcripts_included !== undefined) detail.original_transcripts_included = page.original_transcripts_included;
  if (owns.includes("evidence")) {
    detail.sources = lnMergeKeyed(detail.sources, page.sources, lnSourceKey);
    flags("evidence_complete", "references_complete");
    detail.next_evidence_cursor = page.next_evidence_cursor || null;
  }
  if (owns.includes("history")) {
    detail.history = lnMergeKeyed(detail.history, page.history, lnEventKey);
    flags("history_complete");
    detail.next_history_cursor = page.next_history_cursor || null;
  }
  detail.loading = false;
  detail.error = "";
  return detail;
}

function lnReviewUrl(base, id, selection) {
  const query = new URLSearchParams(Object.entries(selection || {}).filter(([, value]) => value));
  return `${base}/${encodeURIComponent(id)}/review${String(query) && `?${query}`}`;
}
// Reads or resumes one page: {page}, {stream} when the chunk budget ran out, or an error answer. The unfinished stream stays in
// detail.streams[kind]; a cursor that repeats or does not advance is an error.
async function lnAdvanceStream(detail, kind, selection) {
  const base = lnBase(), {id} = detail;
  const drop = () => { delete detail.streams[kind]; };
  const fail = () => { drop(); return {error: {message: "The server's answer could not be read."}}; };
  let stream = detail.streams[kind], chunk = null, cursor = null, budget = LN_CONTENT_CHUNKS_PER_ACTION;
  if (stream && stream.workspace !== lnWorkspace()) { drop(); stream = null; }
  if (!stream) {
    const first = await api(lnReviewUrl(base, id, selection));
    if (!first || first.error) return first;
    const stub = first.next_content_cursor && first.item === undefined && first.sources === undefined && first.history === undefined;
    if (typeof first.content !== "string" && !stub) return {page: first};
    stream = detail.streams[kind] = {workspace: lnWorkspace(), selection: {...selection}, parts: [], seen: [], next: first.next_content_cursor};
    if (typeof first.content === "string") chunk = first;
  }
  for (;;) {
    if (chunk) {
      if (typeof chunk.content !== "string" || chunk.encoding !== "json") return fail();
      const next = chunk.complete ? null : chunk.next_content_cursor;
      if (!chunk.complete && (!next || next === cursor || stream.seen.includes(next))) return fail();
      if (cursor !== null) stream.seen.push(cursor);
      stream.parts.push(chunk.content);
      stream.next = next;
      budget--;
    }
    if (budget <= 0 || !stream.next) break;
    cursor = stream.next;
    if (stream.seen.includes(cursor)) return fail();
    chunk = await api(lnReviewUrl(base, id, {...stream.selection, content_cursor: cursor}));
    if (!chunk || chunk.error) return chunk;
  }
  if (stream.next) return {stream};
  drop();
  try { return {page: JSON.parse(stream.parts.join(""))}; } catch (_) { return fail(); }
}
// Reads one page into the open record, unless that record or workspace was left meanwhile.
async function lnReadReviewPage(hist, detail, kind, selection) {
  const workspace = lnWorkspace();
  const current = () => _ln.hist === hist && hist.detail === detail && workspace === lnWorkspace();
  lnHistPaint();
  try {
    const result = await lnAdvanceStream(detail, kind, selection);
    if (!current()) return;
    detail.busy = "";
    if (!result || result.error) lnDetailFailed(detail, result);
    else if (result.stream) detail.loading = false;
    else lnApplyDetailPage(detail, result.page);
  } catch (error) {
    if (!current()) return;
    lnDetailFailed(detail, error);
  }
  lnHistPaint();
}
// `lost` means access was withdrawn, so loaded content must go.
function lnFailure(input) {
  const body = input?.error && typeof input.error === "object" ? input.error : input || {};
  const code = input?.coreError?.code || body.code;
  const message = (typeof body.message === "string" && body.message) || (typeof input === "string" && input)
    || (typeof body.error === "string" && body.error) || "The request failed.";
  return {message, lost: [401, 403].includes(input?.httpStatus)
    || ["forbidden", "policy_denied", "invalid_principal", "unauthenticated", "expired_credential"].includes(code)};
}
function lnDetailFailed(detail, input) {
  const {message, lost} = lnFailure(input);
  Object.assign(detail, {loading: false, busy: "", error: message});
  if (lost) Object.assign(detail, {item: null, sources: [], history: [], streams: {}, next_evidence_cursor: null, next_history_cursor: null,
    evidence_complete: false, history_complete: false});
}

async function lnFetch() {
  const workspace = lnWorkspace();
  if (!workspace) return null;
  const data = await api(lnBase());
  if (workspace !== lnWorkspace()) return null;
  if (!data || data.error || !Array.isArray(data.items)) return data;
  _ln.project = workspace;
  _ln.items = data.items;
  // a reverted decision hands its note back as the draft
  for (const it of data.items) {
    const note = lnOpenItem(it) && _ln.notes[it.id] === undefined && (it.reopened?.note || lnNote(it));
    if (note) _ln.notes[it.id] = note;
  }
  return data;
}

async function openLearning() {
  if (_ln.project !== lnWorkspace()) _ln = lnFresh();
  const linked = lnLinkedHistoryId();
  if (linked) _ln.view = "history";
  if (_ln.view !== "history") {
    lnPaint(!_ln.items.length);
    await lnReviewLoad();
    return;
  }
  lnPaint();
  if (!_ln.hist) _ln.hist = lnHistFresh();
  await lnHistoryLoad({reset: !_ln.hist.items.length});
  if (!lnActive()) return;
  if (linked) await lnHistoryOpen(linked);
  else lnHistPaint();
}
async function lnReviewLoad() {
  let data;
  try { data = await lnFetch(); } catch (error) { data = {error: uiFailure(error, {load: true})}; }
  if (!lnActive() || _ln.view !== "review") return;
  if (data?.error) { $("#ctxview")?.replaceChildren(stateBlock("failed", lnErr(data), {run: openLearning})); return; }
  lnPaint();
}
function lnPaint(loading) {
  const v = $("#ctxview");
  if (!v) return;
  const history = _ln.view === "history";
  const tab = (view, label) => `<button type="button" aria-pressed="${_ln.view === view}" data-view="${view}">${label}</button>`;
  const column = (cls, title) => `<div class="${cls}"><div class="sh">${title} <span class="cnt"></span></div><div class="lnbody"></div></div>`;
  v.innerHTML = `${state.scope !== "global" && typeof ctxCrumbs === "function" ? ctxCrumbs("", "Learning") : ""}
    <div class="th"><h2>Learning</h2><span class="sp"></span><div class="seg" role="group" aria-label="Learning view">
    ${tab("review", "Learnings")}
    ${tab("history", "Older records")}</div>
      <input class="inp lnsearch" id="lnsearch" type="search" placeholder="${history ? "Search older records" : "Search"}" aria-label="Search" spellcheck="false" value="${esc(_ln.q)}"></div>
    ${history ? `<p class="lnfootnote">Older learnings about how agents work. They are kept to read; nothing here can be changed.</p><div class="lnhist"></div>`
      : `<div class="lnsplit">
      ${column("lnq", "Waiting on you")}
      ${column("lndone", "Decided")}
    </div>`}`;
  if (typeof wireCrumbs === "function") wireCrumbs(v);
  v.querySelectorAll("[data-view]").forEach(button => button.onclick = () => {
    const view = button.dataset.view === "history" ? "history" : "review";
    if (_ln.view === view) return;
    _ln.view = view;
    if (view === "history" && !_ln.hist) _ln.hist = lnHistFresh();
    lnPaint(!_ln.items.length && view === "review");
    if (view === "history") lnHistoryLoad({reset: !_ln.hist.items.length}).then(() => { if (lnActive()) lnHistPaint(); });
    else if (!_ln.items.length) lnReviewLoad();
  });
  const body = () => history ? lnHistPaint() : lnPaintCols(loading);
  const search = v.querySelector("#lnsearch");
  if (search) search.oninput = () => { _ln.q = search.value; body(); };
  body();
}
// repaints the two columns only, never the search box
function lnPaintCols(loading) {
  const v = $("#ctxview");
  if (!v) return;
  const people = state.scope === "global" ? [] : (typeof _ctxData !== "undefined" && _ctxData?.people) || [];
  const all = (Array.isArray(_ln.items) ? _ln.items : []).filter(it => !lnIsHistorical(it) && it.state !== "implemented" && !it.filing?.upload_id);
  const q = _ln.q.trim();
  const time = value => Date.parse(value || "") || 0;
  const cards = list => `<div class="mkcards">${lnRelatedGroups(list).map(group => {
    const html = group.map(it => lnCardHtml(it, people)).join('');
    return group.length > 1 ? `<section class="lnrelatedgroup"><p class="lnpending">These are related. Look at them together.</p>${html}</section>` : html;
  }).join('')}</div>`;
  const column = (selector, list, draft, when, waiting, empty) => {
    const shown = list.filter(it => lnMatch(it, q, people, draft(it))).sort((a, b) => when(b) - when(a));
    const count = v.querySelector(`${selector} .cnt`);
    if (count) count.textContent = q && shown.length !== list.length ? `${shown.length}/${list.length}` : String(list.length);
    return waiting || (shown.length ? cards(shown) : `<div class="empty">${empty}</div>`);
  };
  const left = column(".lnq", all.filter(lnOpenItem), it => _ln.notes[it.id], it => time(it.created),
    loading && `<div class="empty">Loading…</div>`, q ? "No open card matches." : "Nothing waiting on you.");
  const right = column(".lndone", all.filter(it => !lnOpenItem(it)), () => undefined, it => time(it.decision?.created || it.created),
    "", q ? "No decided card matches." : "Nothing decided yet.");
  // a note being typed keeps its focus and caret over the repaint
  const note = document.activeElement?.matches?.(".lncard .lnnote") ? document.activeElement : null;
  const typing = note && {id: note.closest(".lncard").dataset.id, start: note.selectionStart, end: note.selectionEnd};
  for (const [selector, html] of [[".lnq .lnbody", left], [".lndone .lnbody", right]]) {
    const body = v.querySelector(selector);
    if (body) body.innerHTML = html;
  }
  lnWire(v);
  const again = typing && [...v.querySelectorAll(".lncard")].find(card => card.dataset.id === typing.id)?.querySelector(".lnnote");
  if (!again) return;
  const details = again.closest("details");
  if (details) details.open = true;
  again.focus({preventScroll: true});
  again.setSelectionRange(typing.start, typing.end);
}

// `cursor` repeats an exact failed request
async function lnHistoryLoad({reset = false, cursor} = {}) {
  const workspace = lnWorkspace();
  if (!workspace) return;
  if (!_ln.hist) _ln.hist = lnHistFresh();
  const hist = _ln.hist;
  if (hist.busy) return;
  const requested = cursor !== undefined ? cursor : reset ? null : hist.next_cursor;
  Object.assign(hist, {busy: true, error: "", failed: null});
  let page;
  try { page = await api(`${lnBase()}/history?limit=${LN_HISTORY_LIMIT}${requested ? `&cursor=${encodeURIComponent(requested)}` : ""}`); }
  catch (error) { page = {error: error.message}; }
  hist.busy = false;
  if (workspace !== lnWorkspace() || _ln.hist !== hist) return;
  if (!page || page.error || !Array.isArray(page.items)) {
    const {message, lost} = lnFailure(page);
    // lost access withholds everything, and the retry starts over
    if (lost) Object.assign(hist, {items: [], count: null, next_cursor: null, detail: null, failed: {reset: true, cursor: null}});
    else hist.failed = {reset, cursor: requested};
    hist.error = message;
  } else {
    hist.items = reset ? page.items : lnMergeKeyed(hist.items, page.items, lnHistoryId);
    if (Number.isFinite(page.count)) hist.count = page.count;
    hist.next_cursor = page.next_cursor || null;
  }
  lnHistPaint();
}
async function lnHistoryOpen(id) {
  if (!_ln.hist) _ln.hist = lnHistFresh();
  const hist = _ln.hist, detail = hist.detail = lnDetailFresh(id);
  await lnReadReviewPage(hist, detail, "initial", {});
}
// kind: "initial", "evidence" or "history"; an unfinished stream is resumed with its own selection
async function lnHistoryMore(kind) {
  const hist = _ln.hist, detail = hist?.detail;
  if (!detail || detail.busy) return;
  let selection = detail.streams[kind]?.selection;
  if (!selection) {
    if (kind === "initial") return lnHistoryOpen(detail.id);
    const cursor = kind === "evidence" ? detail.next_evidence_cursor : detail.next_history_cursor;
    if (!cursor) return;
    selection = kind === "evidence" ? {evidence_cursor: cursor} : {history_cursor: cursor};
  }
  detail.busy = kind;
  detail.error = "";
  await lnReadReviewPage(hist, detail, kind, selection);
}
function lnHistoricalStatus(it) {
  const decision = it.decision && typeof it.decision === "object" ? it.decision.state : it.decision;
  const bits = [...new Set([it.state, decision, it.work_state].filter(Boolean).map(lnStateLabel))];
  if (it.filed) bits.push("Filed");
  if (it.reconciled_into) bits.push("Reconciled");
  return bits.join(" · ") || "Open";
}
// `pad` is the indentation inside the emitted markup
function lnHistCaption(it, pad) {
  const {label, hex} = lnTag(it.tag);
  return `<div class="lnhisthead"><span class="lntag" style="--tc:${esc(hex)}">${esc(label)}</span>
${pad}${it.filed ? `<span class="lnstatus">Filed</span>` : ""}${it.reconciled_into ? `<span class="lnstatus">Reconciled into ${esc(it.reconciled_into)}</span>` : ""}
${pad}<span class="sp"></span><span class="ago">${esc(lnRel(it.created))}</span></div>`;
}
function lnHistRowHtml(it) {
  const id = lnHistoryId(it);
  return `<button type="button" class="lnhistrow" data-hist-id="${esc(id)}">
    ${lnHistCaption(it, "      ")}
    <div class="lnhisttext">${esc(it.text || "")}</div>${it.text_truncated ? `<span class="lntrunc">Shortened</span>` : ""}
    <div class="lnhistmeta"><span>${esc(lnHistoricalStatus(it))}</span><span class="lnhistid">${esc(id)}</span><span>${esc(LN_SCOPE_BY_KEY[it.scope]?.label || it.scope || "")}</span></div>
  </button>`;
}
function lnHistListHtml(hist) {
  const items = hist.items.filter(it => lnMatch(it, _ln.q.trim(), [], ""));
  const banner = hist.error ? `<div class="empty bad lnhistfailure">${esc(hist.error)}</div>` : "";
  const button = (attr, label) => `<button type="button" class="btn-line btn-sm" ${attr} ${hist.busy ? "disabled" : ""}>${label}</button>`;
  const shown = hist.items.length, total = Number.isFinite(hist.count) ? hist.count : shown;
  const caption = shown ? `${shown < total ? `${shown} of` : "All"} ${total} · ${state.scope === "global" ? "all projects" : "this project"}` : "";
  const foot = `<div class="lnhistfoot"><span>${caption && esc(caption)}</span><span class="sp"></span>
    ${hist.error && hist.failed ? button("data-hist-retry", "Try again") : hist.next_cursor ? button("data-hist-more", "Load more") : ""}</div>`;
  if (!shown) {
    if (hist.busy && !hist.error) return `<div class="empty">Loading…</div>`;
    return hist.error ? `${banner}${foot}` : `<div class="empty">No older records here.</div>`;
  }
  return `${banner}<div class="lnhistlist">${items.length ? items.map(lnHistRowHtml).join("") : `<div class="empty">No record matches.</div>`}</div>${foot}`;
}
function lnSnapshotSummary(snapshot) {
  if (!snapshot || typeof snapshot !== "object") return "";
  const bits = ["revision", "state", "work_state", "decision", "scope", "bucket", "tag"].filter(key => ![undefined, null, ""].includes(snapshot[key]))
    .map(key => `${key}: ${typeof snapshot[key] === "object" ? JSON.stringify(snapshot[key]) : snapshot[key]}`);
  const note = snapshot.decision && typeof snapshot.decision === "object" ? snapshot.decision.note : snapshot.note;
  if (note) bits.push(`note: ${note}`);
  for (const [label, value] of [["text", snapshot.text], ["agent note", snapshot.agent_note]]) {
    if (value) bits.push(`${label}: ${String(value).slice(0, 300)}${String(value).length > 300 ? "…" : ""}`);
  }
  return bits.join(" · ");
}
function lnHistEventHtml(event) {
  const id = lnEventKey(event);
  const state = (label, snapshot) => {
    const text = lnSnapshotSummary(snapshot);
    return text ? `<div class="lnhiststate"><span class="lnnotelabel">${label}</span>${esc(text)}</div>` : "";
  };
  return `<article class="lnhistevent" data-event="${esc(id)}">
    <div class="lnhisthead"><span class="lnhisteventname">${esc(event.event || "change")}</span><span class="sp"></span>
      <span class="ago">${esc(event.created_at ? sjDateTime(event.created_at) : "")}</span></div>
    <div class="lnhistmeta"><span>${esc(lnWho(event.actor_id))}</span><span class="lnhistid">${esc(id)}</span></div>
    ${state("Before", event.before_json)}
    ${state("After", event.after_json)}
    <details class="lnhistjson"><summary>Everything recorded</summary>
      <pre>${esc(JSON.stringify({before: event.before_json, after: event.after_json}, null, 2))}</pre></details>
  </article>`;
}
function lnStreamPendingHtml(detail, kind, subject) {
  return detail.streams?.[kind] ? `<p class="lncompleteness warn">${esc(subject)} is long and only part of it has been read. Press “Keep loading” to read the rest and show it.</p>` : "";
}
// resumes an unfinished stream, else follows `cursor`
function lnStreamButtonHtml(detail, kind, cursor) {
  const pending = detail.streams?.[kind];
  if (!pending && !cursor) return "";
  return `<button type="button" class="btn-line btn-sm" data-hist-more="${pending ? esc(kind) : kind}" ${detail.busy ? "disabled" : ""}>${detail.error ? "Try again" : pending ? "Keep loading" : "Load more"}</button>`;
}
function lnHistEvidenceHtml(detail) {
  const sources = detail.sources || [], available = sources.filter(source => source.status === "available").length, missing = sources.length - available;
  const lacking = !missing ? "" : available ? `${missing} of ${sources.length} sources cannot be shown.`
    : `The text of ${missing === 1 ? "this source" : "these sources"} was not saved.`;
  const warn = text => `<p class="lncompleteness warn">${text}</p>`;
  const card = source => {
    const saved = source.status === "available";
    return `<article class="lnsource" data-run="${esc(source.run || "")}" data-session="${esc(source.session || "")}">
      <div class="lnhisthead"><span class="lnsourcestatus ${saved ? "ok" : "missing"}">${esc(saved ? "saved" : "missing")}</span><span class="sp"></span>
        <span class="lnhistid">run ${esc(source.run || "unknown")} · session ${esc(source.session || "unknown")}</span></div>
      ${source.core?.markdown ? `<pre>${esc(source.core.markdown)}</pre>` : `<p class="lnmissing">The text of this source was not saved.</p>`}
    </article>`;
  };
  return `<section class="lnhistsection"><div class="sh">Sources <span class="cnt">${available}/${sources.length}</span></div>
    ${lacking && warn(esc(lacking))}
    ${detail.original_transcripts_included === false ? `<p class="lnfootnote">These are the parts saved at the time, not the whole conversation.</p>` : ""}
    ${lnStreamPendingHtml(detail, "evidence", "This list of sources")}
    ${sources.length ? `<div class="lnsources">${sources.map(card).join("")}</div>` : detail.evidence_complete ? `<div class="empty">No sources are recorded.</div>` : ""}
    ${!detail.streams?.evidence && !detail.evidence_complete ? warn("There may be more sources than these.") : ""}
    ${detail.references_complete === false ? warn("Some sources could not be identified, so this list may not be complete.") : ""}
    <div class="lnhistfoot"><span class="sp"></span>${lnStreamButtonHtml(detail, "evidence", detail.next_evidence_cursor)}</div>
  </section>`;
}
function lnHistHistoryHtml(detail) {
  const events = detail.history || [], pending = !!detail.streams?.history;
  return `<section class="lnhistsection"><div class="sh">History <span class="cnt">${events.length}</span></div>
    ${events.length ? `<div class="lnhistevents">${events.map(lnHistEventHtml).join("")}</div>` : detail.history_complete && !pending ? `<div class="empty">No history is recorded.</div>` : ""}
    ${lnStreamPendingHtml(detail, "history", "This history")}
    ${!pending && !detail.history_complete ? `<p class="lncompleteness warn">There may be more history than this.</p>` : ""}
    <div class="lnhistfoot"><span class="sp"></span>${lnStreamButtonHtml(detail, "history", detail.next_history_cursor)}</div>
  </section>`;
}
function lnHistDetailHtml(detail) {
  const head = `<div class="lnhistdetailhead"><button type="button" class="btn-line btn-sm" data-hist-back>← Older records</button></div>`;
  const failure = detail.error ? `<div class="empty bad lnhistfailure">${esc(detail.error)}</div>` : "";
  const foot = button => `<div class="lnhistfoot"><span class="sp"></span>${button}</div>`;
  if (detail.streams?.initial) return `${head}${failure}
    <div class="lnhistdetail" data-id="${esc(detail.id)}">${lnStreamPendingHtml(detail, "initial", "This record")}
      ${foot(lnStreamButtonHtml(detail, "initial"))}</div>`;
  const {item} = detail;
  if (!item) {
    if (detail.loading) return `${head}<div class="empty">Loading…</div>`;
    return detail.error ? `${head}${failure}${foot(`\n      ${lnStreamButtonHtml(detail, "initial", true)}`)}` : `${head}<div class="empty">Nothing is open.</div>`;
  }
  const note = lnNote(item);
  const block = (cls, label, text) => `<div class="${cls}"><span class="lnnotelabel">${label}</span>${esc(text)}</div>`;
  return `${head}${failure}
    <article class="lnhistdetail" data-id="${esc(detail.id)}">
      ${lnHistCaption(item, "        ")}
      <div class="mkt">${esc(item.text || "")}</div>
      ${item.text_truncated ? `<p class="lncompleteness warn">This text is shortened; the whole record is longer.</p>` : ""}
      <div class="lnhistmeta"><span>${esc(lnHistoricalStatus(item))}</span><span>${esc(LN_SCOPE_BY_KEY[item.scope]?.label || item.scope || "")}</span>
        <span class="lnhistid">${esc(detail.id)}</span>${item.revision !== undefined ? `<span>revision ${esc(item.revision)}</span>` : ""}</div>
      ${note ? block("lnwhy", "Your note", note) : ""}
      ${item.agent_note ? block("lnagentnote", "Agent note", item.agent_note) : ""}
      ${Array.isArray(item.targets) && item.targets.length ? block("lnhiststate", "Commit targets", JSON.stringify(item.targets, null, 2)) : ""}
      ${item.outcome && Object.keys(item.outcome).length ? block("lnhiststate", "Outcome", JSON.stringify(item.outcome, null, 2)) : ""}
      ${lnHistEvidenceHtml(detail)}
      ${lnHistHistoryHtml(detail)}
    </article>`;
}
function lnHistPaint() {
  const host = document.querySelector(".lnhist");
  if (!host) return;
  const hist = _ln.hist;
  if (!hist) { host.innerHTML = `<div class="empty">Loading…</div>`; return; }
  host.innerHTML = hist.detail ? lnHistDetailHtml(hist.detail) : lnHistListHtml(hist);
  const on = (attr, run) => host.querySelectorAll(`[${attr}]`).forEach(el => el.onclick = () => run(el.dataset));
  on("data-hist-back", () => { if (_ln.hist) { _ln.hist.detail = null; lnHistPaint(); } });
  on("data-hist-id", data => lnHistoryOpen(data.histId));
  on("data-hist-more", data => data.histMore ? lnHistoryMore(data.histMore) : lnHistoryLoad());
  on("data-hist-retry", () => {
    const failed = _ln.hist?.failed;
    if (failed) lnHistoryLoad({reset: !!failed.reset, cursor: failed.cursor});
  });
}

// cards linked by a contradiction or an unsettled reconciliation stay together
function lnRelatedGroups(items) {
  const byId = new Map(items.map(it => [it.id, it])), links = new Map(items.map(it => [it.id, new Set()]));
  for (const it of items) {
    for (const id of [...(it.contradicts || []), ...(it.reconciliations || []).filter(r => !r.kept_both).map(r => r.earlier?.id)]) {
      if (byId.has(id) && id !== it.id) { links.get(it.id).add(id); links.get(id).add(it.id); }
    }
  }
  const seen = new Set(), groups = [];
  for (const it of items) {
    if (seen.has(it.id)) continue;
    const stack = [it.id], group = [];
    seen.add(it.id);
    while (stack.length) {
      const id = stack.pop();
      group.push(byId.get(id));
      for (const other of links.get(id)) if (!seen.has(other)) { seen.add(other); stack.push(other); }
    }
    groups.push(group);
  }
  return groups;
}

async function lnKeepBoth(it) {
  const workspace = lnWorkspace();
  const failed = reason => lnTell(it.id, `Could not keep both. ${reason}`);
  try {
    const r = await post(`${lnBase()}/${encodeURIComponent(it.id)}/keep-both`, {expected_revision: it.revision});
    if (workspace !== lnWorkspace()) return;
    if (r.error) return failed(lnErr(r));
    await lnRefetch();
  } catch (error) { if (workspace === lnWorkspace()) failed(lnReason(error)); }
}

function lnCardHtml(item, people) {
  const it = item || {}, tag = lnTag(it.tag), observed = it.observed || {}, evidence = it.evidence || {}, isGlobal = it.origin_scope === "global";
  const action = (name, label, cls = "btn-line", attrs = "") => `<button class="${cls} btn-sm" type="button" data-act="${name}"${attrs}>${label}</button>`;
  let choices = 0;
  const pick = Object.values(LN_SCOPE_BY_KEY).map(({key, label, ico}) => {
    // context learnings are project scoped by rule
    const off = (it.bucket === "context" && key !== (isGlobal ? "global" : "project"))
      || (isGlobal && (key === "project" || (["agent", "agent_kind"].includes(key) && !observed.agent))) || !!it.intake_pending;
    if (!off) choices++;
    const reason = key === 'project' ? 'This did not come from one project' : 'It is not known which agent this came from';
    return `<button class="lnscope" type="button" aria-label="${esc(label)}" aria-pressed="${it.scope === key}" data-scope="${esc(key)}" ${off ? `disabled title="${esc(reason)}"` : `title="${esc(label)}"`}>${ico}</button>`;
  }).join("");
  const scopeWord = `<span class="lnscopeword">${esc(LN_SCOPE_BY_KEY[it.scope]?.label || it.scope || "")}</span>`;
  const touches = lnTouches(it, people).map(x => `<span class="chip ${esc(x.kind)}">${esc(x.label)}</span>`).join("");
  const bucket = LN_BUCKETS[it.bucket];
  const bucketTag = bucket ? `<span class="lntag lnbucket" data-bucket="${esc(it.bucket)}" style="--tc:${esc(bucket.hex)}">${esc(bucket.label)}</span>` : "";
  const typeTag = `<span class="lntag" style="--tc:${esc(tag.hex)}">${esc(tag.label)}</span>`;
  const quoted = (text, parts) => `<div class="lnquote">“${esc(text)}”<span class="src">${esc(parts.filter(Boolean).join(" · "))}</span></div>`;
  const session = e => String(e.session || "").slice(0, 8);
  const {source} = evidence;
  const stamp = source ? [String(source.kind).replaceAll('_', ' '), source.actor_name, lnSourceAge(source.at)]
    : [(evidence.turns || []).join(" "), lnWho(observed.agent), session(evidence)];
  const reconciled = (it.reconciliations || []).map(r => {
    const old = r.earlier || {};
    const label = r.kept_both ? 'Kept separately' : !r.automatic ? 'Proposed update — review both'
      : {answered: 'Question answered', updated: 'Later update', duplicate: 'Duplicate combined'}[r.kind] || 'Related evidence';
    return `<details class="lnreconciliation"><summary>${esc(label)}</summary><p><strong>Earlier:</strong> ${esc(old.text || '')}</p>
      <p>${esc(lnSourceAge(old.evidence?.source_at || old.evidence?.source?.at))}</p>
      <blockquote>${esc(old.evidence?.owner_quote || '')}</blockquote><p>${esc(r.reason || '')}</p>
      ${r.automatic && !r.kept_both ? '<button type="button" class="btn-line btn-sm" data-act="keep-both">Keep both</button>' : ''}</details>`;
  }).join('');
  const conflicts = it.contradicts?.length;
  const sourceInfo = `${reconciled}${conflicts ? `<p class="lnpending">Possible conflict with ${conflicts} related learning${conflicts === 1 ? '' : 's'}.</p>` : ''}`;
  const sourceButton = `<button type="button" class="btn-line btn-sm" data-act="source">Source${conflicts ? ' & conflicts' : ''}</button>`;
  const quote = evidence.owner_quote ? quoted(evidence.owner_quote, stamp) : "";
  const agentNote = it.agent_note ? `<div class="lnagentnote"><span class="lnnotelabel">Agent note</span>${esc(it.agent_note)}</div>` : "";
  if (!lnOpenItem(it)) {
    const state = String(it.state), note = lnNote(it);
    const pill = {"in-progress": "In progress", "rejected-in-work": "Rejected in work"}[state];
    const pending = isGlobal && it.bucket === "context" && state === "accepted" ? "Accepted for all projects" : it.intake_pending ? "Not in Context yet"
      : {accepted: "Accepted", rejected: "Rejected"}[state] || (pill ? "" : state);
    return `<div class="mkcard lncard done" data-id="${esc(it.id)}" data-state="${esc(state)}" style="--sc:${esc(LN_STATE_HEX[state] || "var(--fg-3)")}">
      <div class="mkhead">${bucketTag}<span class="lnball" title="${esc(state)}"></span>${pill ? `<span class="lnstate">${esc(pill)}</span>` : ""}${typeTag}${scopeWord}${touches}<span class="sp"></span><span class="ago">${esc(lnRel(it.decision?.created || it.created))}</span></div>
      <div class="mkt">${esc(it.text || "")}</div>
      ${note ? `<div class="lnwhy"><span class="lnnotelabel">Your note</span>${esc(note)}</div>` : ""}
      ${quote}${sourceInfo}<div class="ln-evidence-tools">${sourceButton}</div>${agentNote}
      ${!it.intake_pending ? `<details class="lnowneredit"><summary>Edit your note</summary><textarea class="lnnote" spellcheck="false">${esc(_ln.notes[it.id] ?? note)}</textarea>${action("save-note", "Save")}</details>` : ""}
      ${lnSaidHtml(it.id)}<div class="mkfoot"><span class="lnpending">${esc(pending)}</span><div class="mkacts">
        ${it.intake_pending ? action("resume-intake", "Try again") : ""}
        ${lnCanRevert(it) ? action("reopen", "Revert", "btn-line", ' title="Put it back under Waiting on you; the note stays"') : ""}
      </div></div></div>`;
  }
  const more = Array.isArray(it.evidence_more) ? it.evidence_more.filter(e => e?.owner_quote) : [];
  const repeats = more.length ? `<details class="mkchain"><summary title="Seen ${more.length} more time${more.length === 1 ? '' : 's'}">+${more.length} repeat${more.length === 1 ? "" : "s"}</summary>${
    more.map(e => quoted(e.owner_quote, [(e.turns || []).join(" "), session(e)])).join("")}</details>` : "";
  const wordings = Array.isArray(it.variants) ? it.variants : [];
  const variants = wordings.length ? `<details class="mkchain"><summary>${esc(it.passes || wordings.length)} passes · ${wordings.length} wording${wordings.length === 1 ? "" : "s"}</summary>${
    wordings.map(v => `<div class="lnvar"><div class="vt">${esc(v.text || "")}</div><div class="vm">${esc(v.scope || "")} · ${esc(v.confidence ?? "?")}</div></div>`).join("")}</details>` : "";
  const votes = it.votes != null && it.passes ? `<span class="chip" title="passes that agreed">${esc(it.votes)}/${esc(it.passes)}</span>` : "";
  const draft = _ln.notes[it.id] || "";
  return `<div class="mkcard lncard" tabindex="0" data-id="${esc(it.id)}" data-tag="${esc(it.tag || "")}">
    <div class="mkhead">${bucketTag}${typeTag}${choices > 1 ? `<span class="lnpick">${pick}</span>` : scopeWord}${touches}
      <span class="who">${esc(lnWho(observed.agent))}</span><span class="sp"></span>${votes}<span class="ago">${esc(lnRel(it.created))}</span></div>
    <div class="mkt">${esc(it.text || "")}</div>
    ${quote}${sourceInfo}<div class="ln-evidence-tools">${sourceButton}${repeats}${variants}</div><textarea class="lnnote" placeholder="Note (required to reject)" spellcheck="false" ${_ln.noteOpen[it.id] || draft ? "" : "hidden"}>${esc(draft)}</textarea>
    ${agentNote}
    ${it.intake_failed && !it.intake_pending ? `<p class="lnpending">Your approval could not be completed. This learning is still open. Please approve or reject it again.</p>` : ""}${lnSaidHtml(it.id)}<div class="mkfoot"><div class="mklinks"></div><div class="mkacts">
      ${it.intake_pending ? `<span class="lnpending">Not in Context yet</span>${action("resume-intake", "Try again")}` : `${action("reject", "Reject")}
      ${action("approve", "Approve", "btn-main")}`}
    </div></div></div>`;
}

const lnFind = id => _ln.items.find(it => it.id === id);
const lnSaidHtml = id => _ln.said[id] ? `<p class="lnsaid" role="alert">${esc(_ln.said[id])}</p>` : "";
function lnTell(id, text) {
  _ln.said[id] = text;
  if (lnActive() && _ln.view === "review") lnPaintCols();
}
function lnOpenNote(card) {
  const note = card.querySelector(".lnnote");
  if (!note) return;
  _ln.noteOpen[card.dataset.id] = 1;
  note.hidden = false;
  if (document.activeElement !== note) note.focus();
}
function lnWire(root) {
  root.querySelectorAll(".lncard").forEach(card => { if (_ln.busy[card.dataset.id]) lnReviewBusy(card.dataset.id); });
  root.querySelectorAll(".lncard:not(.done)").forEach(card => {
    card.onfocus = () => lnOpenNote(card);
    card.onclick = e => { if (!e.target.closest?.("button, a, summary, details")) lnOpenNote(card); };
  });
  const hush = card => { delete _ln.said[card.dataset.id]; card.querySelector(".lnsaid")?.remove(); };
  root.querySelectorAll(".lncard .lnnote").forEach(note => {
    note.oninput = () => {
      const card = note.closest(".lncard");
      if (!card) return;
      _ln.notes[card.dataset.id] = note.value;
      lnDraftsSave();
      hush(card);
    };
  });
  const onCard = (selector, run) => root.querySelectorAll(selector).forEach(button => button.onclick = e => {
    e.stopPropagation();
    const card = button.closest(".lncard"), it = card && lnFind(card.dataset.id);
    if (it) run(it, button, card);
  });
  onCard(".lnscope", (it, button) => { if (!button.disabled) lnSetScope(it, button.dataset.scope); });
  const actions = {"keep-both": lnKeepBoth, source: lnShowSource, approve: lnApprove, reject: lnReject, reopen: lnReopen, "save-note": lnSaveOwnerNote, "resume-intake": lnResumeIntake};
  onCard(".lncard [data-act]", (it, button, card) => { hush(card); actions[button.dataset.act]?.(it); });
}
// a refresh that fails keeps the cards already shown
async function lnRefetch() {
  const data = await lnFetch().catch(() => null);
  if (data && !data.error && lnActive()) lnPaintCols();
}
let lnReviewQueue = Promise.resolve();   // decisions share an index: they are sent one at a time
function lnReviewBusy(id) {
  const card = document.querySelector(`.lncard[data-id="${id}"]`);
  if (!card) return;
  card.setAttribute('aria-busy', 'true');
  card.querySelectorAll('button, textarea').forEach(el => { el.disabled = true; });
  let status = card.querySelector('.lnsaving');
  if (!status) {
    status = document.createElement('span');
    status.className = 'lnsaving';
    status.setAttribute('role', 'status');
    card.querySelector('.mkfoot')?.prepend(status);
  }
  status.textContent = 'Saving…';
}
// Sets state `st` on one card; `apply` updates it when the answer carries no item. Drafts stay until the change is confirmed.
async function lnSend(it, st, note, apply) {
  const {id} = it, project = lnWorkspace(), base = lnBase(), model = _ln;
  if (model.busy[id]) return;
  model.busy[id] = 1;
  delete model.said[id];
  lnReviewBusy(id);
  const previous = lnReviewQueue;
  let release;
  lnReviewQueue = new Promise(resolve => { release = resolve; });
  await previous;
  try {
    const request = {state: st, ...(note !== undefined ? {note} : {}), ...(it.revision ? {expected_revision: it.revision} : {}), idempotency_key: newRequestId()};
    let r, observed;
    try { r = await post(`${base}/${id}/state`, request); } catch (e) { r = {error: lnReason(e)}; }
    if (!r || r.error) {
      // the failure may have come after the commit: read the item, never resubmit
      try {
        const saved = await api(`${base}/${id}`);
        const item = observed = saved?.item || saved?.data?.item;
        if (item && (item.decision?.state || item.state) === st && (note === undefined || lnNote(item) === note)) r = {item};
      } catch (_) {}
    }
    if (lnWorkspace() !== project || _ln !== model) return;
    if (!r || r.error) {
      if (observed) Object.assign(lnFind(id) || it, observed);
      model.said[id] = `${observed ? 'This was not saved.' : 'It is not certain that this was saved.'} ${lnErr(r)}`;
      return;
    }
    delete model.notes[id];
    delete model.noteOpen[id];
    lnDraftsSave();
    if (!r.item) { apply(); return; }
    const current = lnFind(id) || it;
    Object.assign(current, r.item);
    if (st === "open" && lnNote(current)) { model.notes[id] = lnNote(current); lnDraftsSave(); }
    if (r.item.filing?.upload_id) {   // the card leaves the page, so say where it went
      model.items = model.items.filter(item => item.id !== id);
      say('Approved. It is being added to Context.', {at: $("#ctxview")});
    }
  } finally {
    delete model.busy[id];
    release();
    if (_ln === model && lnWorkspace() === project) lnPaintCols();
  }
}
function lnDecide(it, st, note) {
  return lnSend(it, st, note, () => {
    it.state = st;
    it.decision = {state: st, note, actor: "human:owner", created: new Date().toISOString()};
    delete it.reopened;
    delete _ln.notes[it.id];
    delete _ln.noteOpen[it.id];
    lnDraftsSave();
    lnPaintCols();
  });
}
function lnApprove(it) {
  if (lnOpenItem(it)) return lnDecide(it, "accepted", (_ln.notes[it.id] || "").trim());
}
function lnReject(it) {
  if (!lnOpenItem(it)) return;
  const note = (_ln.notes[it.id] || "").trim();
  if (note) return lnDecide(it, "rejected", note);
  lnTell(it.id, "Write why, then press Reject again.");
  const card = document.querySelector(`.lncard[data-id="${it.id}"]`);
  if (card) lnOpenNote(card);
}
// Revert: the old note becomes the draft again
function lnReopen(it) {
  if (!lnCanRevert(it)) return;
  return lnSend(it, "open", undefined, () => {
    const note = lnNote(it);
    it.reopened = {state: "open", note, created: new Date().toISOString()};
    delete it.state;
    delete it.decision;
    if (note && !_ln.notes[it.id]) { _ln.notes[it.id] = note; lnDraftsSave(); }
    lnPaintCols();
  });
}
function lnSaveOwnerNote(it) {
  const note = _ln.notes[it.id] ?? lnNote(it);
  return lnSend(it, it.decision?.state || it.state, note, () => {
    it.decision = {...it.decision, note};
    delete _ln.notes[it.id];
    lnDraftsSave();
  });
}
async function lnResumeIntake(it) {
  const project = lnWorkspace(), base = lnBase(), model = _ln;
  if (model.busy[it.id]) return;
  model.busy[it.id] = 1;
  delete model.said[it.id];
  lnReviewBusy(it.id);
  let r;
  try { r = await post(`${base}/${it.id}/intake/retry`, {}); } catch (e) { r = {error: lnReason(e)}; }
  delete model.busy[it.id];
  if (lnWorkspace() !== project || _ln !== model) return;
  if (!r || r.error) lnTell(it.id, `Could not add this to Context. ${lnErr(r)}`);
  else {
    delete _ln.notes[it.id];
    lnDraftsSave();
    lnPaintCols();
    say("It is being added to Context.", {at: $("#ctxview")});
  }
  return lnRefetch();
}
// the scope picker saves on click
async function lnSetScope(it, scope) {
  if (!scope || it.scope === scope || _ln.busy[it.id]) return;
  const model = _ln, workspace = lnWorkspace(), base = lnBase(), previous = it.scope;
  model.busy[it.id] = 1;
  delete model.said[it.id];
  it.scope = scope;
  lnPaintCols();
  let r;
  try { r = await post(`${base}/${it.id}/edit`, {scope}); } catch (e) { r = {error: lnReason(e)}; }
  delete model.busy[it.id];
  if (_ln !== model || workspace !== lnWorkspace()) return;
  if (!r || r.error) {
    it.scope = previous;
    lnTell(it.id, `Where it counts did not change. ${lnErr(r)}`);
    return lnRefetch();
  }
  if (r.item) Object.assign(it, r.item);
  else await lnRefetch();
  lnPaintCols();
}

async function lnShowSource(it) {
  const workspace = lnWorkspace(), {id} = it;
  const read = learning => api(`${lnBase()}/${encodeURIComponent(learning)}`);
  let result;
  try { result = await read(id); }
  catch (error) { if (workspace === lnWorkspace()) lnTell(id, `Could not open the source. ${lnReason(error)}`); return; }
  if (workspace !== lnWorkspace()) return;
  const data = result?.data || result;
  if (!data?.cores) { lnTell(id, 'Could not open the source.'); return; }
  const cores = Object.values(data.cores);
  modal({title: 'Where this came from', width: 850, onOpen: el => {
    const body = el.querySelector('.mbody');
    body.append(...cores.map(core => elt('pre', 'lnsourcetext', core.markdown || '')));
    if (!cores.length) body.append(elt('p', '', 'The saved source is no longer there. The quotation on the card is what was kept.'));
    for (const other of (data.item?.contradicts || []).slice(0, 10)) {
      const line = elt('p', '', 'Loading a learning that may conflict…');
      body.append(line);
      read(other).then(answer => {
        const item = answer?.data?.item || answer?.item;
        line.textContent = item ? `May conflict with (${lnStateLabel(item.state).toLowerCase()}): ${item.text}` : 'A learning that may conflict is not available.';
      }).catch(() => { line.textContent = 'A learning that may conflict could not be loaded.'; });
    }
  }});
}
