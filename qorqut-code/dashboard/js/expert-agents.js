// Expert agents: the owner's own sessions, each with a work folder, in a tab beside Ordubashy's chat. The nav is drawn
// with the Journal's classes (css/notes.css) and the work folder with the Files tab's (css/agent-files.css); this tab's few
// rules of its own are in css/expert-agents.css. The chat on the left belongs to another file: a click on a row calls
// window.expertAgentsOpenChat?.(session), and leaving the tab calls window.expertAgentsCloseChat?.().
//
// The list is grouped by the class of a session, in the order `GET /sessions` gives its `groups`, then the group of
// everything without a loaded class. A group header folds and unfolds, shows how many sessions it holds and starts a new
// one of that class. A conversation Qorqbot found on disk that sits in no class folder may be dragged to another group.
const XA_ENDPOINT = '/root/expert-agents';
const XA_POLL_MS = 3000;               // GET /sessions again while the tab stays mounted
const XA_SELECTED_KEY = 'expert-agents:selected';
const XA_FOLDED_KEY = 'qorqut.expertAgents.folded';   // the folded groups, by class id ("" is the group of everything else)
const XA_CLICK_MS = 500;               // a second click on the same row within this starts its rename
// The two draggable dividers of the tab: the session list's width, and the work folder's tree width (that one is
// kept by the Explorer's own list/reader split). Each area keeps a minimum width while the other gives way.
const XA_NAV_W = 220, XA_NAV_MIN = 160, XA_WORK_MIN = 240, XA_NAV_KEY = 'qorqut.expertAgents.navWidth';
const XA_WORK_KEY = 'qorqut.expertAgents.workWidth';
const XA_ICO_MORE = '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>';

// The mounted tab, so the session's chat can ask for a fresh read of the rows once it has marked a reply seen.
let xaScreen = null;

T_VIEW_LABEL.expert_agents = 'Expert agents';
T_VIEW_ICON.expert_agents = aicon('zap', 'currentColor', 20);

// The session's state is the task ball's: the four states of its click cycle, and its picker without needs_input, which a
// task derives from its own input. The owner's state is never given to the model.
function xaStateLabel(state) { return T_LABEL[state] || state; }
function xaStateMenu() { return T_STATES.filter(state => state !== 'needs_input'); }

// One instant as a number, for an order: a transcript writes a shorter ISO form than the session store does.
function expertAgentsActiveAt(value) {
  const at = Date.parse(String(value ?? ''));
  return Number.isFinite(at) ? at : 0;
}
// The day a session was last active, in the three letters the owner reads: "15 Dec".
function expertAgentsShortDate(value) {
  const at = expertAgentsActiveAt(value);
  if (!at) return '';
  const date = new Date(at);
  try {
    return new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short',
      timeZone: typeof SJ_ZONE === 'string' ? SJ_ZONE : undefined }).format(date);
  } catch (_) { return date.toISOString().slice(0, 10); }
}
// The row as the nav draws it. It reads as the owner's name, else the client's own name for the conversation, else the
// first thing a person typed in it, else Untitled; its second line is the summary, or else the day it was last active,
// followed by where another client holds it now.
function expertAgentsRowModel(row) {
  const name = String(row?.display_name || row?.name || '').trim();
  const summary = String(row?.summary || '').replace(/\s+/g, ' ').trim();
  const elsewhere = row?.elsewhere && typeof row.elsewhere === 'object' && row.elsewhere.app
    ? { app: row.elsewhere.app === 'claude-app' ? 'claude-app' : 'terminal', busy: row.elsewhere.busy === true } : null;
  const away = elsewhere ? (elsewhere.app === 'claude-app' ? ' · open in Claude app' : ' · open in terminal') : '';
  const date = expertAgentsShortDate(row?.active_at);
  return {id: String(row?.id || ''), classId: String(row?.class || ''),
    groupId: row?.group === null || row?.group === undefined ? '' : String(row.group), name: name || 'Untitled', summary,
    second: (summary || date) + away, state: T_LABEL[row?.state] ? row.state : T_ORDER[0], unread: row?.unread === true,
    movable: row?.movable === true, elsewhere, folder: String(row?.folder || ''),
    activeAt: expertAgentsActiveAt(row?.active_at)};
}
// The list as the groups draw it: the loaded classes in their own order, then the group of everything else, and each
// group's rows newest active first. A class with no session keeps its header; the last group exists only when it holds one.
function expertAgentsGroupList(answer, sessions) {
  const declared = (Array.isArray(answer?.groups) ? answer.groups : [])
    .map(group => ({id: String(group?.id || ''), title: String(group?.title || group?.id || ''), other: false, rows: []}))
    .filter(group => group.id);
  const known = new Map(declared.map(group => [group.id, group]));
  const other = {id: '', title: 'Other', other: true, rows: []};
  for (const row of sessions || []) {
    const model = expertAgentsRowModel(row);
    (known.get(model.groupId) || other).rows.push(model);
  }
  for (const group of [...declared, other]) {
    group.rows.sort((a, b) => b.activeAt - a.activeAt || String(a.id).localeCompare(String(b.id)));
  }
  return [...declared, other].filter(group => !group.other || group.rows.length);
}
// The groups the owner has folded, by class id: a group stays folded when the tab is left and opened again.
function expertAgentsFolded() {
  try {
    const saved = JSON.parse((typeof localStorage === 'undefined' ? null : localStorage.getItem(XA_FOLDED_KEY)) || '[]');
    return new Set(Array.isArray(saved) ? saved.map(String) : []);
  } catch (_) { return new Set(); }
}
function expertAgentsSaveFolded(folded) {
  try {
    if (typeof localStorage !== 'undefined') localStorage.setItem(XA_FOLDED_KEY, JSON.stringify([...folded]));
  } catch (_) { /* The tab works without storage; the fold then lasts for this visit. */ }
}
// What each save sends: the state ball's value, the owner's name, a new chat's class with only the choices he made, and
// the class a found conversation is moved to (null puts it back among the ungrouped ones).
function expertAgentsStateBody(state) { return {state}; }
function expertAgentsNameBody(name) { return {name: String(name ?? '').trim()}; }
function expertAgentsGroupBody(group) { return {group: group === null || group === undefined || group === '' ? null : String(group)}; }
function expertAgentsCreateBody({classId, provider = '', name = ''} = {}) {
  const body = {class: String(classId || '')};
  if (provider) body.provider = String(provider);
  const chosen = String(name || '').trim();
  if (chosen) body.name = chosen;
  return body;
}
function expertAgentsBallNext(state) {
  const index = T_ORDER.indexOf(state);
  return index < 0 ? T_ORDER[0] : T_ORDER[(index + 1) % T_ORDER.length];
}

