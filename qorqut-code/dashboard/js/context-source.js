// A scope is {kind: 'project', id: slug} or {kind: 'root'}.
let srcMountGeneration = 0;
const SRC_PAGE_CHARS = 6000, SRC_LIST_LIMIT = 30, SRC_REFRESH_MS = 20000, SRC_REFRESH_MAX = 30;
const SRC_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const SRC_COPY = {loadFailed: "Couldn't load this.", saveFailed: "Couldn't save. Try again", changed: 'Changed since you opened it.', unconfirmed: "Couldn't confirm. Try again"};
const srcOpPath = (scope, tail) => `${scope.kind === 'root' ? '/root' : `/project/${encodeURIComponent(scope.id)}`}/${tail}`;
// Only the raw-document reads name their owning library; no other operation takes `scope`.
const srcRead = (scope, op, args) => pageReadPost(srcOpPath(scope, `operations/${op}`),
  ['context_get', 'context_list', 'context_search'].includes(op) ? {scope: scope.kind === 'root' ? 'shared' : 'project', ...args} : args).then(coreData);

// A completion that is pending, missing or conflicting is never labelled as complete.
function srcFilingLabel(filing) {
  const row = (key, label, tone) => ({key, label, tone});
  const state = typeof filing?.state === 'string' ? filing.state : '';
  const plain = {unfiled: ['Not added', 'idle'], queued: ['Waiting', 'run'], processing: ['Processing', 'run'], blocked: ["Couldn't process", 'bad'],
    discard_requested: ['Cancelling', 'warn'], discarded: ['Cancelled', 'bad']};
  if (plain[state]) return row(state, plain[state][0], plain[state][1]);
  if (state === 'published') {
    const done = filing.completion_state;
    if (done === 'conflict') return row('completion_conflict', 'Needs attention', 'bad');
    if (done === 'applied') return filing.operation === 'remove' ? row('withdrawn', 'Removed', 'ok') : row('filed', 'Added to Context', 'ok');
    if (done === 'pending' || done == null) return row('completion_pending', 'Finishing', 'run');
  }
  return row('unavailable', 'Unavailable', 'warn');
}
const srcActive = filing => ['queued', 'processing', 'discard_requested'].includes(filing?.state) || srcFilingLabel(filing).key === 'completion_pending';
function srcFilingChip(filing) {
  const {key, label, tone} = srcFilingLabel(filing);
  return `<span class="cnt src-state is-${esc(tone)}" data-src-state="${esc(key)}">${esc(label)}</span>`;
}
function srcFilingLine(filing, {changed = false} = {}) {
  const {key, label} = srcFilingLabel(filing);
  return `<span class="ntfilingstatus" data-src-line="${esc(key)}">${esc(label)}${changed ? ' · Changes not submitted' : ''}</span>`;
}

