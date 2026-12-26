T_VIEW_LABEL.work = 'Work';
T_VIEW_ICON.work = agentFilesIcon('tasks');
// Last read rows by scope key ('' is Global, else a project slug), painted at once on the next mount.
const agentWorkSnapshot = {tasks: new Map(), routines: new Map()};
// The shared status controller (js/task-state.js) sees every row, so a read that is older than a click cannot undo it. The subtasks
// are copied: a change of status is written into them, and the answer they came with may be used again.
const agentWorkObserved = (scope, tasks) => (tasks || []).map(task => ({...task, ...taskStateObserve(scope || null, task),
  children: (task.children || []).map(child => ({...child})), children_has_more: task.children_has_more}));
const agentWorkRoutines = (scope, routines) => (routines || []).filter(routine => scope ? routine.scope !== 'global' : routine.scope === 'global');
// The open Tasks and the Routines of every scope ('*') or of one, in one read, as {tasks, routines} by scope key. A scope, or a part
// of one, that failed is left out. Null when this server does not have the read.
async function agentWorkRead(scope) {
  const data = await api(scope === '*' ? '/root/work' : `/root/work?project=${encodeURIComponent(scope)}`);
  if (data?.httpStatus === 404) return null;
  if (!Array.isArray(data?.scopes)) throw new Error('The tasks could not be read.');
  const read = {tasks: new Map(), routines: new Map()};
  for (const part of data.scopes) {
    const key = part.project || '';
    if (part.tasks?.status === 'ok') read.tasks.set(key, agentWorkObserved(key, part.tasks.rows));
    if (part.routines?.status === 'ok') read.routines.set(key, agentWorkRoutines(key, part.routines.rows));
  }
  return read;
}
function agentWorkKeep(read) {
  for (const name of ['tasks', 'routines']) for (const [scope, rows] of read[name]) agentWorkSnapshot[name].set(scope, rows);
}
// Read once when the start of the page has settled, so that the first press on Tasks paints at once too.
if (typeof pageStart !== 'undefined' && !embeddedAgentPane) pageStart.settled(function read() {
  if (document.hidden) { document.addEventListener('visibilitychange', read, {once: true}); return; }
  if (!agentWorkSnapshot.tasks.size) void agentWorkRead('*').then(read => { if (read && !agentWorkSnapshot.tasks.size) agentWorkKeep(read); }).catch(() => {});
});

function agentWorkCompare(a, b) {
  const {task: x} = a, {task: y} = b;
  if (!!x.due !== !!y.due) return x.due ? -1 : 1;
  if (x.due && x.due !== y.due) return x.due < y.due ? -1 : 1;
  return String(x.title || '').localeCompare(String(y.title || ''));
}