// The session list's divider: pointer drag, arrow keys, double-click (or Home/Escape) to reset, a width kept in
// localStorage, and a minimum for the list and for the work folder it leaves. The work folder's own tree/reader
// divider is the Explorer's (agentSplitMount), with the same behaviour and its own key.
function expertAgentsNavSplit(layout, side) {
  if (!layout || !side) return () => {};
  const handle = document.createElement('div');
  handle.className = 'xa-split';
  handle.setAttribute('role', 'separator');
  handle.setAttribute('aria-orientation', 'vertical');
  handle.setAttribute('aria-label', 'Resize session list');
  handle.tabIndex = 0;
  layout.appendChild(handle);
  let width = null;
  try { const saved = Number.parseFloat(localStorage.getItem(XA_NAV_KEY)); if (Number.isFinite(saved) && saved > 0) width = saved; } catch (_) { /* Works without storage. */ }
  const bounds = () => {
    const total = layout.clientWidth || 0, min = XA_NAV_MIN;
    return {min, max: Math.max(min, total - XA_WORK_MIN)};
  };
  const clamp = value => { const b = bounds(); return Math.min(b.max, Math.max(b.min, Math.round(value))); };
  const sync = () => {
    const b = bounds(), shown = clamp(width === null ? XA_NAV_W : width);
    layout.style.setProperty('--xa-nav-w', shown + 'px');
    handle.setAttribute('aria-valuemin', String(b.min));
    handle.setAttribute('aria-valuemax', String(b.max));
    handle.setAttribute('aria-valuenow', String(Math.round(side.getBoundingClientRect().width) || shown));
  };
  const save = () => { try { if (width === null) localStorage.removeItem(XA_NAV_KEY); else localStorage.setItem(XA_NAV_KEY, String(width)); } catch (_) { /* Works without storage. */ } };
  const set = value => { width = value === null ? null : clamp(value); sync(); save(); };
  let drag = null;
  handle.addEventListener('pointerdown', event => {
    if (event.button > 0) return;
    event.preventDefault();
    drag = {x: event.clientX, w: side.getBoundingClientRect().width};
    try { handle.setPointerCapture(event.pointerId); } catch (_) { /* Not every pointer can be captured. */ }
    handle.classList.add('dragging'); layout.classList.add('xa-resizing');
  });
  handle.addEventListener('pointermove', event => { if (drag) set(drag.w + event.clientX - drag.x); });
  const end = () => { drag = null; handle.classList.remove('dragging'); layout.classList.remove('xa-resizing'); };
  handle.addEventListener('pointerup', end); handle.addEventListener('pointercancel', end); handle.addEventListener('lostpointercapture', end);
  handle.addEventListener('dblclick', () => set(null));
  handle.addEventListener('keydown', event => {
    const now = side.getBoundingClientRect().width;
    if (event.key === 'ArrowLeft') set(now - 16);
    else if (event.key === 'ArrowRight') set(now + 16);
    else if (event.key === 'Home' || event.key === 'Escape') set(null);
    else return;
    event.preventDefault();
  });
  const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(sync) : null;
  if (observer) observer.observe(layout); else window.addEventListener('resize', sync);
  sync();
  return () => { observer?.disconnect(); window.removeEventListener('resize', sync); handle.remove(); };
}