const srcAttempts = new Map();   // action id -> the one request that an uncertain outcome may repeat
const srcBusy = new Set();
const srcUncertain = error => !error.code || error.code === 'invalid_response' || error.httpStatus >= 500;
// inspect() resolves to {args, options} or {suppress: message}; it runs once per decision.
async function srcAct({scope, op, target, inspect, report, refresh, live, success}) {
  const id = `${scope.kind === 'root' ? 'root' : `project:${scope.id}`}|${op}|${target}`;
  if (srcBusy.has(id)) return;
  srcBusy.add(id);
  const tell = (text, tone) => { if (live()) report(text, tone); };
  try {
    let attempt = srcAttempts.get(id);
    if (!attempt) {
      let basis;
      try { basis = await inspect(); } catch (_) { return tell(SRC_COPY.unconfirmed, 'bad'); }
      if (!live()) return;
      if (basis.suppress) { report(basis.suppress, 'warn'); await refresh(); return; }
      srcAttempts.set(id, attempt = {args: basis.args, options: basis.options, key: newRequestId()});
    }
    tell('Sending…', 'info');
    try {
      const result = await post(srcOpPath(scope, `operations/${op}`), {...attempt.args, ...attempt.options, idempotency_key: attempt.key});
      if (result?.status === 'signoff_required') throw Object.assign(new Error('This change is awaiting signoff.'), {code: 'signoff_required'});
      coreData(result);
    } catch (error) {
      if (srcUncertain(error)) return tell(SRC_COPY.unconfirmed, 'warn');
      srcAttempts.delete(id);
      const stale = /conflict|stale|revision|precondition|state_changed/i.test(String(error.code || ''));
      tell(stale ? SRC_COPY.changed : error.code === 'signoff_required' ? error.message : SRC_COPY.saveFailed, stale ? 'warn' : 'bad');
      if (stale) await refresh();
      return;
    }
    srcAttempts.delete(id);
    if (live()) { report(success, 'ok'); await refresh(); }
  } finally {
    srcBusy.delete(id);
    if (live()) await refresh(true);
  }
}
// Binds a decision to the revision the owner was shown: any other current revision sends nothing.
const srcRevisionInspect = (scope, docId, shown) => async () => {
  if (!Number.isSafeInteger(shown)) return {suppress: SRC_COPY.changed};
  const current = (await srcRead(scope, 'context_get', {document_id: docId, max_chars: 100})).document?.filing?.document_revision;
  if (!Number.isSafeInteger(current)) throw new Error('The current document revision was not returned.');
  return current !== shown ? {suppress: SRC_COPY.changed} : {args: {upload_id: docId}, options: {expected_revision: shown}};
};

