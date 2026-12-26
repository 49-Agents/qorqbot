T_VIEW_LABEL.explorer = 'Explorer';
T_VIEW_ICON.explorer = agentFilesIcon('subprojects');
// Unfinished Tasks last read, by scope ('' is Global), painted at once on the next mount.
const agentExplorerSnapshot = new Map();

// Divider for a .agfiles-layout: the list width is kept in localStorage under `key`, double-click resets it.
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
  let width = null, drag = null;
  try { const stored = Number.parseFloat(localStorage.getItem(key)); if (Number.isFinite(stored) && stored > 0) width = stored; } catch (_) {}
  const bounds = () => ({min: 200, max: Math.max(200, layout.clientWidth - 320)});
  const clamp = value => { const {min, max} = bounds(); return Math.min(max, Math.max(min, Math.round(value))); };
  const listWidth = () => list.getBoundingClientRect().width;
  const sync = () => {
    if (width === null) layout.style.removeProperty('--agfiles-list-w'); else layout.style.setProperty('--agfiles-list-w', clamp(width) + 'px');
    const {min, max} = bounds(), now = Math.round(listWidth());
    handle.style.left = (now - 3) + 'px';
    for (const [name, value] of [['min', min], ['max', max], ['now', now]]) handle.setAttribute(`aria-value${name}`, String(value));
  };
  const set = value => {
    width = value === null ? null : clamp(value);
    sync();
    try { if (width === null) localStorage.removeItem(key); else localStorage.setItem(key, String(width)); } catch (_) {}
  };
  const on = (type, listener) => handle.addEventListener(type, listener);
  on('pointerdown', event => {
    if (event.button > 0) return;
    event.preventDefault();
    drag = {x: event.clientX, w: listWidth()};
    try { handle.setPointerCapture(event.pointerId); } catch (_) {}
    handle.classList.add('dragging');
    layout.classList.add('agfiles-resizing');
  });
  on('pointermove', event => { if (drag) set(drag.w + event.clientX - drag.x); });
  const end = () => { drag = null; handle.classList.remove('dragging'); layout.classList.remove('agfiles-resizing'); };
  for (const type of ['pointerup', 'pointercancel', 'lostpointercapture']) on(type, end);
  on('dblclick', () => set(null));
  on('keydown', event => {
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') set(listWidth() + (event.key === 'ArrowLeft' ? -16 : 16));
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
  const kept = (() => {
    let read = null;
    try { read = JSON.parse(localStorage.getItem('qorqut.explorer.chart')); } catch (_) {}
    return {all: read?.all === true, places: {now: read?.places?.now || null, all: read?.places?.all || null}};
  })();
  const keep = () => { try { localStorage.setItem('qorqut.explorer.chart', JSON.stringify(kept)); } catch (_) {} };
  const s = {tasks: new Map(agentExplorerSnapshot), nodes: new Map(), cams: {...p.explorerState?.cams}, loaded: agentExplorerSnapshot.size > 0, done: 0, failed: 0,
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

  const board = explorerChart.board(part('.agexplorer-chart'), {
    pick: id => s.picked === id ? closeList() : openList(id),
    empty: () => { closeList(); found.hidden = true; },
    camera: (cam, byOwner) => { if (byOwner) s.cams[view()] = cam; fitButton.textContent = Math.round(cam.z * 100) + '%'; placeList(); },
    moved: () => {
      kept.places[view()] = Object.fromEntries([...board.places()].map(([id, at]) => [id, [at.x, at.y]]));
      keep();
      tidy.hidden = false;
      placeList();
    }});
  function paint({fit = false} = {}) {
    if (!live()) return;
    const every = explorerChart.model(chartProjects(), s.tasks), held = kept.places[view()];
    s.every = every;
    s.nodes = kept.all ? every : explorerChart.model(chartProjects(), s.tasks, {all: false});
    for (const button of shell.querySelectorAll('[data-view]')) button.setAttribute('aria-pressed', String(button.dataset.view === view()));
    tidy.hidden = !held;
    if (s.loaded && stage.clientWidth) {
      board.show(s.nodes, held ? explorerChart.settle(s.nodes, held) : explorerChart.places(s.nodes, {width: stage.clientWidth || 900, height: stage.clientHeight || 700}));
      if (fit || s.shown !== view()) { const cam = s.cams[view()]; if (cam && !fit) board.look(cam.x, cam.y, cam.z); else board.fit(); }
      s.shown = view();
    }
    note.innerHTML = !s.loaded ? `<span role="status">Loading… ${s.done ? `${s.done} of ${projects().length + 1}` : ''}</span>`
      : s.failed ? `<span role="alert">${s.failed === 1 ? 'One project' : s.failed + ' projects'} could not be read.</span> <button type="button" data-retry>Try again</button>`
      : s.nodes.size ? '' : '<span>Nothing is open. Choose Everything to see all projects.</span>';
    if (s.picked) { if (s.nodes.has(s.picked)) fillList(); else closeList(); }
    if (s.filter) paintFound();
  }

  async function readScope(scope, options) {
    const path = scope ? `/project/${encodeURIComponent(scope)}` : '/root', rows = [];
    let cursor = null;
    for (let page = 0; page < 10; page++) {
      const data = coreData(await post(`${path}/operations/tasks_list`, {snooze_filter: 'all', include_closed: false, limit: 100, ...options, ...(cursor ? {cursor} : {})}));
      rows.push(...(data.tasks || []));
      const next = data.next_cursor || null;
      if (!next || next === cursor) break;
      cursor = next;
    }
    return rows;
  }
  async function reload(only = null) {
    const generation = ++s.generation, scopes = ['', ...projects().map(project => project.slug)];
    const queue = scopes.filter(scope => !only || only.has(scope) || !s.tasks.has(scope)), wanted = queue.length, read = new Map();
    const current = () => live() && generation === s.generation;
    let failed = 0;
    for (const scope of queue) s.changed.delete(scope);
    s.reading = true;
    watch();
    await Promise.all(Array.from({length: Math.min(6, wanted)}, async () => {
      while (queue.length && current()) {
        const scope = queue.shift();
        try { read.set(scope, await readScope(scope)); }
        catch (_) { failed++; s.changed.add(scope); }
        if (!s.loaded && current()) { s.done = wanted - queue.length; paint(); }
      }
    }));
    if (!current()) return;
    s.reading = false;
    s.readAt = Date.now();
    s.tasks = new Map(scopes.filter(scope => read.has(scope) || s.tasks.has(scope)).map(scope => [scope, read.get(scope) || s.tasks.get(scope)]));
    s.failed = failed;
    s.loaded = true;
    for (const [id] of s.finished) if (read.has(id === 'global' ? '' : id.slice(2))) s.finished.delete(id);
    agentExplorerSnapshot.clear();
    for (const [scope, rows] of s.tasks) agentExplorerSnapshot.set(scope, rows);
    paint();
    changed();
  }
  function changed(scope) {
    if (scope !== undefined) s.changed.add(scope);
    if (s.timer || s.reading || s.open || !live() || !s.changed.size) return;
    s.timer = setTimeout(() => {
      s.timer = null;
      if (live() && !s.open && !s.reading) void reload(new Set(s.changed));
    }, Math.max(0, s.readAt + 20000 - Date.now()));
  }
  const watched = new Map();
  function watch() {
    if (typeof onChange !== 'function') return;
    for (const [scope, id] of [['', ''], ...projects().map(project => [project.slug, projectId(project)])]) if (!watched.has(scope)) watched.set(scope, onChange(['tasks'], id, () => changed(scope)));
  }

  function dueWords(task) {
    const due = task.due ? String(task.due).slice(0, 10) : '';
    if (!due) return '';
    const now = typeof sjToday === 'function' ? sjToday() : new Date().toISOString().slice(0, 10);
    const name = new Date(due + 'T12:00:00').toLocaleDateString('en-US', {month: 'short', day: 'numeric', ...(due.slice(0, 4) === now.slice(0, 4) ? {} : {year: 'numeric'})});
    return due === now ? 'due today' : due < now ? `overdue since ${name}` : `due ${name}`;
  }
  function taskRow(row, scope, where = '') {
    const {task} = row, status = task.work_status || task.status, closed = explorerChart.closed(task);
    const said = [closed ? task.status === 'cancelled' ? 'cancelled' : '' : dueWords(task), ['blocked', 'waiting'].includes(status) && !row.fold ? status : '', where].filter(Boolean).join(', ');
    const mark = task.task_type && !['task', 'story'].includes(task.task_type) && typeof taskTypeIcon === 'function' ? taskTypeIcon(task.task_type) : '';
    const ball = {working: 'in_progress', blocked: 'blocked', done: 'done', cancelled: 'cancelled'}[status] || 'white';
    return `<button type="button" class="agexplorer-row${row.under ? ' under' : ''}${closed ? ' agexplorer-done' : ''}" data-task="${esc(task.id)}" data-scope="${esc(scope)}">
      ${mark || `<span class="agexplorer-ball"><span class="ntball ntb-${ball}"><span class="ntdot"></span></span></span>`}
      <span class="agexplorer-words"><span class="agexplorer-text">${esc((row.own ? task.next_step || task.title : task.title) || 'Untitled task')}</span>${row.asks || said ? `<span class="agexplorer-said">${row.asks ? '<b class="agx-flag">Needs you</b>' : ''}${said ? `<small>${esc(said)}</small>` : ''}</span>` : ''}</span></button>`;
  }
  const taskRows = (rows, scope) => rows.map(row => taskRow(row, scope)).join('');
  function fold(name, rows, scope) {
    const open = s.folds.has(name);
    return `<button type="button" class="agexplorer-fold" data-fold="${name}" aria-expanded="${open}">${agentFilesIcon('chevron')}<span>${name}</span><small>${rows.length}</small></button>
      ${open ? taskRows(rows, scope) : ''}`;
  }
  function fillList() {
    const node = s.nodes.get(s.picked), scroll = list.querySelector('.agexplorer-rows')?.scrollTop || 0, focus = list.contains(document.activeElement) ? document.activeElement : null;
    const again = focus && ['task', 'fold', 'open', 'finished'].map(name => focus.dataset[name] !== undefined ? `[data-${name}="${CSS.escape(focus.dataset[name])}"]` : '').find(Boolean);
    const inFold = name => node.rows.filter(row => row.fold === name);
    const later = inFold('Later'), done = inFold('Done');
    const read = s.finished.get(node.id), isRead = Array.isArray(read), fetched = isRead && read.length;
    list.setAttribute('aria-label', node.title);
    list.innerHTML = `<header><h2>${esc(node.title)}</h2><p>${esc(node.sub)}</p>${node.kind === 'global' ? '' : `<button type="button" data-open="${esc(node.id)}">Open ${node.kind}</button>`}</header>
      <div class="agexplorer-rows">${taskRows(node.rows.filter(row => !row.fold), node.scope)}${later.length ? fold('Later', later, node.scope) : ''}${done.length ? fold('Done', done, node.scope) : ''}
        ${fetched ? fold('Done', read, node.scope) : ''}
        ${!node.rows.length && !fetched ? `<p class="agfiles-status">${isRead ? 'No tasks.' : 'No open tasks.'}</p>` : ''}
        ${node.kind !== 'story' && !isRead ? `<button type="button" class="agexplorer-fold" data-finished="" ${read === 'reading' ? 'disabled' : ''}>${agentFilesIcon('chevron')}<span>${read === 'reading' ? 'Loading…' : read === 'failed' ? 'Finished tasks could not be read. Try again' : 'Show finished'}</span></button>` : ''}</div>`;
    list.querySelector('.agexplorer-rows').scrollTop = scroll;
    if (again) list.querySelector(again)?.focus({preventScroll: true});
    placeList();
  }
  const placeList = () => { if (s.picked && !list.hidden) board.hang(list, s.picked); };
  function openList(id) {
    const node = s.nodes.get(id);
    if (!node) return;
    s.picked = id;
    s.folds = new Set(node.rows.length && node.rows.every(row => row.fold) ? [node.rows[0].fold] : []);
    found.hidden = true;
    list.hidden = false;
    list.replaceChildren();
    board.pick(id);
    fillList();
  }
  function closeList(focus = false) {
    if (!s.picked) return;
    if (focus) part(`[data-node="${CSS.escape(s.picked)}"]`)?.focus({preventScroll: true});
    s.picked = null;
    list.hidden = true;
    board.pick(null);
  }
  async function readFinished(id) {
    const node = s.nodes.get(id);
    if (!node || s.finished.get(id) === 'reading') return;
    s.finished.set(id, 'reading');
    fillList();
    const result = await readScope(node.scope, {parent_id: null, include_closed: true})
      .then(all => all.filter(explorerChart.closed).map(task => ({task, under: false, fold: 'Done', asks: false}))).catch(() => 'failed');
    if (!live()) return;
    s.finished.set(id, result);
    if (s.picked === id) { s.folds.add('Done'); fillList(); }
  }

  function paintFound() {
    const needle = s.filter.toLocaleLowerCase(), has = text => String(text || '').toLocaleLowerCase().includes(needle);
    const where = node => node.kind === 'global' ? '' : node.kind === 'story' ? `Story in ${node.scope ? projectPath(node.scope) : 'Global'}` : node.parent ? `Subproject of ${s.every.get(node.parent).title}` : 'Project';
    const rows = [...s.every.values()].filter(node => has(node.title)).map(node => {
      const under = where(node), icon = node.kind === 'global' ? agentFilesIcon('subprojects') : node.kind === 'story' ? taskTypeIcon('story') : agentFilesIcon('folder');
      return `<button type="button" class="agexplorer-row" data-go="${esc(node.id)}">${icon}<span class="agexplorer-words"><span class="agexplorer-text">${esc(node.title)}</span>${under ? `<span class="agexplorer-said"><small>${esc(under)}</small></span>` : ''}</span></button>`;
    });
    for (const [scope, tasks] of s.tasks) for (const task of tasks) if (task.task_type !== 'story' && has(task.title))
      rows.push(taskRow({task, under: false, fold: '', asks: explorerChart.asks(task)}, scope, scope ? projectPath(scope) : 'Global'));
    found.innerHTML = rows.slice(0, 40).join('') + (rows.length > 40 ? `<p class="agfiles-status">${rows.length - 40} more. Type more to narrow it down.</p>` : '')
      || `<p class="agfiles-status">${s.loaded ? 'No project or open task matches.' : 'Loading…'}</p>`;
  }
  function search(text) {
    s.filter = text;
    found.hidden = !text;
    if (!text) return;
    closeList();
    s.every ||= new Map();
    paintFound();
    found.scrollTop = 0;
  }
  function go(id) {
    found.hidden = true;
    if (!s.nodes.has(id)) { kept.all = true; keep(); paint(); }
    board.reveal(id, true);
    openList(id);
  }

  let workspace = null;
  function showRecord(open) { s.open = open; top.hidden = stage.hidden = open; recordHost.hidden = !open; }
  function reader() {
    if (workspace?.alive?.()) return workspace;
    recordHost.replaceChildren();
    const mount = document.createElement('div');
    mount.className = 'agexplorer-record-mount';
    recordHost.append(mount);
    return workspace = p.explorerWorkspace = recordWorkspaceMount(mount, {entry: 'explorer', independentChat: true,
      paired: p.workspaceRole === 'ordubashy' && typeof agfocusLeftChatReady === 'function' && agfocusLeftChatReady(),
      onPairedSource: (record, parentTable) => agfocusPairedSource(record, parentTable),
      visible: () => live() && _agpad === p && p.view === 'explorer' && !document.hidden,
      onClose: () => {
        workspace = p.explorerWorkspace = null;
        if (!live()) return;
        showRecord(false);
        paint();
        void reload();
      }});
  }
  async function openRecord(record) {
    if (!record || record.scopeMissing) { say('This record is unavailable.', {at: shell, error: true}); return false; }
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
  async function openReference(ref) {
    if (!ref?.type || !ref.id) return false;
    const {type, id, project_slug, project_name, label, resource_type, task_type} = ref;
    const record = rwRecordFromItem({source: {type, id, project_id: ref.project_id ?? null, project_slug, project_name, label, state: ref.state, resource_type, task_type}}, {can_thread: ref.can_thread});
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
    else if (data.fold) { if (!s.folds.delete(data.fold)) s.folds.add(data.fold); fillList(); }
    else if (data.finished !== undefined) void readFinished(s.picked);
    else if (data.open) openNode(data.open);
    else if (data.go) go(data.go);
    else if (data.task) void openTask(data.scope, data.task);
  });
  shell.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || recordHost.contains(event.target)) return;
    if (!found.hidden) { input.value = ''; search(''); input.focus(); } else if (s.picked) closeList(true); else return;
    event.preventDefault();
    event.stopPropagation();
  });
  input.addEventListener('input', () => search(input.value.trim()));
  input.addEventListener('focus', () => { if (s.filter && found.hidden) search(s.filter); });
  input.addEventListener('keydown', event => { if (event.key === 'Enter' && !found.hidden) { event.preventDefault(); found.querySelector('button')?.click(); } });

  const measure = () => stage.clientWidth + 'x' + stage.clientHeight;
  const resized = () => {
    const size = measure();
    if (!live() || !stage.clientWidth || size === s.size) return;
    const first = !s.size;
    s.size = size;
    if (s.loaded) paint({fit: !first && !kept.places[view()]});
  };
  const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(resized) : null;
  if (observer) observer.observe(stage); else window.addEventListener('resize', resized);

  const hooks = {agentWorkspacePairedUnavailable: source => workspace?.invalidate?.(source) ?? false,
    agentWorkspacePairedReference: ref => openReference(ref), agentWorkspacePairedClose: () => workspace?.close?.()};
  Object.assign(window, hooks);
  p.explorerCanLeave = async () => {
    if (!workspace?.isOpen?.() || !workspace.hasUnsaved?.()) return true;
    await workspace.close();
    return !workspace?.isOpen?.();
  };
  p.workspaceDispose = () => {
    p.explorerState = {cams: s.cams};
    s.closed = true;
    clearTimeout(s.timer);
    for (const stop of watched.values()) stop();
    if (observer) observer.disconnect(); else window.removeEventListener('resize', resized);
    workspace?.dispose?.();
    workspace = p.explorerWorkspace = null;
    p.explorerMount = p.explorerCanLeave = null;
    for (const [name, hook] of Object.entries(hooks)) if (window[name] === hook) delete window[name];
    host.classList.remove('agfiles-host');
  };

  s.size = measure();
  paint();
  void reload();
}