function expertAgentsMount(p) {
  if (p.workspaceRole !== 'ordubashy') return;
  const host = $('#agpad-body', p.el);
  if (!host) return;
  host.classList.add('xagents-host');
  const s = {sessions: [], groups: [], selected: ls(XA_SELECTED_KEY) || '', loading: true, error: '', signature: '',
    polledAt: 0, generation: 0, shown: 0, restored: false, files: null, dead: false, renaming: null, lastClick: null, drag: null,
    pendingPaint: false};
  p.expertAgentsState = s;
  xaScreen = s;
  const folded = expertAgentsFolded();
  const shell = document.createElement('section');
  shell.className = 'xagents';
  shell.setAttribute('aria-label', 'Expert agents');
  shell.innerHTML = `<div class="nted">
    <div class="ntside xa-nav" id="xa-nav" aria-label="Expert sessions">
      <div class="ntsidectrl"><button id="xa-new" class="nticon ntnewpage xa-new" type="button" title="New chat" aria-label="New chat">${ICO_PLUS}</button></div>
      <div class="ntdivider"></div>
      <div class="ntlist" id="xa-list" aria-label="Expert sessions"></div>
      <p class="xa-note" id="xa-note" role="alert" hidden></p>
      <div class="ntfoot" id="xa-foot"></div>
    </div>
    <div class="nteditor xa-work" id="xa-work" tabindex="-1"></div>
  </div>`;
  host.replaceChildren(shell);
  // The session list's width is the one this tab keeps; the work folder's tree width belongs to its own split.
  s.navSplit = expertAgentsNavSplit(shell.querySelector('.nted'), shell.querySelector('.xa-nav'));
  const list = shell.querySelector('#xa-list'), foot = shell.querySelector('#xa-foot'), noteLine = shell.querySelector('#xa-note'), work = shell.querySelector('#xa-work');
  const live = () => !s.dead && shell.isConnected;
  const sessionById = id => s.sessions.find(row => String(row.id) === String(id)) || null;
  // What the last action on this list could not do, under the list. The next action clears it.
  function note(text) { noteLine.textContent = text || ''; noteLine.hidden = !text; }

  // ---- the nav
  const escapeAttribute = value => String(value ?? '').replace(/["\\]/g, '\\$&');
  function activeKey() {
    const active = document.activeElement;
    if (!active || !list.contains(active)) return '';
    if (active.classList.contains('xa-namein')) return 'rename';
    const ball = active.closest?.('[data-ball]');
    if (ball) return 'ball:' + ball.dataset.ball;
    const more = active.closest?.('[data-more]');
    if (more) return 'more:' + more.dataset.more;
    const open = active.closest?.('[data-open]');
    if (open) return 'open:' + open.dataset.open;
    const add = active.closest?.('[data-group-new]');
    if (add) return 'new:' + add.dataset.groupNew;
    const header = active.closest?.('[data-group]');
    return header ? 'group:' + header.dataset.group : '';
  }
  function restoreActive(key) {
    if (!key) return;
    if (key === 'rename') {
      const input = list.querySelector('.xa-namein');
      if (input) focusRename(input);
      return;
    }
    const [kind, value] = [key.slice(0, key.indexOf(':')), key.slice(key.indexOf(':') + 1)];
    const attribute = {ball: 'data-ball', more: 'data-more', open: 'data-open', new: 'data-group-new', group: 'data-group'}[kind];
    list.querySelector(`[${attribute}="${escapeAttribute(value)}"]`)?.focus({ preventScroll: true });
  }
  function focusRename(input) {
    input.focus({ preventScroll: true });
    try { input.setSelectionRange(s.renaming?.start ?? 0, s.renaming?.end ?? input.value.length); } catch (_) { /* A field without a selection is still usable. */ }
  }
  function rowHtml(model) {
    const chosen = model.id === s.selected, label = xaStateLabel(model.state);
    const renaming = s.renaming && s.renaming.id === model.id;
    const title = renaming
      ? `<input class="ntrttl-in xa-namein" type="text" aria-label="Session name" autocomplete="off" spellcheck="false" placeholder="${esc(model.name)}" value="${esc(s.renaming.value)}">`
      : `<span class="ntrttl">${esc(model.name)}</span>`;
    // Messages of this session's chat that did not go out (js/expert-chat.js).
    const unsent = window.expertAgentsUnsent?.(model.id) || 0;
    return `<div class="ntrow xa-row${chosen ? ' on' : ''}${model.movable ? ' xa-movable' : ''}" data-id="${esc(model.id)}" aria-current="${chosen}"${model.unread ? ' data-unread="true"' : ''}${model.movable ? ' draggable="true"' : ''}>
      <button class="ball ${esc(model.state)}" type="button" data-ball="${esc(model.id)}" title="Status: ${esc(label)}. Click to change it; right-click for all states." aria-label="Status: ${esc(label)}. Click to change it."><span class="core"></span></button>
      <span class="xa-text"${renaming ? '' : ` role="button" tabindex="0" data-open="${esc(model.id)}"${chosen ? ' aria-current="true"' : ''}`}>${title}<span class="xa-sum">${unsent ? `<b class="xa-unsent">${unsent} not sent</b>${model.second ? ' · ' : ''}` : ''}${esc(model.second)}</span></span>
      <button class="xa-more" type="button" data-more="${esc(model.id)}" title="Session menu" aria-label="Menu for ${esc(model.name)}" aria-haspopup="menu">${XA_ICO_MORE}</button>
    </div>`;
  }
  function groupHtml(group) {
    const open = !folded.has(group.id), unread = group.rows.some(row => row.unread);
    return `<div class="ntgroup xa-group" role="button" tabindex="0" data-group="${esc(group.id)}" aria-expanded="${open}"${!open && unread ? ' data-unread="true"' : ''}>
        <span class="xa-gchev${open ? ' open' : ''}">${agentFilesIcon('chevron')}</span>
        <span class="xa-gtitle">${esc(group.title)}</span>
        <span class="xa-gcount">${group.rows.length}</span>
        <button class="xa-gnew" type="button" data-group-new="${esc(group.id)}" title="New chat in ${esc(group.title)}" aria-label="New chat in ${esc(group.title)}">${ICO_PLUS}</button>
      </div>` + (open ? group.rows.map(rowHtml).join('') : '');
  }
  function paintNav() {
    const active = activeKey(), scroll = list.scrollTop;
    if (s.error) list.replaceChildren(stateBlock('failed', s.error, {run: () => void load()}));
    else if (s.loading) list.innerHTML = '<div class="ntfaint ntfaint-pad">Loading sessions…</div>';
    else {
      const groups = expertAgentsGroupList({ groups: s.groups }, s.sessions);
      list.innerHTML = groups.length ? groups.map(groupHtml).join('')
        : '<div class="ntfaint ntfaint-pad">No sessions yet.</div>';
    }
    foot.textContent = s.loading || s.error ? '' : `${s.sessions.length} ${s.sessions.length === 1 ? 'session' : 'sessions'}`;
    list.scrollTop = scroll;
    wireRename();
    restoreActive(active);
  }
  // The field an in-place rename is typed in is drawn from the rename state, so a save or a repaint never destroys what is
  // being typed: the same field comes back with the text, the caret and the focus it had.
  function wireRename() {
    const input = list.querySelector('.xa-namein');
    if (!input) return;
    input.oninput = () => {
      if (!s.renaming) return;
      s.renaming.value = input.value;
      s.renaming.start = input.selectionStart ?? 0;
      s.renaming.end = input.selectionEnd ?? 0;
    };
    input.onkeydown = event => {
      if (event.key === 'Enter') { event.preventDefault(); event.stopPropagation(); void finishRename(true); }
      else if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); void finishRename(false); }
    };
    input.onblur = () => {
      // A repaint takes this field out of the document; the same field comes back with the caret from the rename state,
      // so that blur is not the owner leaving it. Only a still-connected field saves.
      const id = s.renaming?.id;
      queueMicrotask(() => {
        if (!input.isConnected) {
          const again = list.querySelector('.xa-namein');
          if (again && s.renaming) focusRename(again);
          return;
        }
        if (!s.renaming || s.renaming.id !== id) return;
        void finishRename(true);                          // leaving the field saves, as leaving it always has
      });
    };
    input.onclick = event => event.stopPropagation();
  }
  function startRename(id) {
    const row = sessionById(id);
    if (!row) return;
    const value = String(row.name || '');
    s.renaming = {id: String(id), value, start: 0, end: value.length};
    paintNav();
    const input = list.querySelector('.xa-namein');
    if (input) focusRename(input);                     // the field starts focused, with the whole name selected
  }
  async function finishRename(save) {
    const state = s.renaming, row = state && sessionById(state.id);
    if (!state) return;
    const input = list.querySelector('.xa-namein');
    const value = String(input ? input.value : state.value ?? '').trim();
    s.renaming = null;
    note('');
    paintNav();
    if (!save || !row || value === String(row.name || '').trim()) return;
    try {
      const answer = coreData(await post(`${XA_ENDPOINT}/sessions/${encodeURIComponent(state.id)}`, expertAgentsNameBody(value)));
      if (!live()) return;
      const current = sessionById(state.id);
      if (current && answer) { current.name = String(answer.name ?? value); current.display_name = answer.display_name || current.display_name; }
      s.signature = '';
      paintNav();
      paintWork();
    } catch (error) {
      if (!live()) return;
      note(uiFailure(error));
      if (s.renaming || !sessionById(state.id)) return;
      // The field comes back with the typed name. It takes the focus only when the owner has not gone on elsewhere.
      s.renaming = {id: state.id, value, start: value.length, end: value.length};
      const free = !document.activeElement || document.activeElement === document.body || list.contains(document.activeElement);
      paintNav();
      const field = free && list.querySelector('.xa-namein');
      if (field) focusRename(field);
    }
  }
  function toggleFold(id) {
    const key = String(id ?? '');
    if (folded.has(key)) folded.delete(key); else folded.add(key);
    expertAgentsSaveFolded(folded);
    paintNav();
  }
  async function load() {
    const generation = ++s.generation;
    s.polledAt = Date.now();
    let data;
    try {
      data = coreData(await api(`${XA_ENDPOINT}/sessions`));
    } catch (error) {
      if (!live() || generation < s.shown) return;
      s.loading = false;
      s.error = uiFailure(error, { load: true });
      paintNav();
      paintWork();
      return;
    }
    if (!live() || generation < s.shown) return;       // an answer slower than the poll still counts, unless a newer one came
    s.shown = generation;
    const sessions = Array.isArray(data.sessions) ? data.sessions : [];
    const groups = Array.isArray(data.groups) ? data.groups : [];
    const signature = JSON.stringify([sessions, groups]);
    const failed = !!s.error;
    s.loading = false;
    s.error = '';
    if (signature === s.signature && !failed) return;  // the same answer as last time: nothing is repainted
    s.signature = signature;
    s.sessions = sessions;
    s.groups = groups;
    if (s.selected && !sessionById(s.selected)) { s.selected = ''; ls(XA_SELECTED_KEY, ''); }
    // A drag is never cut short by an answer: the rows it moves are painted when it ends.
    if (s.drag) { s.pendingPaint = true; return; }
    paintNav();
    restoreOpen();
    paintWork();
  }
  // The session this tab showed last opens again when the owner returns to it.
  function restoreOpen() {
    if (s.restored) return;
    s.restored = true;
    const session = s.selected && sessionById(s.selected);
    if (session) openChat(session);
  }
  function openChat(session) { window.expertAgentsOpenChat?.(session); }
  function select(id) {
    const session = sessionById(id);
    if (!session) return;
    s.selected = session.id;
    ls(XA_SELECTED_KEY, session.id);
    note('');
    paintNav();
    paintWork();
    openChat(session);
    // On a phone the chat is the other side of the Chat/Work switch; Back returns to this list.
    p.el.closest('.global-agents')?.phoneOpenChat?.();
  }
  async function setState(id, state) {
    const before = sessionById(id)?.state;
    if (before === undefined || before === state) return;
    const paint = value => { const row = sessionById(id); if (row) row.state = value; paintNav(); };
    note('');
    paint(state);
    try {
      const answer = coreData(await post(`${XA_ENDPOINT}/sessions/${encodeURIComponent(id)}`, expertAgentsStateBody(state)));
      if (!live()) return;
      paint(answer?.state || state);
    } catch (error) {
      if (!live()) return;
      paint(before);
      note(uiFailure(error));
    }
  }
  function stateMenu(ball, session) {
    const model = expertAgentsRowModel(session);
    dropdown(ball, xaStateMenu().map(state => ({ value: state, label: xaStateLabel(state) })),
      value => setState(model.id, value), model.state);
  }
  // The classes this conversation may be moved to, as the row's menu names them: the way to a group without dragging.
  function moveItems(model) {
    if (!model.movable) return [];
    const offered = [...s.groups.map(group => ({group: String(group.id), title: String(group.title || group.id)})),
      {group: '', title: 'Other'}];
    return offered.filter(option => option.group !== model.groupId).map(option => ({
      label: 'Move to ' + option.title, icon: agentFilesIcon('folder'),
      onClick: () => void moveTo(model.id, option.group)}));
  }
  async function moveTo(id, group) {
    const row = sessionById(id);
    if (!row || String(row.group ?? '') === String(group ?? '')) return;
    note('');
    try {
      const answer = coreData(await post(`${XA_ENDPOINT}/sessions/${encodeURIComponent(id)}`, expertAgentsGroupBody(group)));
      if (!live()) return;
      const current = sessionById(id);
      if (current) { current.group = answer?.group ?? null; current.movable = answer?.movable === true; }
      s.signature = '';                                // the next answer paints the list again, moved
      paintNav();
      paintWork();
    } catch (error) {
      if (live()) note(uiFailure(error));
    }
  }
  // What the "…" button and a right-click on the row offer.
  function rowItems(session) {
    const model = expertAgentsRowModel(session);
    return [
      { label: 'Rename', icon: ICO_PENCIL, onClick: () => startRename(model.id) },
      ...moveItems(model),
      { label: 'Archive', icon: aicon('archive', 'currentColor', 16), onClick: () => archiveFlow(session) },
    ];
  }
  // Opened with the keyboard, the menu takes the focus: the arrows walk it, and Escape gives the focus back to the row.
  function rowMenu(session, button, keyboard) {
    const box = button.getBoundingClientRect(), menu = ctxMenu(box.left, box.bottom + 4, rowItems(session));
    if (!keyboard || !menu) return;
    const items = [...menu.querySelectorAll('button')];
    items[0]?.focus();
    menu.addEventListener('keydown', event => {
      const at = items.indexOf(document.activeElement);
      if (event.key === 'ArrowDown') items[(at + 1) % items.length].focus();
      else if (event.key === 'ArrowUp') items[(at - 1 + items.length) % items.length].focus();
      else return;
      event.preventDefault();
    });
    // The menu closes itself on Escape, in the capture phase, so its own listeners no longer hear the key.
    document.addEventListener('keydown', function back(event) {
      if (event.key === 'Escape') setTimeout(() => restoreActive('more:' + session.id));
      if (event.key === 'Escape' || !menu.isConnected) document.removeEventListener('keydown', back, true);
    }, true);
  }
  // A dialog stays open until its request is answered: its button says what runs, and a refusal stands inside it, so
  // nothing typed is lost. Answers null when the request failed; `seen` says whether the dialog was still open.
  async function fromDialog(close, el, running, send) {
    const button = el.querySelector('.mfoot .primary'), line = el.querySelector('.xa-error'), words = button.textContent;
    button.disabled = true; button.textContent = running; line.hidden = true;
    try {
      const answer = coreData(await send()), seen = el.isConnected;
      close();
      return {answer, seen};
    } catch (error) {
      if (el.isConnected) { line.textContent = uiFailure(error); line.hidden = false; button.disabled = false; button.textContent = words; }
      else if (live()) note(uiFailure(error));
      return null;
    }
  }
  const XA_ERROR_LINE = '<p class="xa-error" role="alert" hidden></p>';
  function archiveFlow(session) {
    const model = expertAgentsRowModel(session);
    modal({
      title: 'Archive session?',
      body: `<p>Archive “${esc(model.name)}”? It leaves this list, and no screen here lists archived sessions or brings them back. Its work folder stays where it is.</p>${XA_ERROR_LINE}`,
      actions: [
        { label: 'Cancel', onClick: close => close() },
        { label: 'Archive', primary: true, onClick: async (close, el) => {
          const done = await fromDialog(close, el, 'Archiving…', () => post(`${XA_ENDPOINT}/sessions/${encodeURIComponent(model.id)}/archive`, {}));
          if (!done || !live()) return;
          note('');
          s.sessions = s.sessions.filter(row => String(row.id) !== model.id);
          if (s.selected === model.id) {
            s.selected = '';
            ls(XA_SELECTED_KEY, '');
            window.expertAgentsCloseChat?.();
          }
          paintNav();
          paintWork();
        } },
      ],
    });
  }
  async function newChat(preferred = '') {
    note('');
    let classes;
    try { classes = coreData(await api(`${XA_ENDPOINT}/classes`)); }
    catch (error) { if (live()) note(uiFailure(error, { load: true })); return; }
    if (!live()) return;
    const offered = Array.isArray(classes?.classes) ? classes.classes : [];
    if (!offered.length) { note('No class is loaded for expert agents yet.'); return; }
    const providers = Array.isArray(classes?.providers) ? classes.providers : [];
    // The group's own class is chosen when the owner starts from its +, else the first one; the provider the owner uses
    // for Ordubashy is preselected, and the name may be left out.
    const start = offered.some(item => String(item.id) === String(preferred)) ? String(preferred) : String(offered[0]?.id || '');
    const chosen = String(classes?.default_provider || providers[0]?.id || '');
    modal({
      title: 'New chat', width: 460,
      body: `<div class="xa-form">
        <label class="xa-field"><span>Class</span><select id="xa-classin" class="inp">${offered.map(item =>
          `<option value="${esc(item.id)}"${String(item.id) === start ? ' selected' : ''}>${esc(item.title || item.id)}</option>`).join('')}</select></label>
        ${providers.length ? `<label class="xa-field"><span>Provider</span><select id="xa-providerin" class="inp">${providers.map(item =>
          `<option value="${esc(item.id)}"${item.id === chosen ? ' selected' : ''}>${esc(item.name || item.id)}${item.ready === false ? ' (not ready)' : ''}</option>`).join('')}</select></label>` : ''}
        <label class="xa-field"><span>Name <small>(optional)</small></span><input id="xa-newin" class="inp" type="text" placeholder="The session names itself" autocomplete="off" spellcheck="false"></label>
        ${XA_ERROR_LINE}
      </div>`,
      actions: [
        { label: 'Cancel', onClick: close => close() },
        { label: 'Start', primary: true, onClick: async (close, el) => {
          const body = expertAgentsCreateBody({ classId: el.querySelector('#xa-classin')?.value,
            provider: el.querySelector('#xa-providerin')?.value || '', name: el.querySelector('#xa-newin')?.value || '' });
          const done = await fromDialog(close, el, 'Starting…', () => post(`${XA_ENDPOINT}/sessions`, body));
          if (!live()) return;
          // Read again after a failure too: when only the answer was lost, the new session is in the list.
          await load();
          const row = done?.answer;
          if (!live() || !row?.id) return;
          if (!sessionById(row.id)) { s.sessions.unshift(row); paintNav(); }
          if (done.seen) select(row.id);
        } },
      ],
    });
  }
  list.addEventListener('click', event => {
    if (event.target.closest?.('.xa-namein')) return;
    const add = event.target.closest?.('[data-group-new]');
    if (add) { event.stopPropagation(); void newChat(add.dataset.groupNew); return; }
    const more = event.target.closest?.('[data-more]');
    if (more) { event.stopPropagation(); const session = sessionById(more.dataset.more); if (session) rowMenu(session, more, event.detail === 0); return; }
    const ball = event.target.closest?.('[data-ball]');
    if (ball) { event.stopPropagation(); const session = sessionById(ball.dataset.ball); if (session) setState(session.id, expertAgentsBallNext(expertAgentsRowModel(session).state)); return; }
    const header = event.target.closest?.('[data-group]');
    if (header) { toggleFold(header.dataset.group); return; }
    const row = event.target.closest?.('[data-id]');
    if (!row || !list.contains(row)) return;
    const id = row.dataset.id, now = Date.now(), last = s.lastClick;
    s.lastClick = {id, at: now};
    // A click selects; the second click of a double-click renames in its row. The row is tracked by id because the
    // selection repaints the list, so the browser's own dblclick may land on a row that no longer exists.
    if (last && last.id === id && now - last.at < XA_CLICK_MS) { startRename(id); return; }
    select(id);
  });
  list.addEventListener('keydown', event => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    if (event.target.matches?.('[data-open]')) { event.preventDefault(); select(event.target.dataset.open); return; }
    const header = event.target.closest?.('[data-group]');
    if (!header || event.target.closest?.('[data-group-new]')) return;
    event.preventDefault();
    toggleFold(header.dataset.group);
  });
  list.addEventListener('contextmenu', event => {
    const ball = event.target.closest?.('[data-ball]');
    const session = sessionById(ball?.dataset.ball || event.target.closest?.('[data-id]')?.dataset.id);
    if (!session) return;
    event.preventDefault();
    if (ball) { stateMenu(ball, session); return; }
    ctxMenu(event.clientX, event.clientY, rowItems(session));
  });
  // A row Qorqbot may move is dragged onto another group's header or rows; the class it lands on is what is saved.
  const sameGroup = (id, group) => String(sessionById(id)?.group ?? '') === String(group ?? '');
  // The header a drop lands on: the one under the pointer, or the one of the row it was dropped on.
  function dropHeader(event) {
    const under = event.target.closest?.('[data-group], [data-id]');
    if (!under) return null;
    if (under.hasAttribute('data-group')) return under;
    const group = String(sessionById(under.dataset.id)?.group ?? '');
    return [...list.querySelectorAll('.xa-group')].find(node => node.dataset.group === group) || null;
  }
  const clearDrop = () => { for (const node of list.querySelectorAll('.xa-drop')) node.classList.remove('xa-drop'); };
  function endDrag() {
    clearDrop();
    for (const node of list.querySelectorAll('.dragging')) node.classList.remove('dragging');
    s.drag = null;
    if (s.pendingPaint) { s.pendingPaint = false; paintNav(); paintWork(); }
  }
  list.addEventListener('dragstart', event => {
    const row = event.target.closest?.('[data-id][draggable="true"]');
    if (!row) { event.preventDefault(); return; }
    s.drag = {id: row.dataset.id};
    try { event.dataTransfer.setData('text/plain', row.dataset.id); event.dataTransfer.effectAllowed = 'move'; } catch (_) { /* The row is still the drag's own. */ }
    row.classList.add('dragging');
  });
  list.addEventListener('dragover', event => {
    if (!s.drag) return;
    const header = dropHeader(event);
    if (!header || sameGroup(s.drag.id, header.dataset.group)) return;
    event.preventDefault();
    try { event.dataTransfer.dropEffect = 'move'; } catch (_) { /* A drop is still taken. */ }
    clearDrop();
    header.classList.add('xa-drop');
  });
  list.addEventListener('dragleave', event => {
    const header = dropHeader(event);
    if (header && !header.contains(event.relatedTarget)) header.classList.remove('xa-drop');
  });
  list.addEventListener('drop', event => {
    if (!s.drag) return;
    const header = dropHeader(event);
    if (!header) return;
    event.preventDefault();
    const id = s.drag.id, group = header.dataset.group;
    endDrag();
    void moveTo(id, group);
  });
  list.addEventListener('dragend', endDrag);
  shell.querySelector('#xa-new').onclick = () => void newChat();

  // ---- the work folder
  function emptyWork() {
    const empty = document.createElement('div');
    empty.className = 'xa-empty';
    empty.innerHTML = `<div class="agfiles-folder-icon">${agentFilesIcon('folder')}</div>
      <h2>${s.sessions.length ? 'Select a session' : 'No sessions yet'}</h2>
      <p>${s.sessions.length ? 'Pick a session on the left; the files it works with are its work folder.'
        : 'Start one with “New chat”; every session writes in its own work folder.'}</p>`;
    return empty;
  }
  function paintWork() {
    const session = sessionById(s.selected), model = session && expertAgentsRowModel(session), root = model?.folder;
    if (!root) {
      s.files?.dispose?.();
      s.files = null;
      work.replaceChildren(emptyWork());
      return;
    }
    if (s.files?.root === root) { s.files.setTitle(model.name); return; }
    s.files?.dispose?.();
    s.files = mountFiles(root, model.name);
    work.replaceChildren(s.files.sheet);
  }
  // The session's work folder, read with the Files tab's route and shown in its viewer: nothing here can be written.
  function mountFiles(root, title) {
    const files = {root, title, dirs: new Map(), expanded: new Set(), selected: null, viewerPath: null, dead: false};
    const sheet = document.createElement('section');
    sheet.className = 'agfiles xa-files';
    sheet.setAttribute('aria-label', 'Work folder');
    sheet.innerHTML = `<header class="agfiles-head"><div><strong>Work folder</strong><span data-files-title></span></div>
      <button type="button" class="agfiles-icon-btn" data-files-refresh title="Refresh the work folder" aria-label="Refresh the work folder">${agentFilesIcon('refresh')}</button></header>
      <div class="agfiles-layout"><div class="agfiles-tree" role="tree" aria-label="Work folder tree"></div><section class="agfiles-detail" aria-label="Selected file or folder"></section></div>`;
    const tree = sheet.querySelector('.agfiles-tree'), detail = sheet.querySelector('.agfiles-detail');
    // The tree and the reader get the Explorer's own draggable divider, with a key of this tab's own.
    files.splitDispose = typeof agentSplitMount === 'function' ? agentSplitMount(sheet.querySelector('.agfiles-layout'), XA_WORK_KEY) : null;
    const paintTitle = () => { sheet.querySelector('[data-files-title]').textContent = files.title; };
    const available = entry => entry && ['directory', 'file'].includes(entry.kind);
    const parentOf = path => path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : '';

    async function load(path, more = false) {
      const dir = files.dirs.get(path) || {entries: [], loaded: false, loading: false, error: ''};
      files.dirs.set(path, dir);
      if (dir.loading || (!more && dir.loaded)) return;
      dir.loading = true;
      dir.error = '';
      paintTree();
      try {
        const params = new URLSearchParams({ path, hidden: '0' });
        if (more && dir.next_cursor) params.set('cursor', dir.next_cursor);
        const data = coreData(await api(`/root/files/directory?${params}`));
        if (files.dead) return;
        const entries = more ? [...new Map([...dir.entries, ...(data.entries || [])].map(entry => [entry.path, entry])).values()] : (data.entries || []);
        Object.assign(dir, {entries, loaded: true, next_cursor: data.next_cursor || null});
      } catch (error) {
        if (!files.dead) dir.error = uiFailure(error, { load: true });
      } finally {
        dir.loading = false;
        if (!files.dead) paintTree();
      }
    }
    function entryOf(path) {
      for (const dir of files.dirs.values()) {
        const found = (dir.entries || []).find(entry => entry.path === path);
        if (found) return found;
      }
      return null;
    }
    function row(entry, depth) {
      const folder = entry.kind === 'directory', expanded = files.expanded.has(entry.path);
      const selected = files.selected === entry.path, blocked = !available(entry), dir = files.dirs.get(entry.path);
      const leaf = folder && dir?.loaded && !dir.next_cursor && !(dir.entries || []).some(child => child.kind === 'directory');
      return `<div class="agfiles-row${selected ? ' selected' : ''}${blocked ? ' unavailable' : ''}" role="treeitem" aria-level="${depth + 1}" aria-selected="${selected}" ${folder ? `aria-expanded="${expanded}"` : ''} ${blocked ? 'aria-disabled="true"' : ''} tabindex="-1" data-file-row="${esc(entry.path)}" style="--depth:${depth}" title="${esc(entry.path)}">
        ${folder && !leaf ? `<button type="button" tabindex="-1" class="agfiles-toggle${expanded ? ' expanded' : ''}" data-file-toggle="${esc(entry.path)}" aria-label="${expanded ? 'Collapse' : 'Expand'} ${esc(entry.name)}">${agentFilesIcon('chevron')}</button>` : '<span class="agfiles-indent"></span>'}
        <button type="button" tabindex="-1" class="agfiles-name" data-file-select="${esc(entry.path)}" ${blocked ? 'disabled' : ''}>${agentFilesEntryIcon(entry)}<span>${esc(entry.name)}</span></button>
      </div>`;
    }
    function branch(path, depth) {
      const dir = files.dirs.get(path);
      if (!dir) return '';
      let html = (dir.entries || []).map(entry => row(entry, depth) +
        (entry.kind === 'directory' && files.expanded.has(entry.path) ? `<div role="group">${branch(entry.path, depth + 1)}</div>` : '')).join('');
      if (dir.loading) html += '<div class="agfiles-status" role="status">Loading…</div>';
      if (dir.error) html += `<div class="agfiles-status" role="alert">${esc(dir.error)} <button type="button" class="btn-line btn-sm" data-file-retry="${esc(path)}">Try again</button></div>`;
      if (dir.loaded && !(dir.entries || []).length && !dir.loading) html += '<div class="agfiles-status">This folder is empty.</div>';
      if (dir.next_cursor) html += `<button type="button" class="agfiles-more" data-file-more="${esc(path)}" ${dir.loading ? 'disabled' : ''}>Show more (${dir.entries.length} of ${dir.total})</button>`;
      return html;
    }
    function paintTree() {
      if (files.dead) return;
      const focused = tree.contains(document.activeElement) ? document.activeElement.closest('[data-file-row]')?.dataset.fileRow || '' : '';
      const scroll = tree.scrollTop;
      tree.innerHTML = branch(files.root, 0);
      tree.scrollTop = scroll;
      const rows = [...tree.querySelectorAll('[data-file-row]')];
      const current = rows.find(node => node.dataset.fileRow === (focused || files.selected)) || rows[0];
      if (current) { current.tabIndex = 0; if (focused) current.focus({ preventScroll: true }); }
    }
    function paintDetail() {
      if (files.dead) return;
      const entry = files.selected ? entryOf(files.selected) : null;
      if (!entry) {
        files.selected = null;
        files.viewerPath = null;
        detail.innerHTML = `<div class="agfiles-folder-head"><div class="agfiles-folder-icon">${agentFilesIcon('folder')}</div>
          <h2>${esc(files.title)}</h2><p>This session's work folder. Files are shown as they are; nothing here can be changed from this screen.</p>
          <div class="agfiles-folder-path">${esc(files.root)}</div></div>`;
        return;
      }
      if (entry.kind === 'file') {
        if (files.viewerPath === entry.path) return;
        files.viewerPath = entry.path;
        const url = `/files/view?${new URLSearchParams({ path: entry.path })}`;
        detail.innerHTML = `<div class="agfiles-file-tools"><button type="button" data-file-copy>${agentFilesIcon('copy')} Copy path</button><a href="${esc(url)}" target="_blank" rel="noopener noreferrer" title="Open the file viewer" aria-label="Open the file viewer">${agentFilesIcon('external')}</a></div>`;
        const frame = document.createElement('iframe');
        frame.className = 'agfiles-viewer';
        frame.title = `Preview: ${entry.name}`;
        frame.referrerPolicy = 'no-referrer';
        frame.src = `${url}#explorer`;
        detail.append(frame);
        return;
      }
      files.viewerPath = null;
      const dir = files.dirs.get(entry.path), children = dir?.entries || [];
      detail.innerHTML = `<div class="agfiles-folder-head"><div class="agfiles-folder-icon">${agentFilesIcon('folder')}</div>
        <h2>${esc(entry.name)}</h2><div class="agfiles-folder-path">${esc(entry.path)}</div></div>
        <div class="agfiles-folder-items"><div class="agfiles-section-title">In this folder <span>${dir?.loaded ? children.length + (dir.next_cursor ? '+' : '') : ''}</span></div>
        ${children.map(child => `<button type="button" class="agfiles-child" data-file-select="${esc(child.path)}" ${available(child) ? '' : 'disabled'}>${agentFilesEntryIcon(child)}<span>${esc(child.name)}</span><small>${child.kind === 'file' ? agentFilesSize(child.size) : child.kind === 'directory' ? 'Folder' : child.kind}</small></button>`).join('')}
        ${dir?.loading ? '<p class="agfiles-status" role="status">Loading…</p>' : ''}
        ${dir?.loaded && !children.length && !dir.next_cursor ? '<p class="agfiles-status">This folder is empty.</p>' : ''}
        ${dir?.next_cursor ? `<button type="button" class="agfiles-more" data-file-more="${esc(entry.path)}" ${dir.loading ? 'disabled' : ''}>Show more (${children.length} of ${dir.total})</button>` : ''}</div>`;
    }
    function selectFile(path) {
      const entry = entryOf(path);
      if (!available(entry)) return;
      files.selected = entry.path;
      for (let parent = parentOf(entry.path); parent && parent.startsWith(root); parent = parentOf(parent)) files.expanded.add(parent);
      if (entry.kind === 'directory') { files.expanded.add(entry.path); void load(entry.path); }
      paintTree();
      paintDetail();
    }
    function toggle(path) {
      if (files.expanded.has(path)) files.expanded.delete(path);
      else { files.expanded.add(path); void load(path); }
      paintTree();
    }
    async function refresh() {
      files.dirs.clear();
      files.viewerPath = null;
      await Promise.all([files.root, ...files.expanded].map(path => load(path)));
      if (files.dead) return;
      paintTree();
      paintDetail();
    }
    function moveFocus(from, direction) {
      const rows = [...tree.querySelectorAll('[data-file-row]')], index = rows.indexOf(from), next = rows[index + direction];
      if (!next) return;
      rows.forEach(node => node.tabIndex = -1);
      next.tabIndex = 0;
      next.focus();
    }
    sheet.addEventListener('click', event => {
      const button = event.target.closest?.('button');
      if (!button || button.disabled) return;
      if (button.hasAttribute('data-files-refresh')) { void refresh(); return; }
      if (button.hasAttribute('data-file-toggle')) { toggle(button.dataset.fileToggle); return; }
      if (button.hasAttribute('data-file-select')) { selectFile(button.dataset.fileSelect); return; }
      if (button.hasAttribute('data-file-retry')) { const dir = files.dirs.get(button.dataset.fileRetry); if (dir) dir.loaded = false; void load(button.dataset.fileRetry); return; }
      if (button.hasAttribute('data-file-more')) { void load(button.dataset.fileMore, true); return; }
      if (button.hasAttribute('data-file-copy')) {
        const entry = files.selected && entryOf(files.selected);
        if (!entry) return;
        void copyFrom(button, entry.path);
      }
    });
    tree.addEventListener('keydown', event => {
      const current = event.target.closest('[data-file-row]');
      if (!current) return;
      const path = current.dataset.fileRow;
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') moveFocus(current, event.key === 'ArrowDown' ? 1 : -1);
      else if (event.key === 'ArrowRight' && entryOf(path)?.kind === 'directory') { if (!files.expanded.has(path)) toggle(path); else moveFocus(current, 1); }
      else if (event.key === 'ArrowLeft') { if (files.expanded.has(path)) toggle(path); else { const parent = parentOf(path); if (parent.startsWith(root) && parent) { tree.querySelectorAll('[data-file-row]').forEach(node => node.tabIndex = -1); const up = [...tree.querySelectorAll('[data-file-row]')].find(node => node.dataset.fileRow === parent); if (up) { up.tabIndex = 0; up.focus(); } } } }
      else if (event.key === 'Enter' || event.key === ' ') selectFile(path);
      else return;
      event.preventDefault();
    });
    files.setTitle = name => { files.title = name; paintTitle(); if (!files.selected) paintDetail(); };
    // One file of this folder by its operations-relative path: its folders are read and opened first, then it is selected.
    files.show = async path => {
      const folders = [];
      for (let parent = parentOf(path); parent.length > root.length && parent.startsWith(root + '/'); parent = parentOf(parent)) folders.unshift(parent);
      await load(root);
      for (const folder of folders) { if (files.dead) return; await load(folder); files.expanded.add(folder); }
      if (!files.dead) selectFile(path);
    };
    files.dispose = () => { files.dead = true; files.splitDispose?.(); };
    paintTitle();
    paintDetail();
    void load(files.root);
    return {root, sheet, setTitle: files.setTitle, dispose: files.dispose, show: files.show};
  }

  // ---- leaving
  function cleanup() {
    if (s.dead) return;
    s.dead = true;
    s.files?.dispose?.();
    s.files = null;
    s.navSplit?.();
    s.navSplit = null;
    if (p.expertAgentsState === s) p.expertAgentsState = null;
    if (xaScreen === s) xaScreen = null;
    host.classList.remove('xagents-host');
    window.expertAgentsCloseChat?.();
  }
  p.workspaceDispose = cleanup;
  s.poll = load;
  // A drag is not cut short; the rows are painted when it ends.
  s.repaint = () => { if (s.drag) s.pendingPaint = true; else paintNav(); };
  paintNav();
  paintWork();
  void load();
}

