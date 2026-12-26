let xaScreen = null;
const XA_ENDPOINT = '/root/expert-agents';

T_VIEW_LABEL.expert_agents = 'Expert agents';
T_VIEW_ICON.expert_agents = aicon('zap', 'currentColor', 20);

function xaStateLabel(state) { return T_LABEL[state] || state; }
// needs_input is derived, so never picked.
function xaStateMenu() { return T_STATES.filter(state => state !== 'needs_input'); }

function expertAgentsRowModel(row) {
  const name = String(row?.display_name || row?.name || '').trim();
  const summary = String(row?.summary || '').replace(/\s+/g, ' ').trim();
  const elsewhere = row?.elsewhere && typeof row.elsewhere === 'object' && row.elsewhere.app
    ? {app: row.elsewhere.app === 'claude-app' ? 'claude-app' : 'terminal', busy: row.elsewhere.busy === true} : null;
  const away = elsewhere ? (elsewhere.app === 'claude-app' ? ' · open in Claude app' : ' · open in terminal') : '';
  const activeAt = Date.parse(String(row?.active_at ?? '')) || 0;
  let date = '';
  if (activeAt) {
    const at = new Date(activeAt);
    try {
      date = new Intl.DateTimeFormat('en-GB', {day: 'numeric', month: 'short',
        timeZone: typeof SJ_ZONE === 'string' ? SJ_ZONE : undefined}).format(at);
    } catch (_) { date = at.toISOString().slice(0, 10); }
  }
  return {id: String(row?.id || ''), classId: String(row?.class || ''), groupId: String(row?.group ?? ''),
    name: name || 'Untitled', summary, second: (summary || date) + away,
    state: T_LABEL[row?.state] ? row.state : T_ORDER[0], unread: row?.unread === true, movable: row?.movable === true,
    elsewhere, folder: String(row?.folder || ''), activeAt};
}
function expertAgentsGroupList(answer, sessions) {
  const groups = (Array.isArray(answer?.groups) ? answer.groups : [])
    .map(group => ({id: String(group?.id || ''), title: String(group?.title || group?.id || ''), other: false, rows: []}))
    .filter(group => group.id);
  const byId = new Map(groups.map(group => [group.id, group]));
  const other = {id: '', title: 'Other', other: true, rows: []};
  for (const row of sessions || []) {
    const model = expertAgentsRowModel(row);
    (byId.get(model.groupId) || other).rows.push(model);
  }
  groups.push(other);
  for (const group of groups) group.rows.sort((a, b) => b.activeAt - a.activeAt || a.id.localeCompare(b.id));
  return groups.filter(group => !group.other || group.rows.length);
}
function expertAgentsFolded() {
  try {
    const saved = JSON.parse(localStorage.getItem('qorqut.expertAgents.folded') || '[]');
    return new Set(Array.isArray(saved) ? saved.map(String) : []);
  } catch (_) { return new Set(); }
}
function expertAgentsSaveFolded(folded) {
  try { localStorage.setItem('qorqut.expertAgents.folded', JSON.stringify([...folded])); } catch (_) {}
}
function expertAgentsStateBody(state) { return {state}; }
function expertAgentsNameBody(name) { return {name: String(name ?? '').trim()}; }
function expertAgentsGroupBody(group) { return {group: group === null || group === undefined || group === '' ? null : String(group)}; }
function expertAgentsCreateBody({classId, provider = '', name = ''} = {}) {
  const chosen = String(name || '').trim();
  return {class: String(classId || ''), ...(provider ? {provider: String(provider)} : {}), ...(chosen ? {name: chosen} : {})};
}
function expertAgentsBallNext(state) { return T_ORDER[(T_ORDER.indexOf(state) + 1) % T_ORDER.length]; }

