// Expert agents: the owner's own sessions, each with a work folder, in a tab beside Ordubashy's chat. The nav is drawn
// with the Journal's classes (css/notes.css) and the work folder with the Files tab's (css/agent-files.css); this tab's few
// rules of its own are in css/expert-agents.css. The chat on the left belongs to another file: a click on a row calls
// window.expertAgentsOpenChat?.(session), and leaving the tab calls window.expertAgentsCloseChat?.().
const XA_ENDPOINT = '/root/expert-agents';
const XA_WORK_ROOT = 'expert-agents/work';
const XA_POLL_MS = 10000;              // GET /sessions again while the tab stays mounted
const XA_SELECTED_KEY = 'expert-agents:selected';
// The two draggable dividers of the tab: the session list's width, and the work folder's tree width (that one is
// kept by the Explorer's own list/reader split). Each area keeps a minimum width while the other gives way.
const XA_NAV_W = 220, XA_NAV_MIN = 160, XA_WORK_MIN = 240, XA_NAV_KEY = 'qorqut.expertAgents.navWidth';
const XA_WORK_KEY = 'qorqut.expertAgents.workWidth';

// The mounted tab, so the session's chat can ask for a fresh read of the rows once it has marked a reply seen.
let xaScreen = null;

T_VIEW_LABEL.expert_agents = 'Expert agents';
T_VIEW_ICON.expert_agents = aicon('zap', 'currentColor', 20);

