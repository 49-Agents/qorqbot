// Every Task the selected project owns, whoever it is assigned to, read page by page. Rows and detail are the
// drawer's; the page also serves as the Tasks section of an agent pane.
let btSearch = '', btVisibility = 'active', btSig = null, btPaintPending = false;
let btLoad = null, btQuery = null, btCursor = null, btCursors = new Set(), btError = null, btMoreFailed = false;
const btPage = () => document.querySelector('[data-project-task-page]');
function renderProjectTasks(c) {
  btSig = null;
  const choices = ['active', 'snoozed', 'all'].map(v => `<option value="${v}" ${btVisibility === v ? 'selected' : ''}>${v[0].toUpperCase() + v.slice(1)}</option>`);
  c.innerHTML = `<section class="pane tasks project-tasks" data-project-task-page aria-label="Tasks">
<header class="project-tasks-head"><h1>Tasks</h1></header>
<div class="task-toolbar">${searchField({label: 'Search tasks', value: btSearch, attrs: {'data-project-task-search': true}})}<select data-project-task-visibility aria-label="Task visibility">${choices.join('')}</select><button class="btn-main btn-sm" type="button" data-project-task-new>${SVG_TPLUS}New task</button></div>
<div class="project-task-list" data-project-task-list></div></section>`;
  const page = btPage(), {project} = state;
  const find = name => page.querySelector(`[data-project-task-${name}]`);
  const search = find('search');
  let timer;
  search.oninput = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      if (!page.isConnected || state.project !== project) return;
      btSearch = search.value;
      void projectTasksLoad();
    }, 200);
  };
  find('visibility').onchange = event => {
    btVisibility = event.target.value;
    void projectTasksLoad();
  };
  const onCreated = () => {
    uiReads.invalidate('project-tasks:');
    btSig = null;
    refreshTasks();
  };
  find('new').onclick = () => taskCreateDialog(state.project, {onCreated});
  projectTasksPaint();
  refreshTasks();
}
function projectTasksKey() {
  return `project-tasks:${JSON.stringify([state.project, btSearch.trim(), btVisibility])}`;
}
// `current` is the caller's own staleness test. A reload re-reads as many pages as were already loaded.
function projectTasksLoad(more = false, current = () => true) {
  const {project} = state, key = projectTasksKey(), cursor = more ? btCursor : null;
  if (!project || more && !cursor) return Promise.resolve();
  if (btLoad?.key === key && btLoad.current()) return btLoad.promise;
  if (btLoad && !btLoad.current()) uiReads.invalidate(key);
  const cached = uiReads.peek(key);
  if (!((btQuery === null || btQuery === key) && state.tasksProject === project)) {
    state.tasks = cached?.tasks || [];
    state.tasksProject = cached ? project : null;
    btCursor = cached?.next_cursor || null;
    btCursors = new Set();
  }
  btQuery = key;
  const run = btLoad = {key, current};
  btError = null;
  btMoreFailed = more;
  const stale = () => btLoad !== run || !current() || state.project !== project || projectTasksKey() !== key;
  const stuck = () => Error('Task pagination did not advance.');
  projectTasksPaint();
  async function fetchPages() {
    const params = new URLSearchParams({all: '1', paged: '1', limit: '50', search: btSearch.trim(), visibility: btVisibility});
    if (cursor) params.set('cursor', cursor);
    const read = () => api(`/project/${encodeURIComponent(project)}/tasks?${params}`);
    const first = more ? await read() : await uiReads.read(key, read);
    const data = {...first, tasks: [...first.tasks]}, visited = new Set(cursor ? [cursor] : []);
    while (!more && data.next_cursor && visited.size < btCursors.size) {
      if (stale()) return;
      if (visited.has(data.next_cursor)) throw stuck();
      visited.add(data.next_cursor);
      params.set('cursor', data.next_cursor);
      const page = await read();
      data.tasks.push(...page.tasks);
      data.next_cursor = page.next_cursor;
    }
    if (stale()) return;
    const {tasks, next_cursor: next} = data;
    if (!Array.isArray(tasks)) throw Error('Invalid task page');
    if (next && (visited.has(next) || more && btCursors.has(next))) throw stuck();
    if (!more) btCursors = visited;
    if (cursor) btCursors.add(cursor);
    const byId = new Map([...(more ? state.tasks : []), ...tasks].map(task => [task.id, task]));
    state.tasks = [...byId.values()];
    for (const task of state.tasks) Object.assign(task, taskStateObserve(project, task));
    state.tasksProject = project;
    btCursor = next;
  }
  return run.promise = fetchPages().catch(error => {
    if (stale()) return;
    btError = error;
    if (!accessLost(error)) return;
    state.tasks = [];
    state.tasksProject = btCursor = null;
    uiReads.invalidate(key, {drop: true});
  }).finally(() => {
    if (btLoad !== run) return;
    btLoad = null;
    projectTasksPaint();
    if (!btError && typeof uiSpeed !== 'undefined') uiSpeed.ready('tasks');
  });
}
onChange(['tasks','agents'], null, () => uiReads.invalidate('project-tasks:'));
function projectTasksPaint() {
  const page = btPage();
  if (!page || tEditingNow()) return;
  const list = page.querySelector('[data-project-task-list]'), {project} = state;
  const loaded = state.tasksProject === project && btQuery === projectTasksKey(), failed = !loaded && !!btError;
  const query = btSearch.trim().toLowerCase();
  const shown = task => tSlug(task) === project && (btVisibility === 'all' || !tSunk(task) && taskSnoozed(task) === (btVisibility === 'snoozed'));
  const rows = (loaded ? state.tasks : []).filter(shown).sort((a, b) => tSunk(a) - tSunk(b)
    || String(a.due || '9999').localeCompare(b.due || '9999') || a.title.localeCompare(b.title) || tKey(a).localeCompare(tKey(b)));
  const sig = JSON.stringify([project, loaded, failed, !!btLoad, btCursor, btError?.message, btVisibility, query, rows.map(task => [tKey(task), task.status,
    tAssignees(task).join(','), task.title, task.due || '', (task.tags || []).join(','), task.created_by, task.created_by_name, tSunk(task), task.snoozed_until, task.parent?.title])]);
  if (sig === btSig && list.childElementCount) return;
  btSig = sig;
  if (failed) list.innerHTML = `<p class="personal-task-error" role="alert">Couldn't load tasks. <button class="ghost" type="button" data-project-task-retry>Retry</button></p>`;
  else if (loaded && rows.length) list.innerHTML = `<div class="personal-task-list">${rows.map(task => tRow(task)).join('')}</div>`;
  else {
    const empty = query ? 'No matching tasks.' : btVisibility === 'snoozed' ? 'No snoozed tasks.' : 'No open tasks.';
    list.innerHTML = tEmptyHtml(loaded ? empty : 'Loading tasks…');
  }
  const append = html => list.insertAdjacentHTML('beforeend', html);
  if (loaded && btError) append('<p role="alert">Could not refresh tasks. <button class="quiet" data-project-task-retry>Retry</button></p>');
  if (loaded && btCursor) append(`<button class="quiet" data-project-task-more ${btLoad ? 'disabled' : ''}>${btLoad ? 'Loading…' : 'Load more'}</button>`);
  list.querySelector('[data-project-task-more]')?.addEventListener('click', () => projectTasksLoad(true));
  list.querySelector('[data-project-task-retry]')?.addEventListener('click', () => projectTasksLoad(btMoreFailed));
  tWireRows(list);
  for (const row of list.querySelectorAll('.trow')) {
    const task = taskById(row.dataset.key);
    if (!task) continue;
    const ball = row.querySelector('.ball');
    if (ball) ball.onclick = event => {
      event.stopPropagation();
      taskStateSet(tSlug(task), task, tNext(task.status));
    };
    row.onclick = event => { if (!event.target.closest('button')) tDetail(task); };
  }
}
// A status change elsewhere (detail, Focus, another row) repaints this page once.
taskStateSubscribe(scope => {
  if (!btPage() || scope !== state.project || btPaintPending) return;
  btPaintPending = true;
  Promise.resolve().then(() => {
    btPaintPending = false;
    projectTasksPaint();
  });
});
