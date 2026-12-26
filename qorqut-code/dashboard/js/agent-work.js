// The Work tab: the active work (Tasks and Stories, plus Routines) in one view, for all projects or for one, grouped by status,
// as a List or a Board. A row's circle changes the Task's status with the Task page's own menu, "New task" opens the create form,
// and a row opens the existing record reader (js/record-workspace.js), as in the Explorer.
// The shell is the Explorer's (css/agent-files.css, css/agent-explorer.css); css/agent-work.css adds the few rules of its own.
// The same view also mounts inside a Project record's reader as its Tasks tab (js/record-workspace.js): agentWorkMount(null, embed)
// with embed = {host, scope: the project's slug, project, open(record)}. The project picker and "New task" are then absent, and a row
// opens through embed.open (the reader's own navigation, with Back) instead of the pane's reader.
T_VIEW_LABEL.work = 'Work';
T_VIEW_ICON.work = agentFilesIcon('tasks');

const AGWORK_PAGE = 100, AGWORK_MAX_PAGES = 10, AGWORK_PARALLEL = 6;
const AGWORK_MOVING = ['needs_input', 'working', 'blocked', 'open'];
const AGWORK_WORKERS_SHOWN = 3;
// The Finished group reads this many of each project's finished Tasks at a time.
const AGWORK_FINISHED_PAGE = 25;
const agentWorkFinished = status => status === 'done' || status === 'cancelled';
const agentWorkActiveChildren = task => (task.children || []).filter(child => !agentWorkFinished(child.status));
// Waiting or snoozed work is parked; everything else is moving.
const agentWorkParked = task => task.status === 'waiting' || taskSnoozed(task);
// The group a Task sits in: 'parked', or one of the four moving statuses. A status this view does not know counts as Open,
// so no active Task is ever left out of every group.
const agentWorkGroup = task => agentWorkParked(task) ? 'parked' : AGWORK_MOVING.includes(task.status) ? task.status : 'open';
// A due date first (earliest first), then the title.
function agentWorkCompare(a, b) {
  const x = a.task, y = b.task;
  if (!!x.due !== !!y.due) return x.due ? -1 : 1;
  if (x.due && y.due && x.due !== y.due) return x.due < y.due ? -1 : 1;
  return String(x.title || '').localeCompare(String(y.title || ''));
}
function agentWorkRoutineCompare(a, b) {
  const x = a.routine, y = b.routine;
  if ((x.status === 'paused') !== (y.status === 'paused')) return x.status === 'paused' ? 1 : -1;
  const nx = x.next || '￿', ny = y.next || '￿';
  if (nx !== ny) return nx < ny ? -1 : 1;
  return String(x.name || '').localeCompare(String(y.name || ''));
}
// The newest finished first.
const agentWorkFinishedAt = task => task.latest_completed_at || task.updated_at || '';
function agentWorkFinishedCompare(a, b) {
  const x = agentWorkFinishedAt(a.task), y = agentWorkFinishedAt(b.task);
  return x !== y ? (x < y ? 1 : -1) : String(a.task.title || '').localeCompare(String(b.task.title || ''));
}
// The scope key of a row is '' for Global or the project's slug; a row key is `${scope}:${id}`.
const agentWorkKey = (scope, id) => `${scope}:${id}`;
// What was last read, by scope key, kept for the page's life: the tab paints from it at once and then reads again quietly.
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