// The session's state is the task ball's: the four states of its click cycle, and its picker without needs_input, which a
// task derives from its own input. The owner's state is never given to the model.
function xaStateLabel(state) { return T_LABEL[state] || state; }
function xaStateMenu() { return T_STATES.filter(state => state !== 'needs_input'); }
// The row as the nav draws it. A session the model has not named yet reads as Untitled, as an untitled page does.
function expertAgentsRowModel(row) {
  const name = String(row?.name || '').trim(), summary = String(row?.summary || '').replace(/\s+/g, ' ').trim();
  return {id: String(row?.id || ''), classId: String(row?.class || ''), name: name || 'Untitled', summary,
    state: T_LABEL[row?.state] ? row.state : T_ORDER[0], unread: row?.unread === true};
}
function expertAgentsBallNext(state) {
  const index = T_ORDER.indexOf(state);
  return index < 0 ? T_ORDER[0] : T_ORDER[(index + 1) % T_ORDER.length];
}
// What each save sends: the state ball's value, the owner's name, and a new chat's class with only the choices he made.
function expertAgentsStateBody(state) { return {state}; }
function expertAgentsNameBody(name) { return {name: String(name ?? '').trim()}; }
function expertAgentsCreateBody({classId, provider = '', name = ''} = {}) {
  const body = {class: String(classId || '')};
  if (provider) body.provider = String(provider);
  const chosen = String(name || '').trim();
  if (chosen) body.name = chosen;
  return body;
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
  // Never wider than the work folder it leaves: the same shape as the Explorer's split.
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
  const s = {sessions: [], selected: ls(XA_SELECTED_KEY) || '', loading: true, error: '',
    polledAt: 0, generation: 0, restored: false, files: null, dead: false};
  p.expertAgentsState = s;
  xaScreen = s;
  const shell = document.createElement('section');
  shell.className = 'xagents';
  shell.setAttribute('aria-label', 'Expert agents');
  shell.innerHTML = `<div class="nted">
    <div class="ntside xa-nav" id="xa-nav" aria-label="Expert sessions">
      <div class="ntsidectrl"><button id="xa-new" class="nticon ntnewpage xa-new" type="button" title="New chat" aria-label="New chat">${ICO_PLUS}</button></div>
      <div class="ntdivider"></div>
      <div class="ntlist" id="xa-list" aria-label="Expert sessions"></div>
      <div class="ntfoot" id="xa-foot"></div>
    </div>
    <div class="nteditor xa-work" id="xa-work" tabindex="-1"></div>
  </div>`;
  host.replaceChildren(shell);
  // The session list's width is the one this tab keeps; the work folder's tree width belongs to its own split.
  s.navSplit = expertAgentsNavSplit(shell.querySelector('.nted'), shell.querySelector('.xa-nav'));
  const list = shell.querySelector('#xa-list'), foot = shell.querySelector('#xa-foot'), work = shell.querySelector('#xa-work');
  const live = () => !s.dead && shell.isConnected;
  const sessionById = id => s.sessions.find(row => String(row.id) === String(id)) || null;

  // ---- the nav
  function rowHtml(row) {
    const model = expertAgentsRowModel(row), chosen = model.id === s.selected, label = xaStateLabel(model.state);
    return `<div class="ntrow xa-row${chosen ? ' on' : ''}" data-id="${esc(model.id)}" aria-current="${chosen}"${model.unread ? ' data-unread="true"' : ''}>
      <button class="ball ${esc(model.state)}" type="button" data-ball="${esc(model.id)}" title="Status: ${esc(label)}. Click to change it; right-click for all states." aria-label="Status: ${esc(label)}. Click to change it."><span class="core"></span></button>
      <span class="xa-text"><span class="ntrttl">${esc(model.name)}</span><span class="xa-sum">${esc(model.summary)}</span></span>
    </div>`;
  }
  function paintNav() {
    const focused = list.contains(document.activeElement) ? document.activeElement.closest('[data-id]')?.dataset.id || '' : '';
    const scroll = list.scrollTop;
    if (s.error) list.innerHTML = `<div class="ntfaint ntfaint-pad">${esc(s.error)}</div>`;
    else if (s.loading) list.innerHTML = '<div class="ntfaint ntfaint-pad">Loading sessions…</div>';
    else if (!s.sessions.length) list.innerHTML = '<div class="ntfaint ntfaint-pad">No sessions yet.</div>';
    else list.innerHTML = s.sessions.map(rowHtml).join('');
    foot.textContent = s.loading || s.error ? '' : `${s.sessions.length} ${s.sessions.length === 1 ? 'session' : 'sessions'}`;
    list.scrollTop = scroll;
    const again = focused && [...list.querySelectorAll('[data-id]')].find(row => row.dataset.id === focused);
    if (again) again.focus({ preventScroll: true });
  }
  async function load() {
    const generation = ++s.generation;
    s.polledAt = Date.now();
    try {
      const data = coreData(await api(`${XA_ENDPOINT}/sessions`));
      if (!live() || generation !== s.generation) return;
      s.sessions = Array.isArray(data.sessions) ? data.sessions : [];
      s.loading = false;
      s.error = '';
      if (s.selected && !sessionById(s.selected)) { s.selected = ''; ls(XA_SELECTED_KEY, ''); }
      paintNav();
      restoreOpen();
      paintWork();
      return;
    } catch (error) {
      if (!live() || generation !== s.generation) return;
      s.loading = false;
      s.error = uiFailure(error, { load: true });
    }
    paintNav();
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
    paintNav();
    paintWork();
    openChat(session);
  }
  async function setState(id, state) {
    const before = sessionById(id)?.state;
    if (before === undefined || before === state) return;
    const paint = value => { const row = sessionById(id); if (row) row.state = value; paintNav(); };
    paint(state);
    try {
      const answer = coreData(await post(`${XA_ENDPOINT}/sessions/${encodeURIComponent(id)}`, expertAgentsStateBody(state)));
      if (!live()) return;
      paint(answer?.state || state);
    } catch (error) {
      if (!live()) return;
      paint(before);
      toast(uiFailure(error));
    }
  }
  function stateMenu(ball, session) {
    const model = expertAgentsRowModel(session);
    dropdown(ball, xaStateMenu().map(state => ({ value: state, label: xaStateLabel(state) })),
      value => setState(model.id, value), model.state);
  }
  function renameFlow(session) {
    const model = expertAgentsRowModel(session);
    modal({
      title: 'Rename session', width: 420,
      body: `<input id="xa-namein" class="inp" type="text" value="${esc(String(session.name || ''))}" placeholder="Untitled" autocomplete="off" spellcheck="false">`,
      onOpen: el => el.querySelector('#xa-namein')?.select(),
      actions: [
        { label: 'Cancel', onClick: close => close() },
        { label: 'Save', primary: true, onClick: async (close, el) => {
          const name = el.querySelector('#xa-namein')?.value ?? '';
          close();
          try {
            const answer = coreData(await post(`${XA_ENDPOINT}/sessions/${encodeURIComponent(model.id)}`, expertAgentsNameBody(name)));
            if (!live()) return;
            const current = sessionById(model.id);
            if (current) current.name = String(answer?.name ?? name).trim();
            paintNav();
            paintWork();
          } catch (error) { toast(uiFailure(error)); }
        } },
      ],
    });
    const input = document.getElementById('xa-namein');
    if (input) input.onkeydown = event => {
      if (event.key !== 'Enter') return;
      event.preventDefault();
      document.querySelector('.modal .mfoot .primary')?.click();
    };
  }
  function archiveFlow(session) {
    const model = expertAgentsRowModel(session);
    modal({
      title: 'Archive session?',
      body: `<p>Archive “${esc(model.name)}”? It leaves this list; its work folder stays where it is.</p>`,
      actions: [
        { label: 'Cancel', onClick: close => close() },
        { label: 'Archive', primary: true, onClick: async close => {
          close();
          try {
            coreData(await post(`${XA_ENDPOINT}/sessions/${encodeURIComponent(model.id)}/archive`, {}));
          } catch (error) { toast(uiFailure(error)); return; }
          if (!live()) return;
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
  async function newChat() {
    let classes;
    try { classes = coreData(await api(`${XA_ENDPOINT}/classes`)); }
    catch (error) { toast(uiFailure(error, { load: true })); return; }
    if (!live()) return;
    const offered = Array.isArray(classes?.classes) ? classes.classes : [];
    if (!offered.length) { toast('No class is loaded for expert agents yet.'); return; }
    const providers = Array.isArray(classes?.providers) ? classes.providers : [];
    // The provider the owner uses for Ordubashy is preselected; the class and the optional name are his to choose.
    const chosen = String(classes?.default_provider || providers[0]?.id || '');
    modal({
      title: 'New chat', width: 460,
      body: `<div class="xa-form">
        <label class="xa-field"><span>Class</span><select id="xa-classin" class="inp">${offered.map(item =>
          `<option value="${esc(item.id)}">${esc(item.title || item.id)}</option>`).join('')}</select></label>
        ${providers.length ? `<label class="xa-field"><span>Provider</span><select id="xa-providerin" class="inp">${providers.map(item =>
          `<option value="${esc(item.id)}"${item.id === chosen ? ' selected' : ''}>${esc(item.name || item.id)}${item.ready === false ? ' (not ready)' : ''}</option>`).join('')}</select></label>` : ''}
        <label class="xa-field"><span>Name <small>(optional)</small></span><input id="xa-newin" class="inp" type="text" placeholder="The session names itself" autocomplete="off" spellcheck="false"></label>
      </div>`,
      actions: [
        { label: 'Cancel', onClick: close => close() },
        { label: 'Start', primary: true, onClick: async (close, el) => {
          const body = expertAgentsCreateBody({ classId: el.querySelector('#xa-classin')?.value,
            provider: el.querySelector('#xa-providerin')?.value || '', name: el.querySelector('#xa-newin')?.value || '' });
          close();
          try {
            const row = coreData(await post(`${XA_ENDPOINT}/sessions`, body));
            if (!live()) return;
            await load();
            if (!live() || !row?.id) return;
            if (!sessionById(row.id)) { s.sessions.unshift(row); paintNav(); }
            select(row.id);
          } catch (error) { toast(uiFailure(error)); }
        } },
      ],
    });
  }
  list.addEventListener('click', event => {
    const ball = event.target.closest?.('[data-ball]');
    if (ball) { event.stopPropagation(); const session = sessionById(ball.dataset.ball); if (session) setState(session.id, expertAgentsBallNext(expertAgentsRowModel(session).state)); return; }
    const row = event.target.closest?.('[data-id]');
    if (row && list.contains(row)) select(row.dataset.id);
  });
  list.addEventListener('contextmenu', event => {
    const ball = event.target.closest?.('[data-ball]');
    const session = sessionById(ball?.dataset.ball || event.target.closest?.('[data-id]')?.dataset.id);
    if (!session) return;
    event.preventDefault();
    if (ball) { stateMenu(ball, session); return; }
    ctxMenu(event.clientX, event.clientY, [
      { label: 'Rename', icon: ICO_PENCIL, onClick: () => renameFlow(session) },
      { label: 'Archive', icon: aicon('archive', 'currentColor', 16), onClick: () => archiveFlow(session) },
    ]);
  });
  shell.querySelector('#xa-new').onclick = () => newChat();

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
    const session = sessionById(s.selected);
    if (!session) {
      s.files?.dispose?.();
      s.files = null;
      work.replaceChildren(emptyWork());
      return;
    }
    const model = expertAgentsRowModel(session), root = `${XA_WORK_ROOT}/${model.classId}/${model.id}`;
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
      if (dir.error) html += `<div class="agfiles-status" role="alert">${esc(dir.error)} <button type="button" data-file-retry="${esc(path)}">Try again</button></div>`;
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
        navigator.clipboard.writeText(entry.path).then(() => toast('File path copied.'), () => toast('The path could not be copied.'));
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
  s.dispose = cleanup;
  s.poll = load;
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

function expertAgentsDispose(p) { p?.expertAgentsState?.dispose?.(); }