// opts: {live(), crumbs: html, wireCrumbs(host), openObject(ref)}
function srcMountSource(host, scope, docId, opts = {}) {
  const generation = ++srcMountGeneration;
  const alive = () => generation === srcMountGeneration && host.isConnected && (!opts.live || opts.live());
  if (!SRC_ID_RE.test(docId || '')) {
    host.innerHTML = `${opts.crumbs || ''}<div class="empty pad" role="alert">Unavailable</div>`;
    opts.wireCrumbs?.(host);
    return;
  }
  host.innerHTML = `${opts.crumbs || ''}<div class="src-view" data-src-view="${esc(docId)}"><h2 class="src-title">Loading…</h2><div class="chips" data-src-meta></div>
    <section class="src-section" data-src-section="filing"></section>
    <section class="src-section" data-src-section="body"></section></div>`;
  opts.wireCrumbs?.(host);
  const q = name => host.querySelector(`[data-src-section="${name}"]`);
  const title = host.querySelector('.src-title');
  const state = {doc: null, parts: [], expected: 0, restart: false, cursor: null, loading: false, bodyError: '', refreshes: 0, timer: null, message: null};
  const report = (text, tone = 'info') => {
    state.message = {text, tone};
    const el = q('filing')?.querySelector('[data-src-message]');
    if (el) { el.textContent = text; el.dataset.tone = tone; }
  };
  const setName = name => {
    title.textContent = name;
    const crumb = host.querySelector('.crumbs .cur');
    if (crumb) crumb.textContent = name;
  };
  const paintMeta = doc => {
    const chip = (label, value) => value ? `<span class="chip">${label ? `<b>${esc(label)}</b>` : ''}${esc(value)}</span>` : '';
    const names = Array.isArray(doc.participants) ? doc.participants.map(person => person?.name).filter(Boolean).join(', ') : '';
    host.querySelector('[data-src-meta]').innerHTML = [chip('with', names), chip('on', doc.occurred_on), ...(Array.isArray(doc.tags) ? doc.tags.map(tag => chip('', tag)) : [])].join('');
  };
  const paintFiling = () => {
    const doc = state.doc;
    if (!doc) return;
    const {filing} = doc, section = q('filing');
    const off = [...srcBusy].some(id => id.endsWith(`|${docId}`)) ? 'disabled' : '';
    const filed = filing?.status === 'processed' && filing.operation !== 'remove' && filing.completion_state === 'applied';
    const button = (attrs, label) => `<button type="button" class="btn-line btn-sm" ${attrs}>${label}</button>`;
    section.innerHTML = `<div class="src-filing" data-src-filing>${srcFilingChip(filing)}</div>
      <div class="src-actions" data-src-actions>
        ${filing?.retryable === true ? button(`data-src-retry ${off}`, filing.state === 'unfiled' ? 'Add to Context' : 'Try again') : ''}
        ${filed ? button(`data-src-retract ${off}`, 'Remove from Context') : ''}
        ${button('data-src-refresh', 'Refresh')}
        ${doc.canonical_ref && opts.openObject ? button(`data-src-object="${esc(doc.canonical_ref)}"`, 'Open in Context') : ''}
      </div>
      <p class="src-note" data-src-message role="status" data-tone="${esc(state.message?.tone || '')}">${esc(state.message?.text || '')}</p>`;
    const on = (name, run) => { const el = section.querySelector(`[data-src-${name}]`); if (el) el.onclick = () => run(el); };
    const send = (op, success, shown) => srcAct({scope, op, target: docId, live: alive, report, refresh: refreshStatus, success,
      inspect: srcRevisionInspect(scope, docId, shown)});
    on('retry', () => send('context_retry', 'Requested.', filing.document_revision));
    on('retract', retract => {
      const shown = filing.document_revision;
      retract.hidden = true;
      const confirm = document.createElement('span');
      confirm.className = 'src-confirm';
      confirm.innerHTML = `Remove this from Context? ${button('data-src-retract-confirm', 'Remove')} ${button('data-src-retract-cancel', 'Cancel')}`;
      retract.after(confirm);
      const close = () => { confirm.remove(); retract.hidden = false; };
      confirm.querySelector('[data-src-retract-cancel]').onclick = close;
      confirm.querySelector('[data-src-retract-confirm]').onclick = () => { close(); send('context_retract', 'Removal requested.', shown); };
    });
    on('refresh', () => refreshStatus());
    on('object', el => opts.openObject(el.dataset.srcObject));
  };
  // Updates the body in place, so that unchanged or appended text keeps its node (selection, scroll).
  const paintBody = () => {
    const el = q('body');
    if (!el) return;
    if (!state.doc) {
      el.innerHTML = state.bodyError ? `<p class="bad" role="alert" data-src-body-error>${esc(state.bodyError)}</p><button type="button" class="btn-line btn-sm" data-src-reload ${state.loading ? 'disabled' : ''}>Try again</button>` : '';
      const reload = el.querySelector('[data-src-reload]');
      if (reload) reload.onclick = () => loadBody({first: true}).then(() => { if (alive() && state.doc) scheduleRefresh(); });
      return;
    }
    let pre = el.querySelector('[data-src-body]');
    if (!pre) { el.innerHTML = '<pre class="src-body" data-src-body></pre>'; pre = el.firstChild; }
    const text = state.parts.join(''), shown = pre.textContent;
    if (shown !== text) {
      if (shown && text.startsWith(shown) && pre.firstChild) pre.firstChild.appendData(text.slice(shown.length));
      else pre.textContent = text;
    }
    let error = el.querySelector('[data-src-body-error]');
    if (!state.bodyError) error?.remove();
    else {
      if (!error) {
        error = document.createElement('p');
        error.className = 'bad';
        error.setAttribute('role', 'alert');
        error.dataset.srcBodyError = '';
        pre.after(error);
      }
      if (error.textContent !== state.bodyError) error.textContent = state.bodyError;
    }
    const attr = state.restart ? 'data-src-restart' : 'data-src-more', wanted = state.cursor || state.restart;
    let button = el.querySelector('[data-src-more],[data-src-restart]');
    if (button && (!wanted || !button.hasAttribute(attr))) { button.remove(); button = null; }
    if (!wanted) return;
    if (!button) {
      button = document.createElement('button');
      button.type = 'button';
      button.className = 'btn-line btn-sm';
      button.setAttribute(attr, '');
      el.append(button);
    }
    button.disabled = state.loading;
    const label = state.restart ? 'Refresh' : state.bodyError ? 'Try again' : 'Load more';
    if (button.textContent !== label) button.textContent = label;
    const restart = state.restart;
    button.onclick = () => loadBody({restart});
  };
  // A page must belong to this document and continue exactly at `offset`.
  const checkPage = (data, offset) => {
    const doc = data.document || {}, next = data.next_cursor;
    if (doc.id !== docId) throw new Error('The page belongs to a different document and was refused.');
    if (typeof doc.body !== 'string' || !Number.isSafeInteger(doc.character_offset) || doc.character_offset < 0 || typeof data.complete !== 'boolean'
      || !(next === null || (typeof next === 'string' && next !== '')) || data.complete !== (next === null) || (next !== null && doc.body === '')) throw new Error('The page is malformed and was refused.');
    if (doc.character_offset !== offset) throw new Error('The page does not continue the text already shown and was refused.');
    return {doc, next};
  };
  const dropDocument = () => {
    clearTimeout(state.timer);
    Object.assign(state, {doc: null, parts: [], expected: 0, cursor: null, restart: false, bodyError: SRC_COPY.loadFailed});
    setName('Unavailable');
    paintMeta({});
    q('filing').innerHTML = '';
  };
  // One page at a time. `restart` re-reads the first page and keeps the shown body until a valid answer arrives.
  const loadBody = async ({first, restart} = {}) => {
    if (state.loading || (restart && !state.doc)) return;
    state.loading = true;
    state.bodyError = '';
    if (!first) paintBody();
    const cursor = restart ? null : state.cursor, offset = restart ? 0 : state.expected;
    try {
      const data = await srcRead(scope, 'context_get', {document_id: docId, max_chars: SRC_PAGE_CHARS, ...(cursor ? {cursor} : {})});
      if (!alive()) return;
      const {doc, next} = checkPage(data, offset);
      const meta = value => JSON.stringify({...value, body: 0});
      const renamed = !cursor && (!restart || meta(state.doc) !== meta(doc));
      if (!cursor) Object.assign(state, {doc: {...doc}, parts: []});
      if (restart) state.restart = false;   // a reload after a refused first read keeps offering Refresh
      state.parts.push(doc.body);
      state.expected = offset + [...doc.body].length;
      state.cursor = next;
      if (renamed) { setName(doc.title || 'Untitled source'); paintMeta(doc); }
    } catch (error) {
      if (!alive()) return;
      if (state.doc && (accessLost(error) || sourceGone(error))) dropDocument();
      else {
        // a refused cursor means the body changed: offer a restart instead of appending
        const changed = !srcUncertain(error);
        if (!restart) state.restart = changed;
        state.bodyError = changed ? SRC_COPY.changed : SRC_COPY.loadFailed;
      }
    } finally {
      if (!restart || alive()) state.loading = false;
      if (alive()) {
        paintBody();
        if (state.doc && !cursor) { paintFiling(); if (restart) scheduleRefresh(); }
      }
    }
  };
  // Re-reads the filing status only; `quiet === true` just repaints.
  async function refreshStatus(quiet) {
    if (!alive() || !state.doc) return;
    if (quiet !== true) {
      try {
        const doc = (await srcRead(scope, 'context_get', {document_id: docId, max_chars: 100})).document;
        if (!alive()) return;
        if (doc?.id === docId) state.doc = {...state.doc, filing: doc.filing, revision: doc.revision, canonical_ref: doc.canonical_ref ?? state.doc.canonical_ref};
      } catch (_) { if (alive()) report(SRC_COPY.loadFailed, 'bad'); }
    }
    paintFiling();
    if (quiet !== true) scheduleRefresh();
  }
  const scheduleRefresh = () => {
    clearTimeout(state.timer);
    if (!alive() || !srcActive(state.doc?.filing) || state.refreshes >= SRC_REFRESH_MAX) return;
    state.timer = setTimeout(() => { state.refreshes++; refreshStatus(); }, SRC_REFRESH_MS);
  };
  const unsubscribe = typeof onChange === 'function' ? onChange(['context_queue', 'documents'], scope.kind === 'root' ? null : changeScope(scope.id),
    () => { if (alive()) refreshStatus(); else unsubscribe?.(); }) : null;
  loadBody({first: true}).then(() => {
    if (!alive()) return;
    if (state.doc) scheduleRefresh();
    else { setName('Unavailable'); q('filing').innerHTML = ''; }
  });
  return {destroy() { if (generation === srcMountGeneration) srcMountGeneration++; clearTimeout(state.timer); unsubscribe?.(); }};
}