function expertAgentsNavSplit(layout, side) {
  if (!layout || !side) return () => {};
  const key = 'qorqut.expertAgents.navWidth';
  const handle = document.createElement('div');
  handle.className = 'xa-split';
  handle.setAttribute('role', 'separator');
  handle.setAttribute('aria-orientation', 'vertical');
  handle.setAttribute('aria-label', 'Resize session list');
  handle.tabIndex = 0;
  layout.appendChild(handle);
  let width = null, drag = null;
  try {
    const saved = Number.parseFloat(localStorage.getItem(key));
    if (Number.isFinite(saved) && saved > 0) width = saved;
  } catch (_) {}
  const max = () => Math.max(160, (layout.clientWidth || 0) - 240);
  const clamp = value => Math.min(max(), Math.max(160, Math.round(value)));
  const sideWidth = () => side.getBoundingClientRect().width;
  const sync = () => {
    const shown = clamp(width ?? 220);
    layout.style.setProperty('--xa-nav-w', shown + 'px');
    handle.setAttribute('aria-valuemin', '160');
    handle.setAttribute('aria-valuemax', String(max()));
    handle.setAttribute('aria-valuenow', String(Math.round(sideWidth()) || shown));
  };
  const set = value => {
    width = value === null ? null : clamp(value);
    sync();
    try {
      if (width === null) localStorage.removeItem(key);
      else localStorage.setItem(key, String(width));
    } catch (_) {}
  };
  handle.addEventListener('pointerdown', event => {
    if (event.button > 0) return;
    event.preventDefault();
    drag = {x: event.clientX, width: sideWidth()};
    try { handle.setPointerCapture(event.pointerId); } catch (_) {}
    handle.classList.add('dragging');
    layout.classList.add('xa-resizing');
  });
  handle.addEventListener('pointermove', event => { if (drag) set(drag.width + event.clientX - drag.x); });
  const end = () => {
    drag = null;
    handle.classList.remove('dragging');
    layout.classList.remove('xa-resizing');
  };
  for (const type of ['pointerup', 'pointercancel', 'lostpointercapture']) handle.addEventListener(type, end);
  handle.addEventListener('dblclick', () => set(null));
  handle.addEventListener('keydown', event => {
    if (event.key === 'ArrowLeft') set(sideWidth() - 16);
    else if (event.key === 'ArrowRight') set(sideWidth() + 16);
    else if (event.key === 'Home' || event.key === 'Escape') set(null);
    else return;
    event.preventDefault();
  });
  const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(sync) : null;
  if (observer) observer.observe(layout);
  else window.addEventListener('resize', sync);
  sync();
  return () => {
    observer?.disconnect();
    window.removeEventListener('resize', sync);
    handle.remove();
  };
}