// Inside a Project record (embed = {host, scope: slug, project, open(record)}) there is no project picker or "New task",
// rows open through embed.open, and {refresh, dispose} is returned.
function agentWorkMount(p, embed = null) {
  if (embed) p = {workspaceRole: 'ordubashy'};
  else if (!agentPaneViewAllowed(p.workspaceRole, 'work')) return;
  const host = embed ? embed.host : $('#agpad-body', p.el);
  if (!host) return null;
  host.classList.add('agfiles-host');
  const saved = p.workState || {};
  const moving = ['needs_input', 'working', 'blocked', 'open'];
  const finished = status => status === 'done' || status === 'cancelled';
  const activeChildren = task => (task.children || []).filter(child => !finished(child.status));
  const keyOf = (scope, id) => `${scope}:${id}`;
  const titleOf = task => task.title || 'Untitled task';
  // scope: '*' is all projects. finished: {rows, next} by scope key, read only once that group is opened.
  const s = {scope: embed ? embed.scope : typeof saved.scope === 'string' ? saved.scope : '*', layout: saved.layout === 'board' ? 'board' : 'list',
    parkedOpen: !!saved.parkedOpen, expanded: new Set(saved.expanded || []), filter: (saved.search || '').toLocaleLowerCase(),
    tasks: new Map(), routines: new Map(), tasksLoaded: false, routinesLoaded: false, failed: 0, routinesFailed: 0,
    finishedOpen: false, finished: new Map(), finishedLoaded: false, finishedLoading: false, finishedFailed: 0, finishedRun: 0, workRun: 0, taskRun: 0, routineRun: 0, closed: false, generation: 0, open: false, scroll: 0};
  const shell = document.createElement('section');
  shell.className = 'agfiles agwork';
  shell.setAttribute('aria-label', embed ? 'Tasks' : 'Work');
  const layoutButton = (layout, label, icon, on) => `<button type="button" data-layout="${layout}" aria-pressed="${on}" title="${label}" aria-label="${label}">${agentFilesIcon(icon)}</button>`;
  shell.innerHTML = `<div class="agexplorer-top agwork-top">${searchField({placeholder: "Find a task", value: saved.search || ''})}
    ${embed ? '' : `<button type="button" class="picker agwork-scope" data-scope aria-haspopup="listbox"><span class="agwork-scope-name">All projects</span>${agentFilesIcon('chevron')}</button>`}
    <span class="seg agwork-layout" role="group" aria-label="Layout">${layoutButton('list', 'List', 'tasks', true)}${layoutButton('board', 'Board', 'board', false)}</span>
    ${embed ? '' : `<button type="button" class="btn-main agwork-new" data-new title="New task" aria-label="New task"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M5 12h14M12 5v14"/></svg><span class="agwork-new-word">New task</span></button>`}</div>
    <div class="agwork-body"></div>
    <section class="agwork-record" aria-label="Selected record" hidden></section>`;
  host.replaceChildren(shell);
  p.workMount = shell;
  const part = name => shell.querySelector(name);
  const top = part('.agwork-top'), body = part('.agwork-body'), recordHost = part('.agwork-record'), input = part('input[type=search]');
  const scrollBack = typeof agpadScrollBack === 'function' ? agpadScrollBack(body, saved.scroll) : () => {};
  const scopeButton = part('[data-scope]'), scopeName = part('.agwork-scope-name');
  const live = () => !s.closed && shell.isConnected;
  const projects = () => typeof workspaceProjects === 'function' ? workspaceProjects() : (state.projects || []);
  const projectOf = slug => (state.projects || []).find(project => project.slug === slug) || (embed?.project?.slug === slug ? embed?.project : null);
  const projectName = slug => slug ? projectOf(slug)?.name || slug : 'Global';
  if (!embed && s.scope !== '*' && s.scope !== '' && !projectOf(s.scope)) s.scope = '*';
  const scopes = () => s.scope === '*' ? ['', ...projects().map(project => project.slug)] : [s.scope];

  function paintControls() {
    if (scopeName) { scopeName.textContent = s.scope === '*' ? 'All projects' : projectName(s.scope); scopeButton.title = scopeName.textContent; }
    const create = part('[data-new]');
    if (create) { if (s.scope === '*') create.setAttribute('aria-haspopup', 'listbox'); else create.removeAttribute('aria-haspopup'); }
    for (const button of shell.querySelectorAll('[data-layout]')) button.setAttribute('aria-pressed', String(button.dataset.layout === s.layout));
  }

  // ---- reading. One read brings the Tasks and the Routines of every scope shown, and they are painted together.
  async function readWork(generation, background, only = null) {
    const current = runner(generation, 'workRun');
    let read = {tasks: new Map(), routines: new Map()};
    try { read = await agentWorkRead(s.scope); } catch (_) { /* every scope counts as failed */ }
    if (!current()) return;
    if (!read) { await readScopes(generation, background, only); return; }
    agentWorkKeep(read);
    const failed = {tasks: 0, routines: 0};
    for (const name of ['tasks', 'routines']) {
      const found = new Map();
      for (const scope of scopes()) {
        if (read[name].has(scope)) { found.set(scope, read[name].get(scope)); continue; }
        // What failed keeps the rows already shown for that scope.
        if (s[name].has(scope)) found.set(scope, s[name].get(scope));
        if (!background || !s[name].has(scope)) failed[name]++;
      }
      s[name] = found;
    }
    s.failed = failed.tasks; s.routinesFailed = failed.routines; s.tasksLoaded = s.routinesLoaded = true;
    paintBody(); ready();
  }
  // A server without that read: Tasks first, Routines after, scope by scope. The Task groups paint as soon as the Task reads end, and
  // only then are the Routines read (the last group), so the slower Routine reads never compete with the Task reads.
  async function readScopes(generation, background, only) {
    if (only !== 'routines') { await readTasks(generation, background); ready(); }
    if (only !== 'tasks') await readRoutines(generation, background);
  }
  const ready = () => { if (typeof uiSpeed !== 'undefined' && live() && s.tasksLoaded && !s.failed) uiSpeed.ready('tasks'); };
  const scopePath = scope => scope ? `/project/${encodeURIComponent(scope)}` : '/root';
  const tasksList = async (scope, options) => coreData(await post(`${scopePath(scope)}/operations/tasks_list`, {parent_id: null, snooze_filter: 'all', ...options}));
  async function pool(list, work, current) {
    const queue = [...list];
    await Promise.all(Array.from({length: Math.min(6, queue.length)}, async () => {
      while (queue.length && current()) await work(queue.shift());
    }));
  }
  const runner = (generation, counter) => {
    const run = ++s[counter];
    return () => live() && generation === s.generation && run === s[counter];
  };
  async function readTasks(generation, background) {
    const current = runner(generation, 'taskRun');
    const found = background ? new Map() : s.tasks;
    let failed = 0;
    await pool(scopes(), async scope => {
      const rows = [];
      try {
        let cursor = null;
        for (let page = 0; page < 10; page++) {
          const data = await tasksList(scope, {include_closed: false, limit: 100, ...(cursor ? {cursor} : {})});
          if (!current()) return;
          rows.push(...agentWorkObserved(scope, data.tasks));
          const next = data.next_cursor || null;
          if (!next || next === cursor) break;
          cursor = next;
        }
        found.set(scope, rows);
        agentWorkSnapshot.tasks.set(scope, rows);
        if (!background) paintSoon();
      } catch (_) {
        if (!current()) return;
        if (background && s.tasks.has(scope)) found.set(scope, s.tasks.get(scope)); else failed++;
      }
    }, current);
    if (!current()) return;
    s.tasks = found;
    s.failed = failed;
    s.tasksLoaded = true;
    paintBody();
  }
  async function readRoutines(generation, background) {
    const current = runner(generation, 'routineRun');
    if (!current()) return;
    const found = new Map();
    let failed = 0;
    if (!background) s.routines = found;
    await pool(scopes(), async scope => {
      try {
        const data = await api(`${scopePath(scope)}/routines`);
        if (!current()) return;
        found.set(scope, agentWorkRoutines(scope, data?.routines));
        agentWorkSnapshot.routines.set(scope, found.get(scope));
        if (!background) paintSoon();
      } catch (_) {
        if (!current()) return;
        if (background && s.routines.has(scope)) found.set(scope, s.routines.get(scope)); else failed++;
      }
    }, current);
    if (!current()) return;
    s.routines = found;
    s.routinesLoaded = true;
    s.routinesFailed = failed;
    paintBody();
  }
  async function readFinished(more = false) {
    const current = runner(s.generation, 'finishedRun');
    let failed = 0;
    s.finishedLoading = true;
    s.finishedFailed = 0;
    paintBody();
    const found = new Map(s.finished);
    await pool(more ? scopes().filter(scope => s.finished.get(scope)?.next) : scopes(), async scope => {
      const before = s.finished.get(scope) || null;
      try {
        const data = await tasksList(scope, {statuses: ['done', 'cancelled'], limit: 25, ...(more ? {cursor: before.next} : {})});
        if (!current()) return;
        const rows = agentWorkObserved(scope, data.tasks), ids = new Set(rows.map(task => task.id)), kept = (before?.rows || []).filter(task => !ids.has(task.id));
        found.set(scope, {rows: more ? [...kept, ...rows] : [...rows, ...kept], next: more || !before || before.rows.length <= 25 ? data.next_cursor || null : before.next});
      } catch (_) { if (current() && (more || !before)) failed++; }
    }, current);
    if (!current()) return;
    s.finished = found;
    s.finishedFailed = failed;
    s.finishedLoaded = true;
    s.finishedLoading = false;
    paintBody();
  }
  function reload(background = false) {
    const generation = ++s.generation;
    if (!background) {
      const list = scopes();
      const keep = from => new Map(list.filter(scope => from.has(scope)).map(scope => [scope, from.get(scope)]));
      s.tasks = keep(agentWorkSnapshot.tasks);
      // A status changed since then, on another screen, is what its row shows.
      for (const [scope, rows] of s.tasks) s.tasks.set(scope, agentWorkObserved(scope, rows));
      s.routines = keep(agentWorkSnapshot.routines);
      s.tasksLoaded = s.tasks.size === list.length;
      s.routinesLoaded = s.tasksLoaded && s.routines.size === list.length;
      s.failed = s.routinesFailed = 0;
      s.finished = new Map();
      s.finishedLoaded = false;
      background = s.tasksLoaded;
    }
    paintBody();
    ready();
    if (s.finishedOpen) void readFinished();
    void readWork(generation, background);
  }
  const tasksChanged = agentFilesPaced(() => {
    if (!live() || s.open) return;
    if (!s.tasksLoaded) return tasksChanged();
    void readWork(s.generation, true, 'tasks');
    if (s.finishedOpen) void readFinished();
  });
  const routinesChanged = agentFilesPaced(() => {
    if (!live() || s.open) return;
    if (!s.routinesLoaded) return routinesChanged();
    void readWork(s.generation, true, 'routines');
  });
  let unlisten = () => {};
  function listen() {
    unlisten();
    const project = s.scope && s.scope !== '*' ? projectOf(s.scope) : null, id = project ? project.id || project.project_id || null : null;
    const stops = [onChange(['tasks', 'signoffs'], id, tasksChanged), onChange(['jobs_routines'], id, routinesChanged)];
    unlisten = () => stops.forEach(stop => stop());
  }

  const matches = text => String(text || '').toLocaleLowerCase().includes(s.filter);
  const childHit = task => !!s.filter && activeChildren(task).some(child => matches(child.title));
  function entries() {
    const rows = [], seen = new Set();
    const add = (scope, task) => {
      const key = keyOf(scope, task.id);
      if (seen.has(key) || task.task_type === 'customer' || task.task_type === 'email') return;
      seen.add(key);
      const project = projectName(scope);
      if (s.filter && !matches(`${task.title || ''} ${s.scope === '*' ? project : ''}`) && !childHit(task)) return;
      rows.push({task, scope, project, group: finished(task.status) ? 'finished' : task.status === 'waiting' || taskSnoozed(task) ? 'parked' : moving.includes(task.status) ? task.status : 'open'});
    };
    for (const [scope, list] of s.tasks) for (const task of list) add(scope, task);
    for (const [scope, list] of s.finished) for (const task of list.rows) add(scope, task);
    return rows;
  }
  function routineRows() {
    const rows = [];
    for (const [scope, list] of s.routines) for (const routine of list)
      if (!s.filter || matches(routine.name)) rows.push({routine, scope, project: projectName(scope)});
    const next = routine => routine.next || '\uffff';
    return rows.sort(({routine: x}, {routine: y}) => ((x.status === 'paused') - (y.status === 'paused'))
      || (next(x) !== next(y) ? (next(x) < next(y) ? -1 : 1) : String(x.name || '').localeCompare(String(y.name || ''))));
  }
  function workerAvatars(task) {
    const ids = task.worker_ids || [];
    if (!ids.length) return '';
    const actors = [...(task.workers || []), ...(task.assignees || [])];
    const shown = ids.slice(0, 3).map(id => {
      const actor = actors.find(candidate => candidate.id === id) || {};
      const name = actor.display_name || actor.name || 'Unknown';
      return identityAvatar(actor.kind === 'agent' ? 'agent' : actor.kind === 'human' ? 'founder' : 'unknown', name, globalAgentProfile(id) || actor, 'Worker: ' + name, true);
    }).join('');
    return `<span class="task-workers" aria-label="Workers">${shown}${ids.length > 3 ? `<span class="task-assignee-more">+${ids.length - 3}</span>` : ''}</span>`;
  }
  function underTitle(task) {
    const snoozed = taskSnoozed(task) ? taskSnoozeLabel(task) : '';
    return (snoozed ? `<small class="task-snooze-label agwork-line">${esc(snoozed)}</small>` : '')
      + (task.status_line ? `<small class="task-snooze-label agwork-line agwork-said">${esc(task.status_line)}</small>` : '');
  }
  const projectLabel = ({project}) => s.scope === '*' ? `<small class="task-snooze-label agwork-project" title="${esc(project)}">${esc(project)}</small>` : '';
  const opens = task => `tabindex="0" role="button" aria-label="${esc(titleOf(task))}"${task.status_line ? ` title="${esc(task.status_line)}"` : ''}`;
  function subtaskChip(task) {
    const count = activeChildren(task).length;
    if (!count) return null;
    const plus = task.children_has_more ? '+' : '', word = count === 1 && !plus ? 'subtask' : 'subtasks';
    return {label: `${count}${plus} ${word}`, inner: `${esc(count + plus)}<span class="agwork-chip-word"> ${word}</span>`};
  }
  function marker(task, scope) {
    if (!taskShowsState(task)) return `<span class="task-type-marker">${taskTypeIcon(task.task_type)}</span>`;
    const status = task.status || 'open', saving = taskStateSnapshot(scope || null, task.id).pending;
    return `<button type="button" class="ball ${esc(status)}" data-state="${esc(keyOf(scope, task.id))}" aria-haspopup="listbox" aria-label="Status: ${esc(T_LABEL[status] || status)}. Change it"${saving ? ' data-saving="true" aria-busy="true"' : ''}><span class="core"></span></button>`;
  }
  const childRow = (child, scope) => `<article class="record-child-row" style="--record-depth:1" tabindex="0" role="button" data-task="${esc(keyOf(scope, child.id))}" aria-label="${esc(titleOf(child))}">
      <span class="record-child-marker">${taskShowsState(child) ? marker(child, scope) : taskTypeIcon(child.task_type)}</span><span class="record-child-head"><strong class="record-child-title">${esc(titleOf(child))}</strong></span></article>`;
  function listRow(entry) {
    const {task, scope} = entry, key = keyOf(scope, task.id), chip = subtaskChip(task), expanded = s.expanded.has(key) || childHit(task);
    const where = (task.due ? tDue(task) : '') + projectLabel(entry);
    return `<div class="trow agwork-row ${esc(task.status)}${entry.group === 'finished' ? ' off' : ''}" data-task="${esc(key)}" ${opens(task)}>${marker(task, scope)}
      <div class="agwork-main"><p class="ttl">${esc(titleOf(task))}</p>${underTitle(task)}</div>
      ${chip ? `<button type="button" class="task-chip" data-children="${esc(key)}" aria-expanded="${expanded}" aria-label="${esc(chip.label)}">${chip.inner}</button>` : ''}
      ${where ? `<span class="agwork-where">${where}</span>` : ''}${workerAvatars(task)}</div>`
      + (chip && expanded ? `<div class="record-child-list agwork-children">${activeChildren(task).map(child => childRow(child, scope)).join('')}</div>` : '');
  }
  function card(entry) {
    const {task, scope} = entry, chip = subtaskChip(task);
    const foot = projectLabel(entry) + (chip ? `<span class="task-chip">${chip.inner}</span>` : '') + (task.due ? tDue(task) : '') + workerAvatars(task);
    return `<article class="agwork-card" data-task="${esc(keyOf(scope, task.id))}" ${opens(task)}>
      <p class="ttl">${esc(titleOf(task))}</p>${underTitle(task)}${foot ? `<div class="agwork-card-foot">${foot}</div>` : ''}</article>`;
  }
  const section = (group, label, count, inside, extra = '', lead = '', cls = '') => `<section class="tsec${cls}" data-group="${group}"><div class="tsh">${lead}<h2>${esc(label)}</h2><span class="c">${count}</span>${extra}</div>${inside}</section>`;
  const rowList = rows => `<div class="tsi">${rows.map(listRow).join('')}</div>`;
  const showHide = (open, attr, what) => `<button type="button" class="agwork-fold" ${attr} aria-expanded="${open}" aria-label="${open ? 'Hide' : 'Show'} ${what}">${open ? 'Hide' : 'Show'}</button>`;
  function parkedGroup(rows) {
    if (!rows.length) return '';
    const open = s.parkedOpen || !!s.filter;
    return section('parked', 'Waiting or snoozed', rows.length, open ? rowList(rows) : '', s.filter ? '' : showHide(open, 'data-fold', 'waiting or snoozed'));
  }
  function finishedGroup(rows) {
    const open = s.finishedOpen, more = [...s.finished.values()].some(page => page.next);
    let inside = '';
    if (open) {
      if (rows.length) inside += rowList(rows);
      if (s.finishedFailed) inside += `<div class="agfiles-status" role="alert">Finished tasks could not be loaded${rows.length ? ' completely' : ''}. <button type="button" data-finished-retry>Try again</button></div>`;
      else if (!s.finishedLoaded) inside += '<div class="agfiles-status" role="status">Loading…</div>';
      else if (!rows.length) inside += `<p class="agfiles-status">${s.filter ? 'No finished task matches.' : 'Nothing finished yet.'}</p>`;
      if (more && s.finishedLoaded) inside += `<button type="button" class="agfiles-more" data-finished-more ${s.finishedLoading ? 'disabled' : ''}>Show more</button>`;
    }
    return section('finished', 'Finished', open && s.finishedLoaded ? rows.length + (more ? '+' : '') : '', inside, showHide(open, 'data-finished', 'finished'));
  }
  const routinesNote = shown => s.routinesFailed ? `<div class="agfiles-status" role="alert">${shown ? 'Some routines' : 'Routines'} could not be loaded. <button type="button" data-routines-retry>Try again</button></div>` : '';
  function routinesGroup(rows) {
    if (!rows.length) return routinesNote(false);
    const cards = rows.map(({routine, scope, project}) => {
      const next = routine.status === 'paused' ? 'Paused' : routine.scheduling_available === false ? routine.scheduling_unavailable_reason || 'Scheduling unavailable' : rtNext(routine.next);
      return `<article class="rtrow" data-routine="${esc(keyOf(scope, routine.id))}" tabindex="0" role="button" aria-label="${esc(routine.name)}">${rtScope(routine.scope)}<span class="rttitle" title="${esc(routine.name)}">${esc(routine.name)}</span>
        <div class="rtmeta" title="${esc(next)}">${esc(next)}${s.scope === '*' ? `<span class="sep">·</span>${esc(project)}` : ''}</div></article>`;
    }).join('');
    return section('routines', 'Routines', rows.length, `<div class="rtlist">${cards}</div>${routinesNote(true)}`);
  }

  let frame = 0, painted = null;
  const paintSoon = () => { frame ||= requestAnimationFrame(() => { frame = 0; paintBody(); }); };
  function paintBody() {
    if (!live()) return;
    const scroll = body.scrollTop, active = body.contains(document.activeElement) ? document.activeElement : null;
    const focus = active && ['task', 'routine', 'state', 'children', 'fold', 'finished', 'finished-more', 'retry', 'routines-retry']
      .map(name => [`data-${name}`, active.getAttribute(`data-${name}`)]).find(([, value]) => value !== null);
    let html = '', whole = null;
    if (!s.tasksLoaded && !s.tasks.size) whole = ['loading'];
    else {
      const all = entries(), rows = all.filter(entry => entry.group !== 'finished').sort(agentWorkCompare), routines = routineRows();
      const at = ({task}) => task.latest_completed_at || task.updated_at || '';
      const done = all.filter(entry => entry.group === 'finished')
        .sort((a, b) => at(a) !== at(b) ? (at(a) < at(b) ? 1 : -1) : String(a.task.title || '').localeCompare(String(b.task.title || '')));
      const group = name => rows.filter(entry => entry.group === name);
      if (s.failed) html += `<div class="agfiles-status" role="alert">${s.failed === 1 ? 'One project' : s.failed + ' projects'} could not be loaded. <button type="button" data-retry>Try again</button></div>`;
      if (!rows.length && !routines.length) {
        if (!s.tasksLoaded || !s.routinesLoaded) whole = s.failed ? null : ['loading'];
        else if (s.filter) whole = done.length && s.finishedOpen ? null : ['empty', 'Nothing matches.'];
        else if (!s.failed && !s.routinesFailed) whole = ['empty', 'No active work here.'];
      } else {
        const column = status => {
          const cards = group(status);
          return section(status, T_LABEL[status], cards.length, `<div class="tsi">${cards.map(card).join('') || '<p class="agfiles-status">No tasks.</p>'}</div>`, '', `<span class="sdot ${status}"></span>`, ' agwork-column');
        };
        const listed = status => { const found = group(status); return found.length ? section(status, T_LABEL[status], found.length, rowList(found)) : ''; };
        html += s.layout === 'board' ? `<div class="agwork-board">${moving.map(column).join('')}</div>` : moving.map(listed).join('');
        html += parkedGroup(group('parked'));
      }
      html += routinesGroup(routines);
      if (s.tasksLoaded && whole?.[0] !== 'loading') html += finishedGroup(done);
    }
    const next = JSON.stringify(whole) + html;
    if (next === painted) return;
    painted = next;
    body.innerHTML = html;
    if (whole) body.prepend(stateBlock(whole[0], whole[1]));
    body.scrollTop = scroll;
    scrollBack();
    if (focus) [...body.querySelectorAll(`[${focus[0]}]`)].find(node => node.getAttribute(focus[0]) === focus[1])?.focus({preventScroll: true});
  }

  let workspace = null;
  function showRecord(open) {
    s.open = open;
    top.hidden = body.hidden = open;
    recordHost.hidden = !open;
    if (!open) body.scrollTop = s.scroll;
  }
  function reader() {
    if (workspace?.alive?.()) return workspace;
    recordHost.replaceChildren();
    const mount = document.createElement('div');
    mount.className = 'agwork-record-mount';
    recordHost.append(mount);
    return workspace = p.workWorkspace = recordWorkspaceMount(mount, {entry: 'work', independentChat: true,
      paired: p.workspaceRole === 'ordubashy' && typeof agfocusLeftChatReady === 'function' && agfocusLeftChatReady(),
      onPairedSource: (record, parentTable) => agfocusPairedSource(record, parentTable),
      visible: () => live() && _agpad === p && p.view === 'work' && !document.hidden,
      onClose: () => {
        workspace = p.workWorkspace = null;
        if (!live()) return;
        showRecord(false);
        reload(true);
      }});
  }
  const loaded = scope => [...(s.tasks.get(scope) || []), ...(s.finished.get(scope)?.rows || [])];
  function findTask(scope, id) {
    for (const task of loaded(scope)) {
      if (task.id === id) return task;
      const child = (task.children || []).find(candidate => candidate.id === id);
      if (child) return child;
    }
    return null;
  }
  function recordOf(scope, source, canThread) {
    const project = scope ? projectOf(scope) : null;
    return rwRecordFromItem({source: {...source, project_id: project ? project.id || project.project_id || project.slug : null,
      ...(project ? {project_slug: project.slug, project_name: project.name} : {})}}, {can_thread: canThread});
  }
  async function openRecord(record) {
    if (!record || record.scopeMissing) { say('This record is unavailable.', {at: shell, error: true}); return false; }
    if (embed) return (await embed.open(record)) !== false;
    if (!s.open) s.scroll = body.scrollTop;
    showRecord(true);
    const opened = await reader().open(record, {root: true});
    if (!live()) return false;
    if (opened === false && !workspace?.isOpen?.()) { showRecord(false); return false; }
    return opened !== false;
  }
  const splitKey = key => { const at = key.indexOf(':'); return [key.slice(0, at), key.slice(at + 1)]; };
  function taskRecord(node) {
    const [scope, id] = splitKey(node.dataset.task), task = findTask(scope, id) || {};
    return recordOf(scope, {type: 'task', id, label: titleOf(task), task_type: task.task_type || 'task', state: task.status}, true);
  }
  function select(node) {
    if (node.dataset.task) void openRecord(taskRecord(node));
    else {
      const [scope, id] = splitKey(node.dataset.routine);
      const routine = (s.routines.get(scope) || []).find(row => row.id === id);
      void openRecord(recordOf(scope, {type: 'routine', id, label: routine?.name || 'Routine', resource_type: 'routines', state: routine?.status}, false));
    }
  }
  async function openReference(ref) {
    if (!ref?.type || !ref.id) return false;
    const {type, id, project_slug, project_name, label, resource_type, task_type} = ref;
    const record = rwRecordFromItem({source: {type, id, project_id: ref.project_id ?? null, project_slug, project_name, label, state: ref.state, resource_type, task_type}}, {can_thread: ref.can_thread});
    return !record || record.scopeMissing ? false : openRecord(record);
  }

  function openStates(button) {
    const [scope, id] = splitKey(button.dataset.state), task = findTask(scope, id);
    if (!task) return;
    const current = task.work_status ?? task.status;
    dropdown(button, T_STATES.filter(value => value !== 'needs_input').map(value => ({value, label: T_LABEL[value],
      html: `<span class="towner">${tDotHtml(value)}<span class="tn">${T_LABEL[value]}</span></span>`})),
    next => { if (next !== current) void setState(scope, task, next, current); }, current);
  }
  async function setState(scope, task, next, before) {
    const {task: now, error} = await taskStateSet(scope || null, task, next);
    if (!live()) return;
    if (error) return say(error.message || 'The status was not changed.', {at: shell, error: true});
    if (before !== undefined && finished(now?.status) && !finished(before))
      say(`“${titleOf(task)}” is ${next === 'done' ? 'done' : 'cancelled'}.`, {at: shell, action: {label: 'Undo', run: () => setState(scope, task, before)}});
  }
  const unwatch = taskStateSubscribe((scope, id, snapshot) => {
    const status = snapshot?.task?.status;
    if (!status || !live()) return;
    let found = false;
    for (const task of loaded(scope || '')) {
      if (task.id === id) { Object.assign(task, snapshot.task, {children: task.children, children_has_more: task.children_has_more}); found = true; }
      for (const child of task.children || []) if (child.id === id) { child.status = status; found = true; }
    }
    if (found) paintSoon();
  });

  const projectItems = () => projects().map(project => ({value: project.slug, label: typeof workspaceProjectLabel === 'function' ? workspaceProjectLabel(project) : project.name || project.slug}));
  async function createTask(scope) {
    const project = scope ? projectOf(scope) : null;
    if (scope && !project) return say('This project is unavailable.', {at: shell, error: true});
    const session = await (project ? taskCreateProjectOpen({project_slug: project.slug, project_id: project.id ?? project.project_id, initial: {}}) : window.taskOpenGlobalCreate());
    session?.onDispose?.(() => {
      const chose = !!document.activeElement?.closest?.('.ttab');
      setTimeout(() => { if (!chose && _agpad === p && p.view === 'focus' && !p.surface) agpadSetView(p, 'work'); });
    });
  }

  shell.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (button && !button.disabled && shell.contains(button) && !recordHost.contains(button)) {
      const has = name => button.hasAttribute(`data-${name}`);
      if (has('layout')) { s.layout = button.dataset.layout; paintControls(); return paintBody(); }
      if (has('scope')) return dropdown(button, [{value: '*', label: 'All projects'}, {value: '', label: 'Global'}, ...projectItems()], value => {
        if (value === s.scope) return;
        s.scope = value;
        paintControls();
        body.scrollTop = 0;
        listen();
        reload(false);
      }, s.scope);
      if (has('new')) return s.scope !== '*' ? void createTask(s.scope) : dropdown(button, [{value: '', label: 'Global'}, ...projectItems()], scope => void createTask(scope), null, {noCheck: true});
      if (has('state')) return openStates(button);
      if (has('fold')) { s.parkedOpen = !s.parkedOpen; return paintBody(); }
      if (has('retry')) return reload(false);
      if (has('routines-retry')) { s.routinesFailed = 0; paintBody(); return void readWork(s.generation, true, 'routines'); }
      if (has('finished')) { s.finishedOpen = !s.finishedOpen; return s.finishedOpen ? void readFinished() : paintBody(); }
      if (has('finished-retry')) return void readFinished();
      if (has('finished-more')) return void readFinished(true);
      if (has('children')) { const key = button.dataset.children; if (!s.expanded.delete(key)) s.expanded.add(key); return paintBody(); }
    }
    const target = event.target.closest('[data-task],[data-routine]');
    if (target && body.contains(target)) select(target);
  });
  // The press itself starts the read of the Task that it is about to open.
  body.addEventListener('pointerdown', event => {
    const node = event.button || event.target.closest('button') ? null : event.target.closest('[data-task]');
    if (node) rwTaskPress(taskRecord(node));
  });
  body.addEventListener('keydown', event => {
    const {target, key} = event;
    if (!target.matches?.('[data-task],[data-routine]') || (key !== 'Enter' && key !== ' ')) return;
    event.preventDefault();
    select(target);
  });
  input.addEventListener('input', event => { s.filter = event.target.value.trim().toLocaleLowerCase(); paintBody(); });

  const hooks = {agentWorkspacePairedUnavailable: source => workspace?.invalidate?.(source) ?? false,
    agentWorkspacePairedReference: ref => openReference(ref), agentWorkspacePairedClose: () => workspace?.close?.()};
  if (!embed) Object.assign(window, hooks);
  p.workCanLeave = async () => {
    if (!workspace?.isOpen?.() || !workspace.hasUnsaved?.()) return true;
    await workspace.close();
    return !workspace?.isOpen?.();
  };
  p.workspaceDispose = () => {
    p.workState = {scope: s.scope, layout: s.layout, parkedOpen: s.parkedOpen, expanded: [...s.expanded], search: input.value.trim(), scroll: s.open ? s.scroll : body.scrollTop};
    s.closed = true;
    unlisten();
    unwatch();
    tasksChanged.stop();
    routinesChanged.stop();
    workspace?.dispose?.();
    workspace = p.workWorkspace = null;
    p.workMount = p.workCanLeave = null;
    for (const [name, hook] of Object.entries(hooks)) if (window[name] === hook) delete window[name];
    host.classList.remove('agfiles-host');
  };

  paintControls();
  listen();
  reload(false);
  return embed ? {refresh: () => reload(true), dispose: () => p.workspaceDispose()} : null;
}