// kinds: [{kind, label}], each paged with its own cursor.
function srcMountList(host, scope, kinds, opts = {}) {
  const generation = ++srcMountGeneration;
  const alive = () => generation === srcMountGeneration && host.isConnected && (!opts.live || opts.live());
  const sections = kinds.map(kind => ({...kind, items: [], cursor: null, loading: false, error: '', loaded: false}));
  host.innerHTML = sections.map(s => `<div class="sec" data-src-list="${esc(s.kind)}"><div class="sh">${esc(s.label)}</div><div class="cards" data-src-items></div><p class="src-note" data-src-status role="status"></p><button type="button" class="btn-line btn-sm" data-src-more hidden>Load more</button></div>`).join('');
  const card = item => `<div class="card u d" tabindex="0" role="link" data-src-open="${esc(item.id)}"><div class="ct"><span class="tt">${esc(item.title || 'Untitled source')}</span>${item.filing || /^context_(upload|dump)$/.test(item.kind) ? srcFilingChip(item.filing) : ''}</div><div class="cb">${esc(item.summary || '')}</div></div>`;
  const paint = s => {
    const el = host.querySelector(`[data-src-list="${s.kind}"]`);
    if (!el) return;
    el.querySelector('[data-src-items]').innerHTML = s.items.map(card).join('');
    el.querySelectorAll('[data-src-open]').forEach(row => {
      const go = () => opts.open?.(row.dataset.srcOpen);
      row.onclick = go;
      row.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); } };
    });
    const status = el.querySelector('[data-src-status]'), more = el.querySelector('[data-src-more]');
    status.textContent = s.error || (s.loading ? 'Loading…' : s.loaded && !s.items.length ? 'None.' : '');
    status.classList.toggle('bad', !!s.error);
    more.hidden = !(s.cursor || s.error);
    more.disabled = s.loading;
    more.textContent = s.error ? 'Try again' : 'Load more';
    more.onclick = () => load(s);
  };
  const load = async s => {
    if (s.loading) return;
    s.loading = true;
    s.error = '';
    paint(s);
    try {
      const data = await srcRead(scope, 'context_list', {kind: s.kind, limit: SRC_LIST_LIMIT, ...(s.cursor ? {cursor: s.cursor} : {})});
      if (!alive()) return;
      const known = new Set(s.items.map(item => item.id));
      s.items.push(...(data.items || []).filter(item => !known.has(item.id)));
      s.cursor = data.next_cursor || null;
      s.loaded = true;
    } catch (_) { if (alive()) s.error = SRC_COPY.loadFailed; }
    finally { if (alive()) { s.loading = false; paint(s); } }
  };
  for (const s of sections) { paint(s); load(s); }
  return {destroy() { if (generation === srcMountGeneration) srcMountGeneration++; }};
}

const SRC_QUEUE_FIELDS = ['queued', 'processing', 'blocked', 'discard_requested', 'publication_pending_completion', 'completion_conflict'];
const srcQueueValid = queue => !!queue && typeof queue === 'object' && SRC_QUEUE_FIELDS.every(key => Number.isSafeInteger(queue[key]) && queue[key] >= 0);
const srcQueueHtml = queue => {
  const line = (tone, text) => `<span class="${esc(tone)}" data-src-queue>${esc(text)}</span>`;
  if (!srcQueueValid(queue) || queue.blocked || queue.completion_conflict || queue.queue_blocked) return line('bad', 'Context needs attention');
  return queue.queued || queue.processing || queue.discard_requested || queue.publication_pending_completion ? line('run', 'Updating Context') : '';
};
const srcReadProcesses = scope => pageRead(srcOpPath(scope, 'context?view=processes'));