function expertAgentsMount(p) {
  if (p.workspaceRole !== 'ordubashy') return;
  const host = $('#agpad-body', p.el);
  if (!host) return;
  host.classList.add('xagents-host');
  const s = {sessions: [], groups: [], selected: ls('expert-agents:selected') || '', loading: true, error: '', signature: '',
    polledAt: 0, generation: 0, shown: 0, restored: false, files: null, dead: false, renaming: null, lastClick: null,
    drag: null, pendingPaint: false};
  p.expertAgentsState = xaScreen = s;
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
  s.navSplit = expertAgentsNavSplit(shell.querySelector('.nted'), shell.querySelector('.xa-nav'));
  const [list, foot, noteLine, work] = ['list', 'foot', 'note', 'work'].map(id => shell.querySelector(`#xa-${id}`));
  const live = () => !s.dead && shell.isConnected;
  const sessionById = id => s.sessions.find(row => String(row.id) === String(id)) || null;
  const sameGroup = (id, group) => String(sessionById(id)?.group ?? '') === String(group ?? '');
  const sessionUrl = id => `${XA_ENDPOINT}/sessions/${encodeURIComponent(id)}`;
  const update = async (id, body) => coreData(await post(sessionUrl(id), body));
  const hit = (event, selector) => event.target.closest?.(selector);
  const paint = () => { paintNav(); paintWork(); };
  const openChat = session => window.expertAgentsOpenChat?.(session);
  const forget = () => {
    s.selected = '';
    ls('expert-agents:selected', '');
  };
  function note(text) {
    noteLine.textContent = text || '';
    noteLine.hidden = !text;
  }

  // Focus survives a repaint as 'rename' or as [attribute, value].
  function activeKey() {
    const active = document.activeElement;
    if (!active || !list.contains(active)) return null;
    if (active.classList.contains('xa-namein')) return 'rename';
    for (const [attribute, name] of [['data-ball', 'ball'], ['data-more', 'more'], ['data-open', 'open'], ['data-group-new', 'groupNew'], ['data-group', 'group']]) {
      const node = active.closest?.(`[${attribute}]`);
      if (node) return [attribute, node.dataset[name]];
    }
    return null;
  }
  function restoreActive(key) {
    if (key === 'rename') focusRename();
    else if (key) list.querySelector(`[${key[0]}="${String(key[1]).replace(/["\\]/g, '\\$&')}"]`)?.focus({preventScroll: true});
  }
  function focusRename() {
    const input = list.querySelector('.xa-namein');
    if (!input) return;
    input.focus({preventScroll: true});
    try { input.setSelectionRange(s.renaming?.start ?? 0, s.renaming?.end ?? input.value.length); } catch (_) {}
  }
  function rowHtml(model) {
    const chosen = model.id === s.selected, label = xaStateLabel(model.state), renaming = s.renaming?.id === model.id;
    const title = renaming
      ? `<input class="ntrttl-in xa-namein" type="text" aria-label="Session name" autocomplete="off" spellcheck="false" placeholder="${esc(model.name)}" value="${esc(s.renaming.value)}">`
      : `<span class="ntrttl">${esc(model.name)}</span>`;
    const unsent = window.expertAgentsUnsent?.(model.id) || 0;
    return `<div class="ntrow xa-row${chosen ? ' on' : ''}${model.movable ? ' xa-movable' : ''}" data-id="${esc(model.id)}" aria-current="${chosen}"${model.unread ? ' data-unread="true"' : ''}${model.movable ? ' draggable="true"' : ''}>
      <button class="ball ${esc(model.state)}" type="button" data-ball="${esc(model.id)}" title="Status: ${esc(label)}. Click to change it; right-click for all states." aria-label="Status: ${esc(label)}. Click to change it."><span class="core"></span></button>
      <span class="xa-text"${renaming ? '' : ` role="button" tabindex="0" data-open="${esc(model.id)}"${chosen ? ' aria-current="true"' : ''}`}>${title}<span class="xa-sum">${unsent ? `<b class="xa-unsent">${unsent} not sent</b>${model.second ? ' · ' : ''}` : ''}${esc(model.second)}</span></span>
      <button class="xa-more" type="button" data-more="${esc(model.id)}" title="Session menu" aria-label="Menu for ${esc(model.name)}" aria-haspopup="menu"><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg></button>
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
    const faint = text => `<div class="ntfaint ntfaint-pad">${text}</div>`;
    if (s.error) list.replaceChildren(stateBlock('failed', s.error, {run: () => void load()}));
    else if (s.loading) list.innerHTML = faint('Loading sessions…');
    else list.innerHTML = expertAgentsGroupList(s, s.sessions).map(groupHtml).join('') || faint('No sessions yet.');
    foot.textContent = s.loading || s.error ? '' : `${s.sessions.length} ${s.sessions.length === 1 ? 'session' : 'sessions'}`;
    list.scrollTop = scroll;
    wireRename();
    restoreActive(active);
  }
  function wireRename() {
    const input = list.querySelector('.xa-namein');
    if (!input) return;
    input.oninput = () => {
      if (!s.renaming) return;
      Object.assign(s.renaming, {value: input.value, start: input.selectionStart ?? 0, end: input.selectionEnd ?? 0});
    };
    input.onkeydown = event => {
      if (event.key !== 'Enter' && event.key !== 'Escape') return;
      event.preventDefault();
      event.stopPropagation();
      void finishRename(event.key === 'Enter');
    };
    input.onblur = () => {
      const id = s.renaming?.id;
      // Repaints blur too.
      queueMicrotask(() => {
        if (!input.isConnected) {
          if (s.renaming) focusRename();
        } else if (s.renaming && s.renaming.id === id) void finishRename(true);
      });
    };
    input.onclick = event => event.stopPropagation();
  }
  function renameFrom(id, value, start) {
    s.renaming = {id, value, start, end: value.length};
  }
  function startRename(id) {
    const row = sessionById(id);
    if (!row) return;
    renameFrom(String(id), String(row.name || ''), 0);
    paintNav();
    focusRename();
  }
  async function finishRename(save) {
    const state = s.renaming;
    if (!state) return;
    const row = sessionById(state.id);
    const value = String(list.querySelector('.xa-namein')?.value ?? state.value ?? '').trim();
    s.renaming = null;
    note('');
    paintNav();
    if (!save || !row || value === String(row.name || '').trim()) return;
    try {
      const answer = await update(state.id, expertAgentsNameBody(value));
      if (!live()) return;
      const current = sessionById(state.id);
      if (current && answer) {
        current.name = String(answer.name ?? value);
        current.display_name = answer.display_name || current.display_name;
      }
      s.signature = '';
      paint();
    } catch (error) {
      if (!live()) return;
      note(uiFailure(error));
      if (s.renaming || !sessionById(state.id)) return;
      renameFrom(state.id, value, value.length);
      const free = !document.activeElement || document.activeElement === document.body || list.contains(document.activeElement);
      paintNav();
      if (free) focusRename();
    }
  }
  function toggleFold(id) {
    const key = String(id ?? '');
    if (!folded.delete(key)) folded.add(key);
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
      s.error = uiFailure(error, {load: true});
      paint();
      return;
    }
    if (!live() || generation < s.shown) return;
    s.shown = generation;
    const sessions = Array.isArray(data.sessions) ? data.sessions : [];
    const groups = Array.isArray(data.groups) ? data.groups : [];
    const signature = JSON.stringify([sessions, groups]), failed = !!s.error;
    s.loading = false;
    s.error = '';
    if (signature === s.signature && !failed) return;
    Object.assign(s, {signature, sessions, groups});
    if (s.selected && !sessionById(s.selected)) forget();
    if (s.drag) {
      s.pendingPaint = true;
      return;
    }
    paintNav();
    if (!s.restored) {
      s.restored = true;
      const session = s.selected && sessionById(s.selected);
      if (session) openChat(session);
    }
    paintWork();
  }
  function select(id) {
    const session = sessionById(id);
    if (!session) return;
    s.selected = session.id;
    ls('expert-agents:selected', session.id);
    note('');
    paint();
    openChat(session);
    p.el.closest('.global-agents')?.phoneOpenChat?.();
  }
  async function setState(id, state) {
    const before = sessionById(id)?.state;
    if (before === undefined || before === state) return;
    const show = value => {
      const row = sessionById(id);
      if (row) row.state = value;
      paintNav();
    };
    note('');
    show(state);
    try {
      const answer = await update(id, expertAgentsStateBody(state));
      if (live()) show(answer?.state || state);
    } catch (error) {
      if (!live()) return;
      show(before);
      note(uiFailure(error));
    }
  }
  async function moveTo(id, group) {
    const row = sessionById(id);
    if (!row || sameGroup(id, group)) return;
    note('');
    try {
      const answer = await update(id, expertAgentsGroupBody(group));
      if (!live()) return;
      const current = sessionById(id);
      if (current) Object.assign(current, {group: answer?.group ?? null, movable: answer?.movable === true});
      s.signature = '';
      paint();
    } catch (error) {
      if (live()) note(uiFailure(error));
    }
  }
  function rowItems(session) {
    const model = expertAgentsRowModel(session);
    const targets = !model.movable ? [] : [...s.groups.map(group => ({id: String(group.id), title: String(group.title || group.id)})),
      {id: '', title: 'Other'}].filter(target => target.id !== model.groupId);
    return [
      {label: 'Rename', icon: ICO_PENCIL, onClick: () => startRename(model.id)},
      ...targets.map(target => ({label: 'Move to ' + target.title, icon: agentFilesIcon('folder'),
        onClick: () => void moveTo(model.id, target.id)})),
      {label: 'Archive', icon: aicon('archive', 'currentColor', 16), onClick: () => archiveFlow(session)},
    ];
  }
  function rowMenu(session, button, keyboard) {
    const box = button.getBoundingClientRect(), menu = ctxMenu(box.left, box.bottom + 4, rowItems(session));
    if (!keyboard || !menu) return;
    const items = [...menu.querySelectorAll('button')];
    items[0]?.focus();
    menu.addEventListener('keydown', event => {
      const step = {ArrowDown: 1, ArrowUp: -1}[event.key];
      if (!step) return;
      items[(items.indexOf(document.activeElement) + step + items.length) % items.length].focus();
      event.preventDefault();
    });
    // The menu closes on Escape in the capture phase, so only a document listener hears it.
    document.addEventListener('keydown', function back(event) {
      if (event.key === 'Escape') setTimeout(() => restoreActive(['data-more', session.id]));
      if (event.key === 'Escape' || !menu.isConnected) document.removeEventListener('keydown', back, true);
    }, true);
  }
  // null: the request failed.
  async function fromDialog(close, el, running, send) {
    const button = el.querySelector('.mfoot .primary'), line = el.querySelector('.xa-error'), words = button.textContent;
    button.disabled = true;
    button.textContent = running;
    line.hidden = true;
    try {
      const answer = coreData(await send()), seen = el.isConnected;
      close();
      return {answer, seen};
    } catch (error) {
      if (el.isConnected) {
        line.textContent = uiFailure(error);
        line.hidden = false;
        button.disabled = false;
        button.textContent = words;
      } else if (live()) note(uiFailure(error));
      return null;
    }
  }
  const errorLine = '<p class="xa-error" role="alert" hidden></p>';
  const cancel = {label: 'Cancel', onClick: close => close()};
  function archiveFlow(session) {
    const model = expertAgentsRowModel(session);
    modal({
      title: 'Archive session?',
      body: `<p>Archive “${esc(model.name)}”? It leaves this list, and no screen here lists archived sessions or brings them back. Its work folder stays where it is.</p>${errorLine}`,
      actions: [cancel, {label: 'Archive', primary: true, onClick: async (close, el) => {
        const done = await fromDialog(close, el, 'Archiving…', () => post(`${sessionUrl(model.id)}/archive`, {}));
        if (!done || !live()) return;
        note('');
        s.sessions = s.sessions.filter(row => String(row.id) !== model.id);
        if (s.selected === model.id) {
          forget();
          window.expertAgentsCloseChat?.();
        }
        paint();
      }}],
    });
  }
  async function newChat(preferred = '') {
    note('');
    let answer;
    try { answer = coreData(await api(`${XA_ENDPOINT}/classes`)); }
    catch (error) {
      if (live()) note(uiFailure(error, {load: true}));
      return;
    }
    if (!live()) return;
    const classes = Array.isArray(answer?.classes) ? answer.classes : [];
    if (!classes.length) return note('No class is loaded for expert agents yet.');
    const providers = Array.isArray(answer?.providers) ? answer.providers : [];
    const start = classes.some(item => String(item.id) === String(preferred)) ? String(preferred) : String(classes[0]?.id || '');
    const chosen = String(answer?.default_provider || providers[0]?.id || '');
    modal({
      title: 'New chat', width: 460,
      body: `<div class="xa-form">
        <label class="xa-field"><span>Class</span><select id="xa-classin" class="inp">${classes.map(item =>
          `<option value="${esc(item.id)}"${String(item.id) === start ? ' selected' : ''}>${esc(item.title || item.id)}</option>`).join('')}</select></label>
        ${providers.length ? `<label class="xa-field"><span>Provider</span><select id="xa-providerin" class="inp">${providers.map(item =>
          `<option value="${esc(item.id)}"${item.id === chosen ? ' selected' : ''}>${esc(item.name || item.id)}${item.ready === false ? ' (not ready)' : ''}</option>`).join('')}</select></label>` : ''}
        <label class="xa-field"><span>Name <small>(optional)</small></span><input id="xa-newin" class="inp" type="text" placeholder="The session names itself" autocomplete="off" spellcheck="false"></label>
        ${errorLine}
      </div>`,
      actions: [cancel, {label: 'Start', primary: true, onClick: async (close, el) => {
        const value = id => el.querySelector(id)?.value;
        const body = expertAgentsCreateBody({classId: value('#xa-classin'), provider: value('#xa-providerin') || '',
          name: value('#xa-newin') || ''});
        const done = await fromDialog(close, el, 'Starting…', () => post(`${XA_ENDPOINT}/sessions`, body));
        if (!live()) return;
        await load();
        const row = done?.answer;
        if (!live() || !row?.id) return;
        if (!sessionById(row.id)) {
          s.sessions.unshift(row);
          paintNav();
        }
        if (done.seen) select(row.id);
      }}],
    });
  }
  list.addEventListener('click', event => {
    if (hit(event, '.xa-namein')) return;
    const add = hit(event, '[data-group-new]'), more = hit(event, '[data-more]'), ball = hit(event, '[data-ball]');
    if (add || more || ball) {
      event.stopPropagation();
      if (add) return void newChat(add.dataset.groupNew);
      const session = sessionById(more ? more.dataset.more : ball.dataset.ball);
      if (!session) return;
      if (more) rowMenu(session, more, event.detail === 0);
      else setState(session.id, expertAgentsBallNext(expertAgentsRowModel(session).state));
      return;
    }
    const header = hit(event, '[data-group]');
    if (header) return toggleFold(header.dataset.group);
    const row = hit(event, '[data-id]');
    if (!row || !list.contains(row)) return;
    const id = row.dataset.id, now = Date.now(), last = s.lastClick;
    s.lastClick = {id, at: now};
    // Not ondblclick: the first click repaints the list.
    if (last && last.id === id && now - last.at < 500) startRename(id);
    else select(id);
  });
  list.addEventListener('keydown', event => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    if (event.target.matches?.('[data-open]')) {
      event.preventDefault();
      return select(event.target.dataset.open);
    }
    const header = hit(event, '[data-group]');
    if (!header || hit(event, '[data-group-new]')) return;
    event.preventDefault();
    toggleFold(header.dataset.group);
  });
  list.addEventListener('contextmenu', event => {
    const ball = hit(event, '[data-ball]');
    const session = sessionById(ball?.dataset.ball || hit(event, '[data-id]')?.dataset.id);
    if (!session) return;
    event.preventDefault();
    if (!ball) return void ctxMenu(event.clientX, event.clientY, rowItems(session));
    const model = expertAgentsRowModel(session);
    dropdown(ball, xaStateMenu().map(state => ({value: state, label: xaStateLabel(state)})),
      value => setState(model.id, value), model.state);
  });

  function dropHeader(event) {
    const under = hit(event, '[data-group], [data-id]');
    if (!under) return null;
    if (under.hasAttribute('data-group')) return under;
    const group = String(sessionById(under.dataset.id)?.group ?? '');
    return [...list.querySelectorAll('.xa-group')].find(node => node.dataset.group === group) || null;
  }
  const unmark = name => { for (const node of list.querySelectorAll('.' + name)) node.classList.remove(name); };
  function endDrag() {
    unmark('xa-drop');
    unmark('dragging');
    s.drag = null;
    if (!s.pendingPaint) return;
    s.pendingPaint = false;
    paint();
  }
  list.addEventListener('dragstart', event => {
    const row = hit(event, '[data-id][draggable="true"]');
    if (!row) return event.preventDefault();
    s.drag = {id: row.dataset.id};
    try {
      event.dataTransfer.setData('text/plain', row.dataset.id);
      event.dataTransfer.effectAllowed = 'move';
    } catch (_) {}
    row.classList.add('dragging');
  });
  list.addEventListener('dragover', event => {
    if (!s.drag) return;
    const header = dropHeader(event);
    if (!header || sameGroup(s.drag.id, header.dataset.group)) return;
    event.preventDefault();
    try { event.dataTransfer.dropEffect = 'move'; } catch (_) {}
    unmark('xa-drop');
    header.classList.add('xa-drop');
  });
  list.addEventListener('dragleave', event => {
    const header = dropHeader(event);
    if (header && !header.contains(event.relatedTarget)) header.classList.remove('xa-drop');
  });
  list.addEventListener('drop', event => {
    const header = s.drag && dropHeader(event);
    if (!header) return;
    event.preventDefault();
    const {id} = s.drag;
    endDrag();
    void moveTo(id, header.dataset.group);
  });
  list.addEventListener('dragend', endDrag);
  shell.querySelector('#xa-new').onclick = () => void newChat();

  const folderIcon = () => `<div class="agfiles-folder-icon">${agentFilesIcon('folder')}</div>`;
  function paintWork() {
    const session = sessionById(s.selected), model = session && expertAgentsRowModel(session), root = model?.folder;
    if (root && s.files?.root === root) return s.files.setTitle(model.name);
    s.files?.dispose?.();
    s.files = null;
    if (root) {
      s.files = mountFiles(root, model.name);
      work.replaceChildren(s.files.sheet);
      return;
    }
    const empty = document.createElement('div'), some = s.sessions.length;
    empty.className = 'xa-empty';
    empty.innerHTML = `${folderIcon()}
      <h2>${some ? 'Select a session' : 'No sessions yet'}</h2>
      <p>${some ? 'Pick a session on the left; the files it works with are its work folder.'
        : 'Start one with “New chat”; every session writes in its own work folder.'}</p>`;
    work.replaceChildren(empty);
  }
  function mountFiles(root, title) {
    const files = {root, dirs: new Map(), expanded: new Set(), selected: null, viewerPath: null, dead: false};
    const sheet = files.sheet = document.createElement('section');
    sheet.className = 'agfiles xa-files';
    sheet.setAttribute('aria-label', 'Work folder');
    sheet.innerHTML = `<header class="agfiles-head"><div><strong>Work folder</strong><span data-files-title></span></div>
      <button type="button" class="agfiles-icon-btn" data-files-refresh title="Refresh the work folder" aria-label="Refresh the work folder">${agentFilesIcon('refresh')}</button></header>
      <div class="agfiles-layout"><div class="agfiles-tree" role="tree" aria-label="Work folder tree"></div><section class="agfiles-detail" aria-label="Selected file or folder"></section></div>`;
    const tree = sheet.querySelector('.agfiles-tree'), detail = sheet.querySelector('.agfiles-detail');
    const splitDispose = typeof agentSplitMount === 'function'
      ? agentSplitMount(sheet.querySelector('.agfiles-layout'), 'qorqut.expertAgents.workWidth') : null;
    const paintTitle = () => { sheet.querySelector('[data-files-title]').textContent = title; };
    const available = entry => entry && ['directory', 'file'].includes(entry.kind);
    const parentOf = path => path.slice(0, Math.max(0, path.lastIndexOf('/')));
    const entryOf = path => [...files.dirs.values()].flatMap(dir => dir.entries).find(entry => entry.path === path) || null;
    const moreButton = (path, dir) => `<button type="button" class="agfiles-more" data-file-more="${esc(path)}" ${dir.loading ? 'disabled' : ''}>Show more (${dir.entries.length} of ${dir.total})</button>`;

    async function load(path, more = false) {
      const dir = files.dirs.get(path) || {entries: [], loaded: false, loading: false, error: ''};
      files.dirs.set(path, dir);
      if (dir.loading || (!more && dir.loaded)) return;
      dir.loading = true;
      dir.error = '';
      paintTree();
      try {
        const params = new URLSearchParams({path, hidden: '0'});
        if (more && dir.next_cursor) params.set('cursor', dir.next_cursor);
        const data = coreData(await api(`/root/files/directory?${params}`));
        if (files.dead) return;
        const entries = data.entries || [];
        Object.assign(dir, {loaded: true, next_cursor: data.next_cursor || null,
          entries: more ? [...new Map([...dir.entries, ...entries].map(entry => [entry.path, entry])).values()] : entries});
      } catch (error) {
        if (!files.dead) dir.error = uiFailure(error, {load: true});
      } finally {
        dir.loading = false;
        if (!files.dead) paintTree();
      }
    }
    function row(entry, depth) {
      const folder = entry.kind === 'directory', expanded = files.expanded.has(entry.path);
      const selected = files.selected === entry.path, blocked = !available(entry), dir = files.dirs.get(entry.path);
      const leaf = folder && dir?.loaded && !dir.next_cursor && !dir.entries.some(child => child.kind === 'directory');
      return `<div class="agfiles-row${selected ? ' selected' : ''}${blocked ? ' unavailable' : ''}" role="treeitem" aria-level="${depth + 1}" aria-selected="${selected}" ${folder ? `aria-expanded="${expanded}"` : ''} ${blocked ? 'aria-disabled="true"' : ''} tabindex="-1" data-file-row="${esc(entry.path)}" style="--depth:${depth}" title="${esc(entry.path)}">
        ${folder && !leaf ? `<button type="button" tabindex="-1" class="agfiles-toggle${expanded ? ' expanded' : ''}" data-file-toggle="${esc(entry.path)}" aria-label="${expanded ? 'Collapse' : 'Expand'} ${esc(entry.name)}">${agentFilesIcon('chevron')}</button>` : '<span class="agfiles-indent"></span>'}
        <button type="button" tabindex="-1" class="agfiles-name" data-file-select="${esc(entry.path)}" ${blocked ? 'disabled' : ''}>${agentFilesEntryIcon(entry)}<span>${esc(entry.name)}</span></button>
      </div>`;
    }
    function branch(path, depth) {
      const dir = files.dirs.get(path);
      if (!dir) return '';
      let html = dir.entries.map(entry => row(entry, depth) + (entry.kind === 'directory' && files.expanded.has(entry.path)
        ? `<div role="group">${branch(entry.path, depth + 1)}</div>` : '')).join('');
      if (dir.loading) html += '<div class="agfiles-status" role="status">Loading…</div>';
      if (dir.error) html += `<div class="agfiles-status" role="alert">${esc(dir.error)} <button type="button" class="btn-line btn-sm" data-file-retry="${esc(path)}">Try again</button></div>`;
      if (dir.loaded && !dir.entries.length && !dir.loading) html += '<div class="agfiles-status">This folder is empty.</div>';
      if (dir.next_cursor) html += moreButton(path, dir);
      return html;
    }
    const rows = () => [...tree.querySelectorAll('[data-file-row]')];
    function paintTree() {
      if (files.dead) return;
      const focused = tree.contains(document.activeElement) ? document.activeElement.closest('[data-file-row]')?.dataset.fileRow || '' : '';
      const scroll = tree.scrollTop;
      tree.innerHTML = branch(root, 0);
      tree.scrollTop = scroll;
      const all = rows(), current = all.find(node => node.dataset.fileRow === (focused || files.selected)) || all[0];
      if (!current) return;
      current.tabIndex = 0;
      if (focused) current.focus({preventScroll: true});
    }
    function paintDetail() {
      if (files.dead) return;
      const entry = files.selected ? entryOf(files.selected) : null;
      if (!entry) {
        files.selected = files.viewerPath = null;
        detail.innerHTML = `<div class="agfiles-folder-head">${folderIcon()}
          <h2>${esc(title)}</h2><p>This session's work folder. Files are shown as they are; nothing here can be changed from this screen.</p>
          <div class="agfiles-folder-path">${esc(root)}</div></div>`;
        return;
      }
      if (entry.kind === 'file') {
        if (files.viewerPath === entry.path) return;
        files.viewerPath = entry.path;
        const url = `/files/view?${new URLSearchParams({path: entry.path})}`;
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
      detail.innerHTML = `<div class="agfiles-folder-head">${folderIcon()}
        <h2>${esc(entry.name)}</h2><div class="agfiles-folder-path">${esc(entry.path)}</div></div>
        <div class="agfiles-folder-items"><div class="agfiles-section-title">In this folder <span>${dir?.loaded ? children.length + (dir.next_cursor ? '+' : '') : ''}</span></div>
        ${children.map(child => `<button type="button" class="agfiles-child" data-file-select="${esc(child.path)}" ${available(child) ? '' : 'disabled'}>${agentFilesEntryIcon(child)}<span>${esc(child.name)}</span><small>${child.kind === 'file' ? agentFilesSize(child.size) : child.kind === 'directory' ? 'Folder' : child.kind}</small></button>`).join('')}
        ${dir?.loading ? '<p class="agfiles-status" role="status">Loading…</p>' : ''}
        ${dir?.loaded && !children.length && !dir.next_cursor ? '<p class="agfiles-status">This folder is empty.</p>' : ''}
        ${dir?.next_cursor ? moreButton(entry.path, dir) : ''}</div>`;
    }
    function selectFile(path) {
      const entry = entryOf(path);
      if (!available(entry)) return;
      files.selected = entry.path;
      for (let up = parentOf(entry.path); up && up.startsWith(root); up = parentOf(up)) files.expanded.add(up);
      if (entry.kind === 'directory') {
        files.expanded.add(entry.path);
        void load(entry.path);
      }
      paintTree();
      paintDetail();
    }
    function toggle(path) {
      if (!files.expanded.delete(path)) {
        files.expanded.add(path);
        void load(path);
      }
      paintTree();
    }
    async function refresh() {
      files.dirs.clear();
      files.viewerPath = null;
      await Promise.all([root, ...files.expanded].map(path => load(path)));
      if (files.dead) return;
      paintTree();
      paintDetail();
    }
    function focusRow(next) {
      for (const node of rows()) node.tabIndex = -1;
      if (!next) return;
      next.tabIndex = 0;
      next.focus();
    }
    sheet.addEventListener('click', event => {
      const button = hit(event, 'button');
      if (!button || button.disabled) return;
      const has = name => button.hasAttribute(name);
      const {fileToggle, fileSelect, fileRetry, fileMore} = button.dataset;
      if (has('data-files-refresh')) void refresh();
      else if (has('data-file-toggle')) toggle(fileToggle);
      else if (has('data-file-select')) selectFile(fileSelect);
      else if (has('data-file-retry')) {
        const dir = files.dirs.get(fileRetry);
        if (dir) dir.loaded = false;
        void load(fileRetry);
      } else if (has('data-file-more')) void load(fileMore, true);
      else if (has('data-file-copy')) {
        const entry = files.selected && entryOf(files.selected);
        if (entry) void copyFrom(button, entry.path);
      }
    });
    tree.addEventListener('keydown', event => {
      const current = event.target.closest('[data-file-row]');
      if (!current) return;
      const path = current.dataset.fileRow, {key} = event;
      const step = by => {
        const all = rows(), next = all[all.indexOf(current) + by];
        if (next) focusRow(next);
      };
      if (key === 'ArrowDown' || key === 'ArrowUp') step(key === 'ArrowDown' ? 1 : -1);
      else if (key === 'ArrowRight' && entryOf(path)?.kind === 'directory') {
        if (!files.expanded.has(path)) toggle(path);
        else step(1);
      } else if (key === 'ArrowLeft') {
        const up = parentOf(path);
        if (files.expanded.has(path)) toggle(path);
        else if (up && up.startsWith(root)) focusRow(rows().find(node => node.dataset.fileRow === up));
      } else if (key === 'Enter' || key === ' ') selectFile(path);
      else return;
      event.preventDefault();
    });
    files.setTitle = name => {
      title = name;
      paintTitle();
      if (!files.selected) paintDetail();
    };
    files.show = async path => {
      const folders = [];
      for (let up = parentOf(path); up.length > root.length && up.startsWith(root + '/'); up = parentOf(up)) folders.unshift(up);
      await load(root);
      for (const folder of folders) {
        if (files.dead) return;
        await load(folder);
        files.expanded.add(folder);
      }
      if (!files.dead) selectFile(path);
    };
    files.dispose = () => {
      files.dead = true;
      splitDispose?.();
    };
    paintTitle();
    paintDetail();
    void load(root);
    return files;
  }

  p.workspaceDispose = () => {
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
  };
  s.poll = load;
  s.repaint = () => { if (s.drag) s.pendingPaint = true; else paintNav(); };
  paint();
  void load();
}

function expertAgentsTick(p) {
  const s = p?.expertAgentsState;
  if (!s || s.dead || p.view !== 'expert_agents' || Date.now() - s.polledAt < 3000) return;
  void s.poll();
}
function expertAgentsRefreshRows() {
  if (xaScreen && !xaScreen.dead) void xaScreen.poll();
}
function expertAgentsRepaintRows() {
  if (xaScreen && !xaScreen.dead) xaScreen.repaint();
}
// false: the chat opens a tab instead.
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
  const relative = !path.startsWith('/') ? path : at >= 0 ? path.slice(at + '/operations/'.length) : '';
  if (!relative.startsWith(s.files.root + '/') || relative.split('/').includes('..')) return false;
  void s.files.show(relative);
  return true;
}
window.expertAgentsShowFile = expertAgentsShowFile;
