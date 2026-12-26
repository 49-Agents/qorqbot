// The Explorer: the operational layer as one read-only chart. Every Project, subproject and Story is a node under the one it
// belongs to (js/explorer-chart.js); a click drops down its Tasks, and a Task opens the existing record reader
// (js/record-workspace.js) in place of the chart. The chart is drawn from `tasks_list` alone and reads again quietly when Tasks change.
T_VIEW_LABEL.explorer = 'Explorer';
T_VIEW_ICON.explorer = agentFilesIcon('subprojects');

const AGEXPLORER_PAGE = 100, AGEXPLORER_MAX_PAGES = 10, AGEXPLORER_PARALLEL = 6, AGEXPLORER_FOUND = 40;
const AGEXPLORER_QUIET_MS = 20000;      // a busy day changes Tasks all the time: the chart reads again at most this often
const AGEXPLORER_KEY = 'qorqut.explorer.chart';
// A Task's status as the shared status ball (css/status-ball.css) shows it.
const AGEXPLORER_BALL = {open: 'white', working: 'in_progress', blocked: 'blocked', waiting: 'white', needs_input: 'white', done: 'done', cancelled: 'cancelled'};
// The unfinished Tasks last read, by scope ('' for Global), kept for the page's life: the tab paints at once and then reads again.
const agentExplorerSnapshot = new Map();

const AGEXPLORER_LIST_MIN = 200, AGEXPLORER_READER_MIN = 320, AGEXPLORER_SPLIT_STEP = 16;
// A draggable divider between the list and the reader of a `.agfiles-layout`, for Settings and an Expert agent's work folder. The width
// is kept in localStorage under `key`; double-click resets it.
function agentSplitMount(layout, key) {
  const list = layout.firstElementChild;
  if (!list) return () => {};
  const handle = document.createElement('div');
  handle.className = 'agfiles-split';
  handle.setAttribute('role', 'separator');
  handle.setAttribute('aria-orientation', 'vertical');
  handle.setAttribute('aria-label', 'Resize list');
  handle.tabIndex = 0;
  layout.appendChild(handle);
  let width = null;
  try { const n = Number.parseFloat(localStorage.getItem(key)); if (Number.isFinite(n) && n > 0) width = n; } catch (_) { /* Works without storage. */ }
  const bounds = () => { const total = layout.clientWidth, min = AGEXPLORER_LIST_MIN; return {min, max: Math.max(min, total - AGEXPLORER_READER_MIN), total}; };
  const clamp = value => { const b = bounds(); return Math.min(b.max, Math.max(b.min, Math.round(value))); };
  const sync = () => {
    if (width === null) layout.style.removeProperty('--agfiles-list-w'); else layout.style.setProperty('--agfiles-list-w', clamp(width) + 'px');
    const b = bounds(), now = Math.round(list.getBoundingClientRect().width);
    handle.style.left = (now - 3) + 'px';
    handle.setAttribute('aria-valuemin', String(b.min)); handle.setAttribute('aria-valuemax', String(b.max)); handle.setAttribute('aria-valuenow', String(now));
  };
  const save = () => { try { if (width === null) localStorage.removeItem(key); else localStorage.setItem(key, String(width)); } catch (_) { /* Works without storage. */ } };
  const set = value => { width = value === null ? null : clamp(value); sync(); save(); };
  let drag = null;
  handle.addEventListener('pointerdown', event => {
    if (event.button > 0) return;
    event.preventDefault();
    drag = {x: event.clientX, w: list.getBoundingClientRect().width};
    try { handle.setPointerCapture(event.pointerId); } catch (_) { /* Not every pointer can be captured. */ }
    handle.classList.add('dragging'); layout.classList.add('agfiles-resizing');
  });
  handle.addEventListener('pointermove', event => { if (drag) set(drag.w + event.clientX - drag.x); });
  const end = () => { drag = null; handle.classList.remove('dragging'); layout.classList.remove('agfiles-resizing'); };
  handle.addEventListener('pointerup', end); handle.addEventListener('pointercancel', end); handle.addEventListener('lostpointercapture', end);
  handle.addEventListener('dblclick', () => set(null));
  handle.addEventListener('keydown', event => {
    const base = list.getBoundingClientRect().width;
    if (event.key === 'ArrowLeft') set(base - AGEXPLORER_SPLIT_STEP);
    else if (event.key === 'ArrowRight') set(base + AGEXPLORER_SPLIT_STEP);
    else if (event.key === 'Home' || event.key === 'Escape') set(null);
    else return;
    event.preventDefault();
  });
  const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(sync) : null;
  if (observer) observer.observe(layout); else window.addEventListener('resize', sync);
  sync();
  return () => { observer?.disconnect(); window.removeEventListener('resize', sync); };
}