function agentWorkMount(p, embed = null) {
  if (embed) p = {workspaceRole: 'ordubashy'};
  else if (!agentPaneViewAllowed(p.workspaceRole, 'work')) return;
  const host = embed ? embed.host : $('#agpad-body', p.el);
  if (!host) return null;
  host.classList.add('agfiles-host');
  const saved = p.workState || {};
  // scope: '*' all projects, '' Global, or a project slug. tasks / routines: what was read, by scope key.
  // finished: the Finished group, by scope key as {rows, next}; it is read only once the group is opened.
  const s = {scope: embed ? embed.scope : typeof saved.scope === 'string' ? saved.scope : '*', layout: saved.layout === 'board' ? 'board' : 'list',
    parkedOpen: !!saved.parkedOpen, expanded: new Set(saved.expanded || []), filter: (saved.search || '').toLocaleLowerCase(),
    tasks: new Map(), routines: new Map(), tasksLoaded: false, routinesLoaded: false, failed: 0, routinesFailed: 0,
    finishedOpen: false, finished: new Map(), finishedLoaded: false, finishedLoading: false, finishedFailed: 0, finishedRun: 0, workRun: 0, taskRun: 0, routineRun: 0, closed: false, generation: 0, open: false, scroll: 0};
  const shell = document.createElement('section');
  shell.className = 'agfiles agwork';
  shell.setAttribute('aria-label', embed ? 'Tasks' : 'Work');
  shell.innerHTML = `<div class="agexplorer-top agwork-top">${searchField({placeholder: "Find a task", value: saved.search || ''})}
    ${embed ? '' : `<button type="button" class="picker agwork-scope" data-scope aria-haspopup="listbox"><span class="agwork-scope-name">All projects</span>${agentFilesIcon('chevron')}</button>`}
    <span class="seg agwork-layout" role="group" aria-label="Layout">
      <button type="button" data-layout="list" aria-pressed="true" title="List" aria-label="List">${agentFilesIcon('tasks')}</button>
      <button type="button" data-layout="board" aria-pressed="false" title="Board" aria-label="Board">${agentFilesIcon('board')}</button>
    </span>
    ${embed ? '' : `<button type="button" class="btn-main agwork-new" data-new title="New task" aria-label="New task"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M5 12h14M12 5v14"/></svg><span class="agwork-new-word">New task</span></button>`}</div>
    <div class="agwork-body"></div>
    <section class="agwork-record" aria-label="Selected record" hidden></section>`;
  host.replaceChildren(shell);
  p.workMount = shell;
  const top = shell.querySelector('.agwork-top'), body = shell.querySelector('.agwork-body'), recordHost = shell.querySelector('.agwork-record');
  const scrollBack = typeof agpadScrollBack === 'function' ? agpadScrollBack(body, saved.scroll) : () => {};
  const scopeButton = shell.querySelector('[data-scope]'), scopeName = shell.querySelector('.agwork-scope-name');
  // The embedded view's project may not be in the loaded project list under this slug; it is known from the record.
  const embedProject = embed?.project || null;
  const live = () => !s.closed && shell.isConnected;
  const projects = () => typeof workspaceProjects === 'function' ? workspaceProjects() : (state.projects || []);
  const projectOf = slug => (state.projects || []).find(project => project.slug === slug) || (embedProject?.slug === slug ? embedProject : null);
  const projectName = slug => slug ? projectOf(slug)?.name || slug : 'Global';
  if (!embed && s.scope !== '*' && s.scope !== '' && !projectOf(s.scope)) s.scope = '*';
  const scopes = () => s.scope === '*' ? ['', ...projects().map(project => project.slug)] : [s.scope];

  function paintControls() {
    if (scopeName) { scopeName.textContent = s.scope === '*' ? 'All projects' : projectName(s.scope); scopeButton.title = scopeName.textContent; }
    const create = shell.querySelector('[data-new]');
    if (create) { if (s.scope === '*') create.setAttribute('aria-haspopup', 'listbox'); else create.removeAttribute('aria-haspopup'); }
    shell.querySelectorAll('[data-layout]').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.layout === s.layout)));
  }

  // ---- reading. One read brings the Tasks and the Routines of every scope shown, and they are painted together.
  async function readWork(generation, background, only = null) {
    const run = ++s.workRun, current = () => live() && generation === s.generation && run === s.workRun;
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
  async function pool(list, work, current) {
    const queue = [...list];
    await Promise.all(Array.from({length: Math.min(AGWORK_PARALLEL, queue.length)}, async () => {
      while (queue.length && current()) await work(queue.shift());
    }));
  }
  async function readTasks(generation, background) {
    const run = ++s.taskRun, current = () => live() && generation === s.generation && run === s.taskRun;
    // A first read shows each scope's rows as they arrive; a quiet re-read swaps everything in at the end.
    const found = background ? new Map() : s.tasks;
    let failed = 0;
    await pool(scopes(), async scope => {
      const rows = [];
      try {
        let cursor = null;
        for (let page = 0; page < AGWORK_MAX_PAGES; page++) {
          const data = coreData(await post(`${scopePath(scope)}/operations/tasks_list`, {parent_id: null, snooze_filter: 'all', include_closed: false,
            limit: AGWORK_PAGE, ...(cursor ? {cursor} : {})}));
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
        // A quiet re-read that fails keeps the rows already shown for that scope.
        if (background && s.tasks.has(scope)) found.set(scope, s.tasks.get(scope)); else failed++;
      }
    }, current);
    if (!current()) return;
    s.tasks = found; s.failed = failed; s.tasksLoaded = true;
    paintBody();
  }
  async function readRoutines(generation, background) {
    const run = ++s.routineRun, current = () => live() && generation === s.generation && run === s.routineRun;
    if (!current()) return;
    const found = new Map();
    let failed = 0;
    if (!background) s.routines = found;
    await pool(scopes(), async scope => {
      try {
        const data = await api(scope ? `/project/${encodeURIComponent(scope)}/routines` : '/root/routines');
        if (!current()) return;
        found.set(scope, agentWorkRoutines(scope, data?.routines));
        agentWorkSnapshot.routines.set(scope, found.get(scope));
        if (!background) paintSoon();
      } catch (_) {
        if (!current()) return;
        // A quiet re-read that fails keeps the routines already shown for that scope.
        if (background && s.routines.has(scope)) found.set(scope, s.routines.get(scope)); else failed++;
      }
    }, current);
    if (!current()) return;
    s.routines = found; s.routinesLoaded = true; s.routinesFailed = failed;
    paintBody();
  }
  // The finished Tasks: the first page of each scope, or with `more` the next page of the scopes that have one. Reading the first
  // page again keeps the older pages already shown.
  async function readFinished(more = false) {
    const generation = s.generation, run = ++s.finishedRun, current = () => live() && generation === s.generation && run === s.finishedRun;
    let failed = 0;
    s.finishedLoading = true; s.finishedFailed = 0;
    paintBody();
    const found = new Map(s.finished);
    await pool(more ? scopes().filter(scope => s.finished.get(scope)?.next) : scopes(), async scope => {
      const before = s.finished.get(scope) || null;
      try {
        const data = coreData(await post(`${scopePath(scope)}/operations/tasks_list`, {parent_id: null, snooze_filter: 'all', statuses: ['done', 'cancelled'],
          limit: AGWORK_FINISHED_PAGE, ...(more ? {cursor: before.next} : {})}));
        if (!current()) return;
        const rows = agentWorkObserved(scope, data.tasks), ids = new Set(rows.map(task => task.id)), kept = (before?.rows || []).filter(task => !ids.has(task.id));
        found.set(scope, {rows: more ? [...kept, ...rows] : [...rows, ...kept], next: more || !before || before.rows.length <= AGWORK_FINISHED_PAGE ? data.next_cursor || null : before.next});
      } catch (_) { if (current() && (more || !before)) failed++; }
    }, current);
    if (!current()) return;
    s.finished = found; s.finishedFailed = failed; s.finishedLoaded = true; s.finishedLoading = false;
    paintBody();
  }
  // A background read keeps what is shown until the answer arrives, so nothing flashes "Loading…".
  function reload(background = false) {
    const generation = ++s.generation;
    if (!background) {
      // Scopes read earlier on this page paint at once from the snapshot; the read that follows is then a quiet one.
      const keep = (from, list) => new Map(list.filter(scope => from.has(scope)).map(scope => [scope, from.get(scope)]));
      const list = scopes();
      s.tasks = keep(agentWorkSnapshot.tasks, list);
      // A status changed since then, on another screen, is what its row shows.
      for (const [scope, rows] of s.tasks) s.tasks.set(scope, agentWorkObserved(scope, rows));
      s.routines = keep(agentWorkSnapshot.routines, list);
      s.tasksLoaded = s.tasks.size === list.length; s.routinesLoaded = s.tasksLoaded && s.routines.size === list.length; s.failed = 0; s.routinesFailed = 0;
      s.finished = new Map(); s.finishedLoaded = false;
      background = s.tasksLoaded;
    }
    paintBody();
    ready();
    if (s.finishedOpen) void readFinished();
    void readWork(generation, background);
  }
  // What agents and other screens change shows up by itself. While a record is open the list is hidden, and closing it reads again;
  // a change that lands during the first read waits for its turn.
  const tasksChanged = agentFilesPaced(() => {
    if (!live() || s.open) return;
    if (!s.tasksLoaded) { tasksChanged(); return; }
    void readWork(s.generation, true, 'tasks');
    if (s.finishedOpen) void readFinished();
  });
  const routinesChanged = agentFilesPaced(() => {
    if (!live() || s.open) return;
    if (!s.routinesLoaded) { routinesChanged(); return; }
    void readWork(s.generation, true, 'routines');
  });
  // One project's view hears that project's changes only; Global and "All projects" hear every change.
  let unlisten = () => {};
  function listen() {
    unlisten();
    const project = s.scope && s.scope !== '*' ? projectOf(s.scope) : null, id = project ? project.id || project.project_id || null : null;
    // Whether a Task needs the owner's input comes from its pending Signoffs, so their changes count too.
    const stops = [onChange(['tasks', 'signoffs'], id, tasksChanged), onChange(['jobs_routines'], id, routinesChanged)];
    unlisten = () => stops.forEach(stop => stop());
  }

  // ---- rows
  const needle = () => s.filter;
  const hasNeedle = text => String(text || '').toLocaleLowerCase().includes(needle());
  const childHit = task => !!needle() && agentWorkActiveChildren(task).some(child => hasNeedle(child.title));
  // Every Task read, with its present status: a Task finished here moves to Finished, one opened again there moves back.
  function entries() {
    const rows = [], seen = new Set();
    const add = (scope, task) => {
      const key = agentWorkKey(scope, task.id);
      if (seen.has(key) || task.task_type === 'customer' || task.task_type === 'email') return;
      seen.add(key);
      const project = projectName(scope);
      // The search reads what the row shows, and the titles of its subtasks: the project's name only where rows carry it.
      if (needle() && !hasNeedle(`${task.title || ''} ${s.scope === '*' ? project : ''}`) && !childHit(task)) return;
      rows.push({task, scope, project, group: agentWorkFinished(task.status) ? 'finished' : agentWorkGroup(task)});
    };
    for (const [scope, list] of s.tasks) for (const task of list) add(scope, task);
    for (const [scope, list] of s.finished) for (const task of list.rows) add(scope, task);
    return rows;
  }
  function routineRows() {
    const rows = [];
    for (const [scope, list] of s.routines) for (const routine of list) {
      if (needle() && !hasNeedle(routine.name)) continue;
      rows.push({routine, scope, project: projectName(scope)});
    }
    return rows.sort(agentWorkRoutineCompare);
  }
  function workerAvatars(task) {
    const ids = task.worker_ids || [];
    if (!ids.length) return '';
    const actors = [...(task.workers || []), ...(task.assignees || [])];
    const shown = ids.slice(0, AGWORK_WORKERS_SHOWN).map(id => {
      const actor = actors.find(candidate => candidate.id === id) || {};
      const name = actor.display_name || actor.name || 'Unknown';
      return identityAvatar(actor.kind === 'agent' ? 'agent' : actor.kind === 'human' ? 'founder' : 'unknown', name, globalAgentProfile(id) || actor, 'Worker: ' + name, true);
    }).join('');
    const more = ids.length > AGWORK_WORKERS_SHOWN ? `<span class="task-assignee-more">+${ids.length - AGWORK_WORKERS_SHOWN}</span>` : '';
    return `<span class="task-workers" aria-label="Workers">${shown}${more}</span>`;
  }
  // Under the title a snoozed Task says until when. The status line is the row's tooltip; a touch screen has none, so there it is
  // a small line under the title (css/agent-work.css).
  function underTitle(task) {
    const snoozed = taskSnoozed(task) ? taskSnoozeLabel(task) : '';
    return (snoozed ? `<small class="task-snooze-label agwork-line">${esc(snoozed)}</small>` : '')
      + (task.status_line ? `<small class="task-snooze-label agwork-line agwork-said">${esc(task.status_line)}</small>` : '');
  }
  const projectLabel = entry => s.scope === '*' ? `<small class="task-snooze-label agwork-project" title="${esc(entry.project)}">${esc(entry.project)}</small>` : '';
  const hint = task => task.status_line ? ` title="${esc(task.status_line)}"` : '';
  function chipText(task) {
    const count = agentWorkActiveChildren(task).length;
    if (!count) return null;
    const plus = task.children_has_more ? '+' : '';
    return {count: count + plus, word: count === 1 && !plus ? 'subtask' : 'subtasks', label: `${count}${plus} ${count === 1 && !plus ? 'subtask' : 'subtasks'}`};
  }
  const chipInner = chip => `${esc(chip.count)}<span class="agwork-chip-word"> ${chip.word}</span>`;
  // The circle opens the status menu. A Story has no status of its own and shows its type.
  function marker(task, scope) {
    if (!taskShowsState(task)) return `<span class="task-type-marker">${taskTypeIcon(task.task_type)}</span>`;
    const status = task.status || 'open', pending = taskStateSnapshot(scope || null, task.id).pending;
    return `<button type="button" class="ball ${esc(status)}" data-state="${esc(agentWorkKey(scope, task.id))}" aria-haspopup="listbox" aria-label="Status: ${esc(T_LABEL[status] || status)}. Change it"${pending ? ' data-saving="true" aria-busy="true"' : ''}><span class="core"></span></button>`;
  }
  function childRow(child, scope) {
    const title = child.title || 'Untitled task';
    return `<article class="record-child-row" style="--record-depth:1" tabindex="0" role="button" data-task="${esc(agentWorkKey(scope, child.id))}" aria-label="${esc(title)}">
      <span class="record-child-marker">${taskShowsState(child) ? marker(child, scope) : taskTypeIcon(child.task_type)}</span><span class="record-child-head"><strong class="record-child-title">${esc(title)}</strong></span></article>`;
  }
  function listRow(entry) {
    const {task, scope} = entry, key = agentWorkKey(scope, task.id), chip = chipText(task), expanded = s.expanded.has(key) || childHit(task);
    const where = (task.due ? tDue(task) : '') + projectLabel(entry);
    const title = task.title || 'Untitled task';
    return `<div class="trow agwork-row ${esc(task.status)}${entry.group === 'finished' ? ' off' : ''}" data-task="${esc(key)}" tabindex="0" role="button" aria-label="${esc(title)}"${hint(task)}>${marker(task, scope)}
      <div class="agwork-main"><p class="ttl">${esc(title)}</p>${underTitle(task)}</div>
      ${chip ? `<button type="button" class="task-chip" data-children="${esc(key)}" aria-expanded="${expanded}" aria-label="${esc(chip.label)}">${chipInner(chip)}</button>` : ''}
      ${where ? `<span class="agwork-where">${where}</span>` : ''}${workerAvatars(task)}</div>`
      + (chip && expanded ? `<div class="record-child-list agwork-children">${agentWorkActiveChildren(task).map(child => childRow(child, scope)).join('')}</div>` : '');
  }
  function card(entry) {
    const {task, scope} = entry, chip = chipText(task), title = task.title || 'Untitled task';
    const foot = projectLabel(entry) + (chip ? `<span class="task-chip">${chipInner(chip)}</span>` : '') + (task.due ? tDue(task) : '') + workerAvatars(task);
    return `<article class="agwork-card" data-task="${esc(agentWorkKey(scope, task.id))}" tabindex="0" role="button" aria-label="${esc(title)}"${hint(task)}>
      <p class="ttl">${esc(title)}</p>${underTitle(task)}${foot ? `<div class="agwork-card-foot">${foot}</div>` : ''}</article>`;
  }
  const heading = (label, count, extra = '', lead = '') => `<div class="tsh">${lead}<h2>${esc(label)}</h2><span class="c">${count}</span>${extra}</div>`;
  function parkedGroup(rows) {
    if (!rows.length) return '';
    const open = s.parkedOpen || !!s.filter;
    const fold = s.filter ? '' : `<button type="button" class="agwork-fold" data-fold aria-expanded="${open}" aria-label="${open ? 'Hide' : 'Show'} waiting or snoozed">${open ? 'Hide' : 'Show'}</button>`;
    return `<section class="tsec" data-group="parked">${heading('Waiting or snoozed', rows.length, fold)}${open ? `<div class="tsi">${rows.map(listRow).join('')}</div>` : ''}</section>`;
  }
  // Closed until the owner opens it; only then are the finished Tasks read.
  function finishedGroup(rows) {
    const open = s.finishedOpen, more = [...s.finished.values()].some(list => list.next);
    const fold = `<button type="button" class="agwork-fold" data-finished aria-expanded="${open}" aria-label="${open ? 'Hide' : 'Show'} finished">${open ? 'Hide' : 'Show'}</button>`;
    let inside = '';
    if (open) {
      if (rows.length) inside += `<div class="tsi">${rows.map(listRow).join('')}</div>`;
      if (s.finishedFailed) inside += `<div class="agfiles-status" role="alert">Finished tasks could not be loaded${rows.length ? ' completely' : ''}. <button type="button" data-finished-retry>Try again</button></div>`;
      else if (!s.finishedLoaded) inside += '<div class="agfiles-status" role="status">Loading…</div>';
      else if (!rows.length) inside += `<p class="agfiles-status">${s.filter ? 'No finished task matches.' : 'Nothing finished yet.'}</p>`;
      if (more && s.finishedLoaded) inside += `<button type="button" class="agfiles-more" data-finished-more ${s.finishedLoading ? 'disabled' : ''}>Show more</button>`;
    }
    return `<section class="tsec" data-group="finished">${heading('Finished', open && s.finishedLoaded ? rows.length + (more ? '+' : '') : '', fold)}${inside}</section>`;
  }
  const routinesNote = shown => s.routinesFailed ? `<div class="agfiles-status" role="alert">${shown ? 'Some routines' : 'Routines'} could not be loaded. <button type="button" data-routines-retry>Try again</button></div>` : '';
  function routinesGroup(rows) {
    if (!rows.length) return routinesNote(false);
    const withProject = s.scope === '*';
    return `<section class="tsec" data-group="routines">${heading('Routines', rows.length)}<div class="rtlist">${rows.map(({routine, scope, project}) => {
      const next = routine.status === 'paused' ? 'Paused' : routine.scheduling_available === false ? routine.scheduling_unavailable_reason || 'Scheduling unavailable' : rtNext(routine.next);
      return `<article class="rtrow" data-routine="${esc(agentWorkKey(scope, routine.id))}" tabindex="0" role="button" aria-label="${esc(routine.name)}">${rtScope(routine.scope)}<span class="rttitle" title="${esc(routine.name)}">${esc(routine.name)}</span>
        <div class="rtmeta" title="${esc(next)}">${esc(next)}${withProject ? `<span class="sep">·</span>${esc(project)}` : ''}</div></article>`;
    }).join('')}</div>${routinesNote(true)}</section>`;
  }

  // ---- painting
  // Answers that arrive together share one paint.
  let frame = 0, painted = null;
  const paintSoon = () => { frame ||= requestAnimationFrame(() => { frame = 0; paintBody(); }); };
  function paintBody() {
    if (!live()) return;
    const scroll = body.scrollTop;
    const active = body.contains(document.activeElement) ? document.activeElement : null;
    const focus = active ? ['data-task', 'data-routine', 'data-state', 'data-children', 'data-fold', 'data-finished', 'data-finished-more', 'data-retry', 'data-routines-retry'].map(name => [name, active.getAttribute(name)]).find(pair => pair[1] !== null) : null;
    // `whole` stands for the whole list: loading, or nothing to show.
    let html = '', whole = null;
    if (!s.tasksLoaded && !s.tasks.size) whole = ['loading'];
    else {
      const all = entries(), rows = all.filter(entry => entry.group !== 'finished').sort(agentWorkCompare), routines = routineRows();
      const finished = all.filter(entry => entry.group === 'finished').sort(agentWorkFinishedCompare);
      const parked = rows.filter(entry => entry.group === 'parked');
      if (s.failed) html += `<div class="agfiles-status" role="alert">${s.failed === 1 ? 'One project' : s.failed + ' projects'} could not be loaded. <button type="button" data-retry>Try again</button></div>`;
      if (!rows.length && !routines.length) {
        // Routines arrive on their own: nothing is called empty before they have, nor when a read failed.
        if (!s.tasksLoaded || !s.routinesLoaded) whole = s.failed ? null : ['loading'];
        else if (s.filter) whole = finished.length && s.finishedOpen ? null : ['empty', 'Nothing matches.'];
        else if (!s.failed && !s.routinesFailed) whole = ['empty', 'No active work here.'];
      } else if (s.layout === 'board') {
        html += `<div class="agwork-board">${AGWORK_MOVING.map(status => {
          const cards = rows.filter(entry => entry.group === status);
          return `<section class="tsec agwork-column" data-group="${status}">${heading(T_LABEL[status], cards.length, '', `<span class="sdot ${status}"></span>`)}
            <div class="tsi">${cards.map(card).join('') || '<p class="agfiles-status">No tasks.</p>'}</div></section>`;
        }).join('')}</div>`;
      } else {
        for (const status of AGWORK_MOVING) {
          const group = rows.filter(entry => entry.group === status);
          if (group.length) html += `<section class="tsec" data-group="${status}">${heading(T_LABEL[status], group.length)}<div class="tsi">${group.map(listRow).join('')}</div></section>`;
        }
      }
      if (rows.length || routines.length) html += parkedGroup(parked);
      html += routinesGroup(routines);
      if (s.tasksLoaded && whole?.[0] !== 'loading') html += finishedGroup(finished);
    }
    const next = JSON.stringify(whole) + html;
    if (next === painted) return;
    painted = next;
    body.innerHTML = html;
    if (whole) body.prepend(stateBlock(whole[0], whole[1]));
    body.scrollTop = scroll;
    scrollBack();
    if (focus) {
      const again = [...body.querySelectorAll(`[${focus[0]}]`)].find(node => node.getAttribute(focus[0]) === focus[1]);
      again?.focus({preventScroll: true});
    }
  }

  // ---- the record reader. It replaces the list while a record is open; closing it brings the list back where it was.
  let workspace = null;
  const paired = () => p.workspaceRole === 'ordubashy' && typeof agfocusLeftChatReady === 'function' && agfocusLeftChatReady();
  function showRecord(open) {
    s.open = open;
    top.hidden = open; body.hidden = open; recordHost.hidden = !open;
    if (!open) body.scrollTop = s.scroll;
  }
  function reader() {
    if (workspace?.alive?.()) return workspace;
    recordHost.replaceChildren();
    const mount = document.createElement('div');
    mount.className = 'agwork-record-mount';
    recordHost.append(mount);
    workspace = p.workWorkspace = recordWorkspaceMount(mount, {entry: 'work', paired: paired(), independentChat: true,
      onPairedSource: (record, parentTable) => agfocusPairedSource(record, parentTable),
      visible: () => live() && _agpad === p && p.view === 'work' && !document.hidden,
      onClose: () => {
        workspace = p.workWorkspace = null;
        if (!live()) return;
        showRecord(false);
        reload(true);
      }});
    return workspace;
  }
  function findTask(scope, id) {
    for (const task of [...(s.tasks.get(scope) || []), ...(s.finished.get(scope)?.rows || [])]) {
      if (task.id === id) return task;
      const child = (task.children || []).find(candidate => candidate.id === id);
      if (child) return child;
    }
    return null;
  }
  function sourceOf(scope, source) {
    const project = scope ? projectOf(scope) : null;
    return {...source, project_id: project ? project.id || project.project_id || project.slug : null, ...(project ? {project_slug: project.slug, project_name: project.name} : {})};
  }
  function recordOf(scope, id) {
    const task = findTask(scope, id) || {};
    return rwRecordFromItem({source: sourceOf(scope, {type: 'task', id, label: task.title || 'Untitled task', task_type: task.task_type || 'task', state: task.status})}, {can_thread: true});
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
  function select(node) {
    if (node.dataset.task) { void openRecord(recordOf(...splitKey(node.dataset.task))); return; }
    const [scope, id] = splitKey(node.dataset.routine), routine = (s.routines.get(scope) || []).find(row => row.id === id);
    void openRecord(rwRecordFromItem({source: sourceOf(scope, {type: 'routine', id, label: routine?.name || 'Routine', resource_type: 'routines', state: routine?.status})}, {can_thread: false}));
  }
  // A record named by the Chat area opens here too.
  async function openReference(ref) {
    if (!ref?.type || !ref.id) return false;
    const record = rwRecordFromItem({source: {type: ref.type, id: ref.id, project_id: ref.project_id ?? null, project_slug: ref.project_slug,
      project_name: ref.project_name, label: ref.label, state: ref.state, resource_type: ref.resource_type, task_type: ref.task_type}}, {can_thread: ref.can_thread});
    if (!record || record.scopeMissing) return false;
    return openRecord(record);
  }

  // ---- a Task's status, from its circle
  function openStates(button) {
    const [scope, id] = splitKey(button.dataset.state), task = findTask(scope, id);
    if (!task) return;
    const current = task.work_status ?? task.status;
    dropdown(button, T_STATES.filter(state => state !== 'needs_input').map(state => ({value: state, label: T_LABEL[state],
      html: `<span class="towner">${tDotHtml(state)}<span class="tn">${T_LABEL[state]}</span></span>`})),
    next => { if (next !== current) void setState(scope, task, next, current); }, current);
  }
  async function setState(scope, task, next, before) {
    const {task: now, error} = await taskStateSet(scope || null, task, next);
    if (!live()) return;
    if (error) { say(error.message || 'The status was not changed.', {at: shell, error: true}); return; }
    // A finished Task leaves the groups on screen, so a slip can be taken back right away.
    if (before !== undefined && agentWorkFinished(now?.status) && !agentWorkFinished(before))
      say(`“${task.title || 'Untitled task'}” is ${next === 'done' ? 'done' : 'cancelled'}.`, {at: shell, action: {label: 'Undo', run: () => setState(scope, task, before)}});
  }
  // Every change of a status, made here or on another screen of this page, shows on its row at once.
  const unwatch = taskStateSubscribe((stateScope, id, snapshot) => {
    const scope = stateScope || '', status = snapshot?.task?.status;
    if (!status || !live()) return;
    let found = false;
    for (const task of [...(s.tasks.get(scope) || []), ...(s.finished.get(scope)?.rows || [])]) {
      if (task.id === id) { Object.assign(task, snapshot.task, {children: task.children, children_has_more: task.children_has_more}); found = true; }
      for (const child of task.children || []) if (child.id === id) { child.status = status; found = true; }
    }
    if (found) paintSoon();
  });

  // ---- a new Task, in the chosen project. With "All projects" the owner picks where it goes.
  const projectItems = () => projects().map(project => ({value: project.slug, label: typeof workspaceProjectLabel === 'function' ? workspaceProjectLabel(project) : project.name || project.slug}));
  async function createTask(scope) {
    const project = scope ? projectOf(scope) : null;
    if (scope && !project) { say('This project is unavailable.', {at: shell, error: true}); return; }
    const session = await (project ? taskCreateProjectOpen({project_slug: project.slug, project_id: project.id ?? project.project_id, initial: {}}) : window.taskOpenGlobalCreate());
    // The form opens on the Focus screen. When it closes the owner is back in Work, unless they went somewhere else themselves.
    session?.onDispose?.(() => {
      const chose = !!document.activeElement?.closest?.('.ttab');
      setTimeout(() => { if (!chose && _agpad === p && p.view === 'focus' && !p.surface) agpadSetView(p, 'work'); });
    });
  }
  function newTask(button) {
    if (s.scope !== '*') { void createTask(s.scope); return; }
    dropdown(button, [{value: '', label: 'Global'}, ...projectItems()], scope => void createTask(scope), null, {noCheck: true});
  }

  // ---- events
  shell.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (button && !button.disabled && shell.contains(button) && !recordHost.contains(button)) {
      if (button.hasAttribute('data-layout')) { s.layout = button.dataset.layout; paintControls(); paintBody(); return; }
      if (button.hasAttribute('data-scope')) {
        const items = [{value: '*', label: 'All projects'}, {value: '', label: 'Global'}, ...projectItems()];
        dropdown(button, items, value => { if (value === s.scope) return; s.scope = value; paintControls(); body.scrollTop = 0; listen(); reload(false); }, s.scope);
        return;
      }
      if (button.hasAttribute('data-new')) { newTask(button); return; }
      if (button.hasAttribute('data-state')) { openStates(button); return; }
      if (button.hasAttribute('data-fold')) { s.parkedOpen = !s.parkedOpen; paintBody(); return; }
      if (button.hasAttribute('data-retry')) { reload(false); return; }
      if (button.hasAttribute('data-routines-retry')) { s.routinesFailed = 0; paintBody(); void readWork(s.generation, true, 'routines'); return; }
      if (button.hasAttribute('data-finished')) {
        s.finishedOpen = !s.finishedOpen;
        if (s.finishedOpen) void readFinished(); else paintBody();
        return;
      }
      if (button.hasAttribute('data-finished-retry')) { void readFinished(); return; }
      if (button.hasAttribute('data-finished-more')) { void readFinished(true); return; }
      if (button.hasAttribute('data-children')) {
        const key = button.dataset.children;
        if (s.expanded.has(key)) s.expanded.delete(key); else s.expanded.add(key);
        paintBody();
        return;
      }
    }
    const target = event.target.closest('[data-task],[data-routine]');
    if (target && body.contains(target)) select(target);
  });
  // The press itself starts the read of the Task that it is about to open.
  body.addEventListener('pointerdown', event => {
    const node = event.button || event.target.closest('button') ? null : event.target.closest('[data-task]');
    if (node) rwTaskPress(recordOf(...splitKey(node.dataset.task)));
  });
  body.addEventListener('keydown', event => {
    const target = event.target;
    if (!target.matches?.('[data-task],[data-routine]') || (event.key !== 'Enter' && event.key !== ' ')) return;
    event.preventDefault();
    select(target);
  });
  shell.querySelector('input[type=search]').addEventListener('input', event => { s.filter = event.target.value.trim().toLocaleLowerCase(); paintBody(); });

  // The Chat area's thread header and a thread that has gone reach the reader through these, as they do in Focus.
  const pairedUnavailable = source => workspace?.invalidate?.(source) ?? false;
  const pairedReference = ref => openReference(ref);
  const pairedClose = () => workspace?.close?.();
  if (!embed) {
    window.agentWorkspacePairedUnavailable = pairedUnavailable;
    window.agentWorkspacePairedReference = pairedReference;
    window.agentWorkspacePairedClose = pairedClose;
  }
  // Leaving the Work tab asks before dropping unsaved edits in the open record.
  p.workCanLeave = async () => {
    if (!workspace?.isOpen?.() || !workspace.hasUnsaved?.()) return true;
    await workspace.close();
    return !workspace?.isOpen?.();
  };
  p.workspaceDispose = () => {
    p.workState = {scope: s.scope, layout: s.layout, parkedOpen: s.parkedOpen, expanded: [...s.expanded],
      search: shell.querySelector('input[type=search]').value.trim(), scroll: s.open ? s.scroll : body.scrollTop};
    s.closed = true;
    unlisten(); unwatch(); tasksChanged.stop(); routinesChanged.stop();
    workspace?.dispose?.(); workspace = p.workWorkspace = null;
    p.workMount = null; p.workCanLeave = null;
    if (window.agentWorkspacePairedUnavailable === pairedUnavailable) delete window.agentWorkspacePairedUnavailable;
    if (window.agentWorkspacePairedReference === pairedReference) delete window.agentWorkspacePairedReference;
    if (window.agentWorkspacePairedClose === pairedClose) delete window.agentWorkspacePairedClose;
    host.classList.remove('agfiles-host');
  };

  paintControls();
  listen();
  reload(false);
  return embed ? {refresh: () => reload(true), dispose: () => p.workspaceDispose()} : null;
}