// The pane's tick runs every second; the list is read again at the poll cadence while this tab is the one shown.
function expertAgentsTick(p) {
  const s = p?.expertAgentsState;
  if (!s || s.dead || p.view !== 'expert_agents') return;
  if (Date.now() - s.polledAt < XA_POLL_MS) return;
  void s.poll();
}

// The session's chat marks a reply seen and asks for the rows to be read again, so the unread dot goes at once.
function expertAgentsRefreshRows() {
  const s = xaScreen;
  if (s && !s.dead) void s.poll();
}

// The session's chat kept or lost an unsent message: the rows say how many each session holds.
function expertAgentsRepaintRows() {
  const s = xaScreen;
  if (s && !s.dead) s.repaint();
}

// A chat link (/files/view?path=<absolute path>) to a file in the selected session's work folder opens in its pane. False
// when the link is not one, the screen is not open or the file is in another session's folder: the chat then opens a tab.
function expertAgentsShowFile(href) {
  const s = xaScreen;
  if (!s || s.dead || !s.files?.show) return false;
  let path;
  try {
    const url = new URL(href, location.origin);
    if (url.origin !== location.origin || url.pathname !== '/files/view') return false;
    path = url.searchParams.get('path') || '';
  } catch (_) { return false; }
  const at = path.indexOf('/operations/');
  const relative = path.startsWith('/') ? (at >= 0 ? path.slice(at + '/operations/'.length) : '') : path;
  if (!relative.startsWith(s.files.root + '/') || relative.split('/').includes('..')) return false;
  void s.files.show(relative);
  return true;
}
window.expertAgentsShowFile = expertAgentsShowFile;