function agentExplorerMount(p) {
  if (!agentPaneViewAllowed(p.workspaceRole, 'explorer')) return;
  const host = $('#agpad-body', p.el);
  if (!host) return;
  host.classList.add('agfiles-host');
  // What this browser keeps: the view (what is open now, or everything) and, for each, the places of nodes the owner moved.
  const kept = (() => { try { const read = JSON.parse(localStorage.getItem(AGEXPLORER_KEY)); return {all: read?.all === true, places: {now: read?.places?.now || null, all: read?.places?.all || null}}; } catch (_) { return {all: false, places: {now: null, all: null}}; } })();
  const keep = () => { try { localStorage.setItem(AGEXPLORER_KEY, JSON.stringify(kept)); } catch (_) { /* Works without storage. */ } };
  const s = {tasks: new Map(agentExplorerSnapshot), nodes: new Map(), cams: {...(p.explorerState?.cams || {})}, loaded: agentExplorerSnapshot.size > 0, done: 0, failed: 0,
    picked: null, folds: new Set(), finished: new Map(), filter: '', open: false, closed: false, generation: 0, readAt: 0, reading: false, timer: null, changed: new Set(), shown: null, size: ''};
  const shell = document.createElement('section');
  shell.className = 'agfiles agexplorer';
  shell.setAttribute('aria-label', 'Explorer');
  shell.innerHTML = `<div class="agexplorer-top">${searchField({placeholder: 'Find a project or task'})}
      <span class="agexplorer-views" role="group" aria-label="Show"><button type="button" data-view="now">Open now</button><button type="button" data-view="all">Everything</button></span></div>
    <div class="agexplorer-board"><div class="agexplorer-list" role="dialog" data-chart-ignore hidden></div><div class="agexplorer-found" data-chart-ignore hidden></div>
      <div class="agexplorer-note" data-chart-ignore></div>
      <div class="agexplorer-zoom" data-chart-ignore><button type="button" data-tidy hidden>Tidy up</button><button type="button" data-zoom="out" aria-label="Smaller">−</button><button type="button" data-fit title="Show the whole chart" aria-label="Show the whole chart"></button><button type="button" data-zoom="in" aria-label="Larger">+</button></div>
      <div class="agexplorer-chart"></div></div>
    <section class="agexplorer-record" aria-label="Selected record" hidden></section>`;
  host.replaceChildren(shell);
  p.explorerMount = shell;
  const part = name => shell.querySelector(name);
  const top = part('.agexplorer-top'), stage = part('.agexplorer-board'), list = part('.agexplorer-list'), found = part('.agexplorer-found'), note = part('.agexplorer-note');
  const recordHost = part('.agexplorer-record'), input = part('input[type=search]'), tidy = part('[data-tidy]'), fitButton = part('[data-fit]');
  const live = () => !s.closed && shell.isConnected;
  const view = () => kept.all ? 'all' : 'now';
  const projects = () => typeof workspaceProjects === 'function' ? workspaceProjects() : (state.projects || []);
  const projectId = project => project.id || project.project_id || project.slug;
  const projectOf = slug => (state.projects || []).find(project => project.slug === slug) || null;
  const projectPath = slug => { const project = projectOf(slug); return !project ? slug : typeof workspaceProjectPath === 'function' ? workspaceProjectPath(project) : project.name || slug; };
  const chartProjects = () => projects().map(project => ({id: projectId(project), slug: project.slug, name: project.name || project.slug,
    parent: typeof workspaceProjectParent === 'function' ? workspaceProjectParent(project) : null}));

  // ---- the chart
  const board = explorerChart.board(part('.agexplorer-chart'), {
    pick: id => s.picked === id ? closeList() : openList(id),
    empty: () => { closeList(); if (!found.hidden) found.hidden = true; },
    camera: (cam, byOwner) => { if (byOwner) s.cams[view()] = cam; fitButton.textContent = Math.round(cam.z * 100) + '%'; placeList(); },
    moved: () => {
      // From the first move on, everything on this view stays where it stands.
      kept.places[view()] = Object.fromEntries([...board.places()].map(([id, at]) => [id, [at.x, at.y]]));
      keep(); tidy.hidden = false; placeList();
    }});
  const room = () => ({width: stage.clientWidth || 900, height: stage.clientHeight || 700});
  function paint({fit = false} = {}) {
    if (!live()) return;
    const every = explorerChart.model(chartProjects(), s.tasks), held = kept.places[view()];
    s.every = every;
    s.nodes = kept.all ? every : explorerChart.model(chartProjects(), s.tasks, {all: false});
    shell.querySelectorAll('[data-view]').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.view === view())));
    tidy.hidden = !held;
    if (s.loaded && stage.clientWidth) {
      board.show(s.nodes, held ? explorerChart.settle(s.nodes, held) : explorerChart.places(s.nodes, room()));
      // A read that comes in while the user looks at the chart leaves the view where it is.
      if (fit || s.shown !== view()) { const cam = s.cams[view()]; if (cam && !fit) board.look(cam.x, cam.y, cam.z); else board.fit(); }
      s.shown = view();
    }
    note.innerHTML = !s.loaded ? `<span role="status">Loading… ${s.done ? `${s.done} of ${projects().length + 1}` : ''}</span>`
      : s.failed ? `<span role="alert">${s.failed === 1 ? 'One project' : s.failed + ' projects'} could not be read.</span> <button type="button" data-retry>Try again</button>`
      : s.nodes.size ? '' : '<span>Nothing is open. Choose Everything to see all projects.</span>';
    if (s.picked) { if (s.nodes.has(s.picked)) fillList(); else closeList(); }
    if (s.filter) paintFound();
  }

  // ---- reading: every scope's unfinished Tasks, a few scopes at a time. A scope that fails keeps what it showed before.
  async function readScope(scope, options = {}) {
    const path = scope ? `/project/${encodeURIComponent(scope)}` : '/root', rows = [];
    let cursor = null;
    for (let page = 0; page < AGEXPLORER_MAX_PAGES; page++) {
      const data = coreData(await post(`${path}/operations/tasks_list`, {snooze_filter: 'all', include_closed: false, limit: AGEXPLORER_PAGE, ...options, ...(cursor ? {cursor} : {})}));
      rows.push(...(data.tasks || []));
      const next = data.next_cursor || null;
      if (!next || next === cursor) break;
      cursor = next;
    }
    return rows;
  }
  // All of them, or those in `only` and those never read.
  async function reload(only = null) {
    const generation = ++s.generation, scopes = ['', ...projects().map(project => project.slug)];
    const queue = scopes.filter(scope => !only || only.has(scope) || !s.tasks.has(scope)), wanted = queue.length, read = new Map();
    let failed = 0;
    for (const scope of queue) s.changed.delete(scope);
    s.reading = true;
    watch();
    await Promise.all(Array.from({length: Math.min(AGEXPLORER_PARALLEL, wanted)}, async () => {
      while (queue.length && live() && generation === s.generation) {
        const scope = queue.shift();
        try { read.set(scope, await readScope(scope)); }
        catch (_) { failed++; s.changed.add(scope); }
        if (!s.loaded && live() && generation === s.generation) { s.done = wanted - queue.length; paint(); }
      }
    }));
    // Only a read of everything begins while another one runs, and it covers this one.
    if (!live() || generation !== s.generation) return;
    s.reading = false; s.readAt = Date.now();
    s.tasks = new Map(scopes.filter(scope => read.has(scope) || s.tasks.has(scope)).map(scope => [scope, read.get(scope) || s.tasks.get(scope)]));
    s.failed = failed; s.loaded = true;
    for (const [id] of s.finished) if (read.has(id === 'global' ? '' : id.slice(2))) s.finished.delete(id);
    agentExplorerSnapshot.clear();
    for (const [scope, rows] of s.tasks) agentExplorerSnapshot.set(scope, rows);
    paint(); changed();
  }
  // Tasks changed in a scope, or it could not be read: read it again now, or as soon as the last read is old enough. Not while a record
  // covers the chart, whose end reads everything anyway.
  function changed(scope) {
    if (scope !== undefined) s.changed.add(scope);
    if (s.timer || s.reading || s.open || !live() || !s.changed.size) return;
    s.timer = setTimeout(() => {
      s.timer = null;
      if (live() && !s.open && !s.reading) void reload(new Set(s.changed));
    }, Math.max(0, s.readAt + AGEXPLORER_QUIET_MS - Date.now()));
  }
  const watched = new Map();
  function watch() {
    if (typeof onChange !== 'function') return;
    for (const [scope, id] of [['', ''], ...projects().map(project => [project.slug, projectId(project)])]) if (!watched.has(scope)) watched.set(scope, onChange(['tasks'], id, () => changed(scope)));
  }

  // ---- the list that drops down from a node
  const day = task => task.due ? String(task.due).slice(0, 10) : '';
  function dueWords(task) {
    const due = day(task);
    if (!due) return '';
    const now = typeof sjToday === 'function' ? sjToday() : new Date().toISOString().slice(0, 10);
    const name = new Date(due + 'T12:00:00').toLocaleDateString('en-US', {month: 'short', day: 'numeric', ...(due.slice(0, 4) === now.slice(0, 4) ? {} : {year: 'numeric'})});
    return due === now ? 'due today' : due < now ? `overdue since ${name}` : `due ${name}`;
  }
  function taskRow(row, scope, where = '') {
    const task = row.task, stage = task.work_status || task.status, words = row.own ? task.next_step || task.title : task.title;
    const said = [explorerChart.closed(task) ? task.status === 'cancelled' ? 'cancelled' : '' : dueWords(task), ['blocked', 'waiting'].includes(stage) && !row.fold ? stage : '', where].filter(Boolean).join(', ');
    const mark = task.task_type && !['task', 'story'].includes(task.task_type) && typeof taskTypeIcon === 'function' ? taskTypeIcon(task.task_type) : '';
    return `<button type="button" class="agexplorer-row${row.under ? ' under' : ''}${explorerChart.closed(task) ? ' agexplorer-done' : ''}" data-task="${esc(task.id)}" data-scope="${esc(scope)}">
      ${mark || `<span class="agexplorer-ball"><span class="ntball ntb-${AGEXPLORER_BALL[stage] || 'white'}"><span class="ntdot"></span></span></span>`}
      <span class="agexplorer-words"><span class="agexplorer-text">${esc(words || 'Untitled task')}</span>${row.asks || said ? `<span class="agexplorer-said">${row.asks ? '<b class="agx-flag">Needs you</b>' : ''}${said ? `<small>${esc(said)}</small>` : ''}</span>` : ''}</span></button>`;
  }
  function fold(name, rows, scope) {
    const open = s.folds.has(name);
    return `<button type="button" class="agexplorer-fold" data-fold="${name}" aria-expanded="${open}">${agentFilesIcon('chevron')}<span>${name}</span><small>${rows.length}</small></button>
      ${open ? rows.map(row => taskRow(row, scope)).join('') : ''}`;
  }
  function fillList() {
    const node = s.nodes.get(s.picked), scroll = list.querySelector('.agexplorer-rows')?.scrollTop || 0, focus = list.contains(document.activeElement) ? document.activeElement : null;
    const again = focus && ['task', 'fold', 'open', 'finished'].map(name => focus.dataset[name] !== undefined ? `[data-${name}="${CSS.escape(focus.dataset[name])}"]` : '').find(Boolean);
    const rows = node.rows.filter(row => !row.fold), later = node.rows.filter(row => row.fold === 'Later'), done = node.rows.filter(row => row.fold === 'Done');
    // A Story carries its finished Tasks; a Project's are read when they are asked for.
    const read = s.finished.get(node.id), ask = node.kind !== 'story' && !Array.isArray(read);
    list.setAttribute('aria-label', node.title);
    list.innerHTML = `<header><h2>${esc(node.title)}</h2><p>${esc(node.sub)}</p>${node.kind === 'global' ? '' : `<button type="button" data-open="${esc(node.id)}">Open ${node.kind}</button>`}</header>
      <div class="agexplorer-rows">${rows.map(row => taskRow(row, node.scope)).join('')}${later.length ? fold('Later', later, node.scope) : ''}${done.length ? fold('Done', done, node.scope) : ''}
        ${Array.isArray(read) && read.length ? fold('Done', read, node.scope) : ''}
        ${!node.rows.length && !(Array.isArray(read) && read.length) ? `<p class="agfiles-status">${Array.isArray(read) ? 'No tasks.' : 'No open tasks.'}</p>` : ''}
        ${ask ? `<button type="button" class="agexplorer-fold" data-finished="" ${read === 'reading' ? 'disabled' : ''}>${agentFilesIcon('chevron')}<span>${read === 'reading' ? 'Loading…' : read === 'failed' ? 'Finished tasks could not be read. Try again' : 'Show finished'}</span></button>` : ''}</div>`;
    list.querySelector('.agexplorer-rows').scrollTop = scroll;
    if (again) list.querySelector(again)?.focus({preventScroll: true});
    placeList();
  }
  // Below its node, or above it where there is more room; never over the edge.
  function placeList() {
    if (!s.picked || list.hidden) return;
    const box = board.boxOf(s.picked), w = stage.clientWidth, h = stage.clientHeight;
    if (!box) return;
    const wide = Math.min(360, w - 16), under = box.bottom + 8, low = h - 8 - under, high = box.top - 16;
    list.style.width = wide + 'px'; list.style.maxHeight = 'none';
    const tall = list.scrollHeight, down = low >= Math.min(200, tall) || low >= high, most = Math.max(140, Math.min(440, down ? low : high));
    list.style.maxHeight = most + 'px';
    list.style.left = Math.max(8, Math.min(w - wide - 8, box.x - wide / 2)) + 'px';
    list.style.top = Math.max(8, Math.min(h - 60, down ? under : box.top - 8 - Math.min(tall, most))) + 'px';
  }
  function openList(id) {
    if (!s.nodes.has(id)) return;
    const node = s.nodes.get(id);
    s.picked = id; s.folds = new Set(node.rows.length && node.rows.every(row => row.fold) ? [node.rows[0].fold] : []);
    found.hidden = true; list.hidden = false; list.replaceChildren();
    board.pick(id); fillList();
  }
  function closeList(focus = false) {
    if (!s.picked) return;
    if (focus) shell.querySelector(`[data-node="${CSS.escape(s.picked)}"]`)?.focus({preventScroll: true});
    s.picked = null; list.hidden = true; board.pick(null);
  }
  async function readFinished(id) {
    const node = s.nodes.get(id);
    if (!node || s.finished.get(id) === 'reading') return;
    s.finished.set(id, 'reading'); fillList();
    let result;
    try {
      const all = await readScope(node.scope, {parent_id: null, include_closed: true});
      result = all.filter(explorerChart.closed).map(task => ({task, under: false, fold: 'Done', asks: false}));
    } catch (_) { result = 'failed'; }
    if (!live()) return;
    s.finished.set(id, result);
    if (s.picked === id) { s.folds.add('Done'); fillList(); }
  }

  // ---- search, over what the chart was drawn from
  function paintFound() {
    const needle = s.filter.toLocaleLowerCase(), has = text => String(text || '').toLocaleLowerCase().includes(needle);
    const places = [...s.every.values()].filter(node => has(node.title)), tasks = [];
    for (const [scope, rows] of s.tasks) for (const task of rows) if (task.task_type !== 'story' && has(task.title)) tasks.push([scope, task]);
    const where = node => node.kind === 'global' ? '' : node.kind === 'story' ? `Story in ${node.scope ? projectPath(node.scope) : 'Global'}` : node.parent ? `Subproject of ${s.every.get(node.parent).title}` : 'Project';
    const rows = [...places.map(node => `<button type="button" class="agexplorer-row" data-go="${esc(node.id)}">${node.kind === 'global' ? agentFilesIcon('subprojects') : node.kind === 'story' ? taskTypeIcon('story') : agentFilesIcon('folder')}<span class="agexplorer-words"><span class="agexplorer-text">${esc(node.title)}</span>${where(node) ? `<span class="agexplorer-said"><small>${esc(where(node))}</small></span>` : ''}</span></button>`),
      ...tasks.map(([scope, task]) => taskRow({task, under: false, fold: '', asks: explorerChart.asks(task)}, scope, scope ? projectPath(scope) : 'Global'))];
    found.innerHTML = rows.slice(0, AGEXPLORER_FOUND).join('') + (rows.length > AGEXPLORER_FOUND ? `<p class="agfiles-status">${rows.length - AGEXPLORER_FOUND} more. Type more to narrow it down.</p>` : '')
      || `<p class="agfiles-status">${s.loaded ? 'No project or open task matches.' : 'Loading…'}</p>`;
  }
  function search(text) {
    s.filter = text;
    found.hidden = !text;
    if (!text) return;
    closeList(); s.every ||= new Map(); paintFound();
    found.scrollTop = 0;
  }
  function go(id) {
    found.hidden = true;
    if (!s.nodes.has(id)) { kept.all = true; keep(); paint(); }
    board.reveal(id, true); openList(id);
  }

  // ---- the record reader. It takes the chart's place while a record is open; closing it brings the chart back where it was.
  let workspace = null;
  const paired = () => p.workspaceRole === 'ordubashy' && typeof agfocusLeftChatReady === 'function' && agfocusLeftChatReady();
  function showRecord(open) { s.open = open; top.hidden = stage.hidden = open; recordHost.hidden = !open; }
  function reader() {
    if (workspace?.alive?.()) return workspace;
    recordHost.replaceChildren();
    const mount = document.createElement('div');
    mount.className = 'agexplorer-record-mount';
    recordHost.append(mount);
    workspace = p.explorerWorkspace = recordWorkspaceMount(mount, {entry: 'explorer', paired: paired(), independentChat: true,
      onPairedSource: (record, parentTable) => agfocusPairedSource(record, parentTable),
      visible: () => live() && _agpad === p && p.view === 'explorer' && !document.hidden,
      onClose: () => {
        workspace = p.explorerWorkspace = null;
        if (!live()) return;
        showRecord(false); paint(); void reload();
      }});
    return workspace;
  }
  async function openRecord(record) {
    if (!record || record.scopeMissing) { toast('This record is unavailable.'); return false; }
    showRecord(true);
    const opened = await reader().open(record, {root: true});
    if (!live()) return false;
    if (opened === false && !workspace?.isOpen?.()) { showRecord(false); return false; }
    return opened !== false;
  }
  function openTask(scope, id) {
    const rows = [...(s.tasks.get(scope) || []), ...[...s.finished.values()].filter(Array.isArray).flat().map(row => row.task)];
    const task = rows.find(row => row.id === id) || rows.flatMap(row => row.children || []).find(row => row.id === id) || {}, project = scope ? projectOf(scope) : null;
    return openRecord(rwRecordFromItem({source: {type: 'task', id, project_id: project ? projectId(project) : null,
      ...(project ? {project_slug: project.slug, project_name: project.name} : {}), label: task.title || 'Untitled task', task_type: task.task_type || 'task', state: task.status}}, {can_thread: true}));
  }
  function openNode(id) {
    const node = s.nodes.get(id);
    if (!node) return;
    if (node.kind === 'story') { void openTask(node.scope, node.task.id); return; }
    const key = projectId(projectOf(node.scope) || {slug: node.scope});
    void openRecord(rwRecordFromItem({source: {type: 'project', id: key, project_id: key, project_slug: node.scope, label: node.title}}, {can_thread: true}));
  }
  // A record named by the Chat area opens here too, whether or not it is on the chart.
  async function openReference(ref) {
    if (!ref?.type || !ref.id) return false;
    const record = rwRecordFromItem({source: {type: ref.type, id: ref.id, project_id: ref.project_id ?? null, project_slug: ref.project_slug,
      project_name: ref.project_name, label: ref.label, state: ref.state, resource_type: ref.resource_type, task_type: ref.task_type}}, {can_thread: ref.can_thread});
    return !record || record.scopeMissing ? false : openRecord(record);
  }

  shell.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || button.disabled || recordHost.contains(button)) return;
    const data = button.dataset;
    if (data.view) { kept.all = data.view === 'all'; keep(); closeList(); paint(); }
    else if (data.zoom) board.zoomBy(data.zoom === 'in' ? 1.2 : 1 / 1.2);
    else if (data.fit !== undefined) board.fit(true);
    else if (data.tidy !== undefined) { kept.places[view()] = null; keep(); closeList(); paint({fit: true}); }
    else if (data.retry !== undefined) void reload();
    else if (data.fold) { if (s.folds.has(data.fold)) s.folds.delete(data.fold); else s.folds.add(data.fold); fillList(); }
    else if (data.finished !== undefined) void readFinished(s.picked);
    else if (data.open) openNode(data.open);
    else if (data.go) go(data.go);
    else if (data.task) void openTask(data.scope, data.task);
  });
  shell.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || recordHost.contains(event.target)) return;
    if (!found.hidden) { input.value = ''; search(''); input.focus(); } else if (s.picked) closeList(true); else return;
    event.preventDefault(); event.stopPropagation();
  });
  input.addEventListener('input', () => search(input.value.trim()));
  input.addEventListener('focus', () => { if (s.filter && found.hidden) search(s.filter); });
  input.addEventListener('keydown', event => { if (event.key === 'Enter' && !found.hidden) { event.preventDefault(); found.querySelector('button')?.click(); } });

  // Another size of the pane: a chart nobody moved is laid out for it, and one that was moved keeps its places.
  const resized = () => {
    const size = stage.clientWidth + 'x' + stage.clientHeight;
    if (!live() || !stage.clientWidth || size === s.size) return;
    const first = !s.size;
    s.size = size;
    if (s.loaded) paint({fit: !first && !kept.places[view()]});
  };
  const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(resized) : null;
  if (observer) observer.observe(stage); else window.addEventListener('resize', resized);

  // The Chat area's thread header and a thread that has gone reach the reader through these, as they do in Focus.
  const pairedUnavailable = source => workspace?.invalidate?.(source) ?? false;
  const pairedReference = ref => openReference(ref);
  const pairedClose = () => workspace?.close?.();
  window.agentWorkspacePairedUnavailable = pairedUnavailable;
  window.agentWorkspacePairedReference = pairedReference;
  window.agentWorkspacePairedClose = pairedClose;
  // Leaving the Explorer asks before dropping unsaved edits in the open record.
  p.explorerCanLeave = async () => {
    if (!workspace?.isOpen?.() || !workspace.hasUnsaved?.()) return true;
    await workspace.close();
    return !workspace?.isOpen?.();
  };
  p.workspaceDispose = () => {
    p.explorerState = {cams: s.cams};
    s.closed = true;
    clearTimeout(s.timer); for (const stop of watched.values()) stop();
    if (observer) observer.disconnect(); else window.removeEventListener('resize', resized);
    workspace?.dispose?.(); workspace = p.explorerWorkspace = null;
    p.explorerMount = null; p.explorerCanLeave = null;
    if (window.agentWorkspacePairedUnavailable === pairedUnavailable) delete window.agentWorkspacePairedUnavailable;
    if (window.agentWorkspacePairedReference === pairedReference) delete window.agentWorkspacePairedReference;
    if (window.agentWorkspacePairedClose === pairedClose) delete window.agentWorkspacePairedClose;
    host.classList.remove('agfiles-host');
  };

  s.size = stage.clientWidth + 'x' + stage.clientHeight;
  paint();
  void reload();
}
