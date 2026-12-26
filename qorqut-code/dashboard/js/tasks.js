// Task rows, state controls, the Task page of an open record, and the create forms. state.tasks holds the selected
// project's Tasks, state.myTasks the current human's across projects. A Task id alone does not say where it lives, so
// every row and write carries its project. Tests cut this file at some comments and declarations: keep their order.
const T_ORDER = ['open', 'working', 'waiting', 'done']; // the left-click cycle
const T_STATES = ['open', 'working', 'blocked', 'needs_input', 'waiting', 'done', 'cancelled'];
const T_LABEL = {open: 'Open', working: 'Working', blocked: 'Blocked', needs_input: 'Needs your input', waiting: 'Waiting', done: 'Done', cancelled: 'Cancelled'};
const T_DAY = 86400000;
const SVG_TPLUS = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14M12 5v14"/></svg>';
const SVG_TINBOX = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg>';
const tAssigneeIds = t => t.assignee_ids || [];
// {id, kind, name} per assignee id, unnamed ones included; null when this copy does not say who is assigned.
function tPeople(task) {
  if (!Array.isArray(task?.assignee_ids)) return null;
  const named = new Map((task.assignees || []).map(person => [person.id, person]));
  return task.assignee_ids.map(id => {
    const {kind, name} = named.get(id) || {};
    return {id, kind: kind || '', name: name || ''};
  });
}
// `kind:name`, how an agent pane and the project list compare assignees.
const tAssignees = t => t.assignees?.map(({kind, name}) => `${kind}:${name}`) || t.owners || [];
const tDay = s => {
  const [year, month, day] = String(s).slice(0, 10).split('-').map(Number);
  return new Date(year, (month || 1) - 1, day || 1).getTime();
};
const tToday = () => new Date().setHours(0, 0, 0, 0);
const tDays = due => Math.round((tDay(due) - tToday()) / T_DAY);
const tClosed = t => ['done', 'cancelled'].includes(t.status);
// A closed row sinks in its section, but not while that state is still being saved.
const tSunk = t => tClosed(t) && !taskStateSnapshot(tSlug(t), t.id).pending;
const tNext = s => T_ORDER[(T_ORDER.indexOf(s) + 1) % T_ORDER.length];
let tGen = 0; // bumped by every write, which makes a refresh started before it stale
let tSoonT = null;
state.tasks = [];
state.tasksProject = null;
state.myTasks = [];
let tPersonalLoaded = false, tFetch = 0;
let tPrincipal = null; // of the last /me/tasks reply; personal membership is patched only when known
const T_VIEW_LABEL = {status: 'Agent status', tasks: 'Tasks', globalTasks: 'Global tasks', notes: 'Notes', globalNotes: 'Global Notes', projectNotes: 'Project notes',
  signoffs: 'Signoffs', uploads: 'Uploads', routines: 'Routines', charts: 'Charts', costs: 'Costs', tables: 'Tables', inbox: 'Agent inbox', focus: 'Focus',
  calendar: 'Calendar', browser: 'Browser', desktop: 'Desktop', memory: 'Working memory'};
const T_VIEW_ICON = (() => {
  const stroke = width => `viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="${width}"`;
  const round = ' stroke-linecap="round" stroke-linejoin="round"';
  const svg = (attributes, body) => `<svg ${attributes} aria-hidden="true">${body}</svg>`;
  const line = body => svg(stroke(1.75) + round, body);
  const plain = body => svg(stroke(1.75), body);
  const sized = body => svg(`xmlns="http://www.w3.org/2000/svg" width="24" height="24" ${stroke(1.75)}${round}`, body);
  return {
    workflow: line('<path d="M21 12h-8M21 6H8M21 18h-8M3 6v4a2 2 0 0 0 2 2h3M3 10v6a2 2 0 0 0 2 2h3"/>'),
    calendar: line('<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M16 3v4M8 3v4M3 11h18M8 15h2M14 15h2"/>'),
    status: plain('<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M7 15v-3m5 3V8m5 7v-5"/>'),
    focus: line('<path d="M8 3h8l-1 6 4 4v2H5v-2l4-4-1-6ZM12 15v7"/>'),
    browser: line('<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M6.5 6.5h.01M9 6.5h.01"/>'),
    desktop: line('<path d="M4 5h16v11H4zM8 20h8m-4-4v4"/>'),
    memory: plain('<path d="M4 4h12l4 4v12H4zM8 9h5M8 13h8M8 17h8M16 4v4h4"/>'),
    inbox: plain('<path d="M4 4h16l2 12v4H2v-4L4 4Z"/><path d="M2 16h6l2 3h4l2-3h6"/>'),
    signoffs: line('<path d="M9 5H5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-4"/><rect x="9" y="2" width="6" height="6" rx="1"/><path d="m9 14 2 2 4-4"/>'),
    tasks: sized('<path d="M21 10.656V19a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h12.344"></path><path d="m9 11 3 3L22 4"></path>'),
    notes: sized('<path d="M12.67 19a2 2 0 0 0 1.416-.588l6.154-6.172a6 6 0 0 0-8.49-8.49L5.586 9.914A2 2 0 0 0 5 11.328V18a1 1 0 0 0 1 1z"></path><path d="M16 8 2 22"></path><path d="M17.5 15H9"></path>'),
    routines: svg(`width="24" height="24" ${stroke(1.75)}`, '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
    charts: NAV_PROGRESS_ICON,
    costs: line(AICONS.calculator),
    uploads: ICO_UPLOAD,
    activity: sized('<path d="M22 12h-2.48a2 2 0 0 0-1.93 1.46l-2.35 8.36a.25.25 0 0 1-.48 0L9.24 2.18a.25.25 0 0 0-.48 0l-2.35 8.36A2 2 0 0 1 4.49 12H2"></path>'),
    actions: svg(stroke(1.7) + round, '<path d="M13.2 2.8 5 13.4h6.2l-.8 7.8 8.6-11h-6.2l.4-7.4Z"/>'),
  };
})();
T_VIEW_ICON.globalNotes = T_VIEW_ICON.projectNotes = T_VIEW_ICON.notes;
const embeddedTaskPane = typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane;
globalThis.ovInitialView?.();
let tView = 'tasks'; // the framed Journal sets 'notes' (js/agent-workspace.js)
T_VIEW_ICON.globalTasks = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M3 12h7M12 3c-4 5-4 13 0 18M12 3c2 3 3 5 3 7m-4 5 3 3 7-8"/></svg>';
const tProject = t => t.project || (t.project_id && (state.projects || []).find(b => b.id === t.project_id || b.project_id === t.project_id)) || tProjectBySlug();
const tSlug = t => tProject(t).slug;
const tKey = t => JSON.stringify([t.project_id || tProject(t).id || tSlug(t), t.id]);
// `id` is a tKey, a Task id within `project`, or already the Task.
const taskById = (id, project = state.project) => {
  if (typeof id === 'object') return id;
  return [...(state.myTasks || []), ...(state.tasks || [])].find(t => tKey(t) === id || t.id === id && tSlug(t) === project);
};
const tProjectBySlug = (project = state.project) => (state.projects || []).find(x => x.slug === project) || {};
// A repaint replaces every row, so it waits while a dropdown is anchored to one.
function tEditingNow() { return !!document.querySelector('.menu'); }
function refreshTasksSoon() {
  clearTimeout(tSoonT);
  tSoonT = setTimeout(refreshTasks, 500);
}
let tRefreshPending = null;
// An embedded pane reads tasks only for its project Tasks section.
const tReadsNeeded = () => !embeddedTaskPane || !!document.querySelector('[data-project-task-page]');
function refreshTasks() {
  if (!tReadsNeeded()) return Promise.resolve();
  const local = state.scope !== 'global' && !!state.project;
  const key = JSON.stringify([tGen, state.project, local]);
  if (tRefreshPending?.key === key) return tRefreshPending.promise;
  const run = {key};
  run.promise = tLoadTasks(local).finally(() => { if (tRefreshPending === run) tRefreshPending = null; });
  tRefreshPending = run;
  return run.promise;
}
async function tLoadTasks(local) {
  const generation = tGen, {project} = state, request = ++tFetch;
  const current = () => generation === tGen && request === tFetch;
  loadGlobalAgentProfiles().catch(() => {}); // names are optional
  // A failed read keeps the last list.
  const personal = api('/me/tasks').then(data => {
    if (!current() || !Array.isArray(data?.tasks)) return;
    state.myTasks = data.tasks;
    tPrincipal = typeof data.principal_id === 'string' && data.principal_id || null;
    tPersonalLoaded = true;
    for (const t of state.myTasks) Object.assign(t, taskStateObserve(tSlug(t), t));
  }).catch(() => {});
  await Promise.allSettled([personal, local && project ? projectTasksLoad(false, current) : null]);
}
async function tFetchTask(project, id) {
  const result = await api(`/project/${encodeURIComponent(project)}/task/${encodeURIComponent(id)}`);
  if (!result?.task) throw new Error('Task is no longer available.');
  return {...result.task, project: tProjectBySlug(project)};
}
// Reload the lists without holding the caller: a committed save never waits on, or fails with, a read.
function tRefreshInBackground() {
  try { Promise.resolve(refreshTasks()).catch(() => {}); } catch (_) { /* the load reports its own errors */ }
}
// Puts the server's Task into the lists before the reload lands. `project` is the one the write started in.
function tAcceptCanonical(task, project, {id = null} = {}) {
  uiReads.invalidate('project-tasks:');
  tGen++;
  try {
    const slug = project?.slug;
    if (!slug || !task || typeof task !== 'object' || task.id == null || id != null && String(task.id) !== String(id)) return false;
    const revision = Number(task.revision);
    if (!Number.isInteger(revision) || revision < 1) return false;
    if (task.project_id != null && project.id != null && task.project_id !== project.id) return false;
    const merged = taskStateObserve(slug, task);
    const same = row => row.id === merged.id && tSlug(row) === slug;
    const update = rows => rows.map(row => same(row) ? {...row, ...merged, project: row.project || project} : row);
    if (state.tasksProject === slug && state.project === slug && Array.isArray(state.tasks)) state.tasks = update(state.tasks);
    if (tPersonalLoaded && Array.isArray(state.myTasks)) {
      const known = tPrincipal && Array.isArray(merged.assignee_ids);
      const mine = known && merged.assignee_ids.includes(tPrincipal);
      if (state.myTasks.some(same)) state.myTasks = known && !mine ? state.myTasks.filter(row => !same(row)) : update(state.myTasks);
      else if (mine && project.id != null) state.myTasks = [...state.myTasks, {...merged, project}];
    }
    if (typeof projectTasksPaint === 'function') projectTasksPaint();
    return true;
  } catch (_) { return false; } // the save is committed; the reload repairs the lists
}
// Returns the reply, or null when nothing was saved: then `onError(text, error)` or `onWaiting()` (approval) says why.
async function twrite(identity, body, onError, onWaiting) {
  const task = taskById(identity);
  if (!task) return null;
  const project = tProject(task), {slug} = project;
  tGen++;
  try {
    const reply = await post(`/project/${encodeURIComponent(slug)}/task/${encodeURIComponent(task.id)}`, {expected_revision: task.revision, ...body});
    const refusal = reply?.error;
    if (refusal) throw Object.assign(new Error(typeof refusal === 'string' ? refusal : refusal.message), {code: refusal.code, httpStatus: reply.httpStatus});
    if (reply?.status === 'signoff_required') {
      onWaiting?.();
      tRefreshInBackground();
      return null;
    }
    tAcceptCanonical(reply?.task, project, {id: task.id});
    tRefreshInBackground();
    if (typeof refreshSideSoon === 'function' && state.project === slug) refreshSideSoon();
    return reply;
  } catch (error) {
    onError?.(uiFailure(error), error);
    tRefreshInBackground();
    return null;
  }
}
const tDotHtml = s => `<span class="sdot ${esc(s)}"></span>`;
const tPersonName = person => person.name || 'Unavailable person';
const tPersonAvatar = person => {
  const name = tPersonName(person), kind = {human: 'founder', agent: 'agent'}[person.kind] || 'unknown';
  return identityAvatar(kind, name, globalAgentProfile(person.id) || {}, name);
};
const tAssigneeNames = task => {
  const people = tPeople(task);
  return people ? people.map(tPersonName).join(', ') || 'Unassigned' : 'Not known';
};
function tDue(t) {
  if (!t.due || tClosed(t)) return '';
  const days = tDays(t.due);
  const text = days === 0 ? 'today' : days > 0 ? `${days}d` : `-${-days}d`;
  return `<span class="tdl ${days < 0 ? 'over' : days <= 1 ? 'soon' : 'far'}" title="Due ${esc(t.due)}">${text}</span>`;
}
function taskShowsState(task) { return !TASK_SPECIAL_TYPES.includes(task?.task_type); }
function tBall(t) {
  if (!taskShowsState(t)) return `<span class="task-type-marker">${taskTypeIcon(t.task_type)}</span>`;
  return `<button class="ball ${esc(t.status)}" type="button"
    aria-label="Status: ${esc(T_LABEL[t.status] || t.status)}. Click to change."><span class="core"></span></button>`;
}
const tChipLabel = label => {
  const chars = [...String(label)];
  return chars.length > 20 ? `${chars.slice(0, 19).join('')}…` : chars.join('');
};
// The deadline slot is on every row so that the columns line up.
function taskRowLayout(t, {attributes = '', leading = '', assigner = '', trailing = '', closed = false} = {}) {
  const snoozed = taskSnoozed(t) ? `<small class="task-snooze-label">${esc(taskSnoozeLabel(t))}</small>` : '';
  return `<div class="trow ${esc(t.status)}${closed ? ' off' : ''} personal-task" ${attributes}><span class="task-project-column">${leading}</span><div class="task-headline">${tBall(t)}<p class="ttl">${esc(t.title)}${customerStateChip(t)}${snoozed}</p></div>${assigner}${trailing}</div>`;
}
function tRow(t) {
  Object.assign(t, taskStateObserve(tSlug(t), t));
  const project = tProject(t), owner = {...tProjectBySlug(tSlug(t)), ...project}.owner;
  const creator = t.created_by ? {id: t.created_by, name: t.created_by_name, kind: t.created_by_kind} : {name: 'Unknown creator'};
  const agent = globalAgentProfile(creator.id);
  const name = creator.name || agent?.display_name || 'Unknown creator';
  const kind = creator.kind === 'agent' || agent ? 'agent' : creator.kind === 'human' || name === owner ? 'founder' : 'unknown';
  const by = identityAvatar(kind, name, agent || {}, name === 'Unknown creator' ? name : `Created by ${name || 'unknown'}`, true);
  const people = tPeople(t) || [];
  const avatar = (more, title, content) => `<button type="button" class="task-assignee-avatar${more}" data-task-assignees title="${title}">${content}</button>`;
  const avatars = people.slice(0, 2).map(person => avatar('', `Assigned to ${esc(tPersonName(person))}`, tPersonAvatar(person)));
  if (people.length > 2) avatars.push(avatar(' task-assignee-more', esc(tAssigneeNames(t)), `+${people.length - 2}`));
  const {parent} = t;
  const chips = parent ? `<span class="task-chips" aria-label="Parent task"><button type="button" class="task-chip" title="${esc(`Parent: ${parent.title}`)}" data-task-related="0">${esc(tChipLabel(parent.title))}</button></span>`
    : '<span class="task-chips" aria-hidden="true"></span>';
  return taskRowLayout(t, {
    attributes: `data-id="${esc(t.id)}" data-key="${esc(tKey(t))}"`,
    leading: taskProjectLabel(project.name || project.slug),
    assigner: `<span class="task-assigner-column" aria-label="Created by">${by}</span>`,
    trailing: `${tDue(t) || '<span class="tdl"></span>'}<span class="task-assignee-column">${avatars.join('')}</span>${chips}`,
    closed: tClosed(t),
  });
}
function tWireRows(body) {
  for (const row of body.querySelectorAll('.trow')) {
    const t = taskById(row.dataset.key || row.dataset.id);
    if (!t) continue;
    taskStateBind(row.querySelector('.ball'), tSlug(t), t);
    const onClick = (selector, run) => row.querySelectorAll(selector).forEach(button => {
      button.onclick = event => {
        event.stopPropagation();
        run();
      };
    });
    onClick('[data-task-related]', () => {
      if (!t.parent) return;
      contextOpenItem(tSlug(t), {type: 'task', id: t.parent.id, label: t.parent.title})
        .catch(error => say(uiFailure(error, {load: true}), {at: row, error: true}));
    });
    onClick('[data-task-assignees]', () => tDetail(t));
  }
}
function tHead({view, views, bodyId}) {
  const tabId = v => `${bodyId}-tab-${v}`;
  const tabs = views.filter(v => v !== 'globalTasks' || state.scope === 'global').map(v => {
    const global = v === 'globalTasks';
    return `<button class="ttab${v === view ? ' on' : ''}" id="${esc(tabId(v))}" role="tab" aria-selected="${v === view}" aria-controls="${esc(bodyId)}" type="button" data-v="${v}" aria-label="${esc(global ? 'Tasks' : T_VIEW_LABEL[v] || v)}">${T_VIEW_ICON[global ? 'tasks' : v] || ''}</button>`;
  });
  return `<div class="thead nott">
    <div class="ttabs" role="tablist" aria-label="Agent pane"><div class="tind" hidden></div>${tabs.join('')}</div>
  </div><div class="tbody" id="${esc(bodyId)}" role="tabpanel" aria-labelledby="${esc(tabId(view))}"></div>`;
}
function tEmptyHtml(title) {
  return `<div class="tempty"><div class="ic">${SVG_TINBOX}</div><p class="t">${esc(title)}</p></div>`;
}
// Updates a state control in place, so drafts and focus survive.
function taskStateBind(button, scope, task, onChange) {
  if (!button) return;
  Object.assign(task, taskStateObserve(scope, task));
  button.dataset.taskStateKey = JSON.stringify([scope || null, task.id]);
  button._taskStateRecord = task;
  button._taskStateChange = onChange;
  taskStatePaintControl(button, taskStateSnapshot(scope, task.id));
}
function taskStatePaintControl(button, snapshot) {
  if (!snapshot?.task) return;
  const task = Object.assign(button._taskStateRecord, snapshot.task);
  const mark = el => T_STATES.forEach(status => el.classList.toggle(status, status === task.status));
  mark(button);
  const prefix = button.classList.contains('agfocus-task-state') ? '' : 'Status: ';
  button.setAttribute('aria-label', prefix + (T_LABEL[task.status] || task.status));
  const saving = String(!!snapshot.pending), failed = String(!!snapshot.error);
  button.setAttribute('aria-busy', saving);
  button.setAttribute('aria-invalid', failed);
  button.dataset.saving = saving;
  button.dataset.saveError = failed;
  button.removeAttribute('title');
  const row = button.closest('.trow');
  if (row) {
    mark(row);
    row.classList.toggle('off', tClosed(task));
  }
  button._taskStateChange?.(snapshot);
}
const tStateTold = new WeakSet(); // failures already said
taskStateSubscribe((scope, id, snapshot) => {
  for (const task of [...(state.myTasks || []), ...(state.tasks || [])]) {
    if (task.id === id && (tSlug(task) || null) === scope) Object.assign(task, snapshot.task);
  }
  const key = JSON.stringify([scope, id]);
  const buttons = [...document.querySelectorAll('[data-task-state-key]')].filter(button => button.dataset.taskStateKey === key);
  for (const button of buttons) taskStatePaintControl(button, snapshot);
  const {error} = snapshot;
  if (!error) return;
  // A control with its own listener (the Task page) shows the reason itself.
  if (!buttons.some(button => button._taskStateChange) && !tStateTold.has(error)) {
    say(uiFailure(error), {at: buttons[0] || null, error: error.code !== 'signoff_required'});
  }
  tStateTold.add(error);
});
async function tOpenTask(id) {
  const {project} = state;
  if (!project) return;
  let t = taskById(id, project);
  if (!t) {
    try { t = await tFetchTask(project, id); }
    catch (error) {
      const gone = error.httpStatus === 404 || error.message === 'Task is no longer available.';
      say(gone ? 'Task is no longer available.' : 'Could not load task.', {error: true});
      return;
    }
    if (state.project !== project) return;
  }
  return tDetail(t);
}
// A canonical reference only: the parent owns the record workspace, and this iframe may go away.
function taskRecordReference(task, scopeSlug = undefined) {
  if (!task?.id) return null;
  const project = task.project || null;
  let id = Object.hasOwn(task, 'project_id') && task.project_id !== undefined ? task.project_id : project?.id ?? project?.project_id;
  let slug = task.project_slug || project?.slug || scopeSlug || null;
  const reference = (project_id, project_slug) => ({type: 'task', id: task.id, project_id, project_slug, label: task.label || task.title || null, task_type: task.task_type || null});
  if (id === null) return slug ? null : reference(null, null); // Global has no slug
  const list = state.projects || [], idOf = b => b.id ?? b.project_id;
  if (id == null) {
    const found = slug && list.find(b => b.slug === slug);
    if (found) id = idOf(found);
  } else if (!slug) slug = list.find(b => idOf(b) === id)?.slug;
  return id != null && slug && list.some(b => idOf(b) === id && b.slug === slug) ? reference(id, slug) : null;
}
function taskOpenReference(task, scopeSlug = undefined) {
  const reference = taskRecordReference(task, scopeSlug);
  if (reference) return agentOpenRecordReference(reference);
  say('This task’s project is unavailable.', {error: true});
  return Promise.resolve(false);
}
// The Task page inside an open record (`host`). A choice saves at once; title and type fields have Save and Discard. A
// save redraws only what changed on the Task, so typed text, caret and scroll position stay. Returns the controller.
function tDetail(t, {host = null, navigate = null, relatedMount = null, onMount = null, onCanonical = null} = {}) {
  if (!host) return taskOpenReference(t, t.project || Object.hasOwn(t, 'project_id') ? undefined : state.project);
  const project = tSlug(t);
  // Revision of the last whole copy. A list can show a newer one with few fields, so writing first rereads the Task.
  let whole = Number(t.revision) || 0;
  Object.assign(t, taskStateObserve(project, t));
  const small = (label, attributes) => `<button type="button" class="btn-line btn-sm" ${attributes}>${esc(label)}</button>`;
  const relatedTask = task => {
    const mark = taskShowsState(task) ? `<span class="task-state-chip"><span class="sdot ${esc(task.status)}" aria-hidden="true"></span>${esc(T_LABEL[task.status] || task.status)}</span>`
      : taskTypeIcon(task.task_type) + customerStateChip(task);
    return `<button type="button" class="chip task-link-chip" data-open-task="${esc(task.id)}" title="${esc(task.title)}">${mark} ${esc(tChipLabel(task.title))}</button>`;
  };
  const followTitle = () => t.following && t.follow_reason ? ` title="You follow this task as its ${esc(String(t.follow_reason).replace(/_/g, ' '))}"` : '';
  // name: [label, html (empty hides the row), help]. A field that holds typed text has a constant frame.
  const fields = {
    assignees: ['Assignees', () => '<button class="selbtn" id="td-who" type="button"><span class="v"></span></button>'],
    due: ['Due', () => '<input id="td-due" class="ef-control" type="date">'],
    following: ['Following', () => `<button type="button" class="btn-line btn-sm" data-task-follow role="switch" aria-label="Following" aria-checked="${!!t.following}"${followTitle()}>${t.following ? 'On' : 'Off'}</button>`],
    snoozed: ['Snoozed', () => t.snoozed_until ? esc(taskSnoozeLabel(t) || `Snooze ended ${workDate(t.snoozed_until)}`) : `<span class="none">${esc('not snoozed')}</span>`],
    tags: ['Tags', () => '<div data-tag-picker></div>'],
    parent: ['Parent', () => t.parent ? `${relatedTask(t.parent)} ${small('Change', 'data-parent-set aria-label="Change parent"')} ${small('Remove', 'data-parent-clear aria-label="Remove parent"')}` : small('Set parent', 'data-parent-set')],
    children: ['Children', () => (t.children || []).map(relatedTask).join(' ') + (t.children_has_more ? ' <span class="muted">and more</span>' : '')],
    child: ['Add a child', () => `<div class="task-child-add"><input class="ef-control" aria-label="New child task title" placeholder="Title of the new task" maxlength="1000">${small('Add', 'data-child-add aria-label="Add child task"')}</div>`],
    depends: ['Depends on', () => {
      const blockers = t.blockers || (t.blocked_by || []).map(id => ({id, title: null}));
      const chips = blockers.map(task => task.title ? `<button type="button" class="chip" data-open-task="${esc(task.id)}" title="${esc(task.title)}">${esc(task.title)}</button>`
        : '<button type="button" class="chip" disabled>Unavailable task</button>');
      return chips.length ? `<span class="task-dependency-chips">${chips.join(' ')}</span>` : '';
    }, 'For information only: it never blocks this task or changes its state.'],
    informs: ['Informs', () => {
      const count = (t.blocks || []).length;
      return count ? esc(`${count} task${count === 1 ? '' : 's'}`) : '';
    }],
    created: ['Created', () => esc([workDate(t.created_at || t.created), t.created_by_name].filter(Boolean).join(' · '))],
    updated: ['Updated', () => esc(workDate(t.updated_at || t.updated))],
  };
  const rows = Object.entries(fields).map(([name, [label, , help]]) => `<div class="fld" data-task-field="${name}"><div class="k">${esc(label)}</div><div class="v"><div class="fld-value"></div>${help ? `<small class="muted task-field-help">${esc(help)}</small>` : ''}</div></div>`);
  const status = taskShowsState(t) ? `<button class="ball task-status-control ${esc(t.status)}" id="td-status" type="button" aria-label="Status: ${esc(T_LABEL[t.status] || t.status)}"><span class="core"></span></button>` : tBall(t);
  host.innerHTML = `<div class="tdetail">
    <div class="task-detail-heading">${status}<div class="dtitle-wrap"><textarea class="dtitle editable-field ef-title" data-ef-single rows="1" maxlength="1000" aria-label="Task title">${esc(t.title)}</textarea>${efActionsHtml({save: 'data-title-save', discard: 'data-title-discard'})}</div><button class="task-snooze-control" id="td-snooze" type="button" aria-label="Later"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><circle cx="12" cy="12" r="8"/><path d="M12 7v5l3 2"/></svg></button></div>
    <div class="task-message" id="td-message" hidden><p role="status"></p><button type="button" class="btn-line btn-sm" id="td-reload" hidden>Load the latest</button></div>
    <div class="task-type-detail"></div>
    <div class="flds">${rows.join('')}<div class="fld-more" data-task-extra></div></div>
    <section data-task-outcomes aria-label="Required outcomes" hidden></section>
    <h4>Linked tasks</h4><div class="task-cross-links"></div>
    <h4>Related context</h4><div id="td-work" class="small muted">Loading…</div>
  </div>`;
  const page = host.firstElementChild, find = selector => page.querySelector(selector);
  const alive = () => page.isConnected;
  const taskTarget = (id, project_id, project_slug, label) => navigate({type: 'task', id, project_id, project_slug, label});

  // Under the title: why something was not saved, or that it waits for approval.
  const messageBox = find('#td-message'), line = messageBox.querySelector('p'), reload = find('#td-reload');
  const tell = (text, {error = false, latest = false} = {}) => {
    if (!alive()) return;
    line.setAttribute('role', error ? 'alert' : 'status');
    line.textContent = text;
    messageBox.dataset.kind = error ? 'error' : 'info';
    messageBox.hidden = !text;
    reload.hidden = !latest;
  };
  const failed = error => tell(uiFailure(error), {error: error.code !== 'signoff_required', latest: error.code === 'revision_conflict'});

  const title = find('.dtitle');
  const titleField = efField(title, {onChange: () => titleActions.sync()});
  const titleTyped = () => title.value.trim() !== titleField.saved.trim();
  const discardTitle = () => {
    titleField.reset();
    titleActions.sync();
  };
  const saveTitle = () => {
    const value = title.value.trim();
    if (!value) return tell('A task needs a title.', {error: true});
    if (titleTyped()) void save({title: value}, 'the new title');
    else discardTitle();
  };
  const titleActions = efActions(find('.dtitle-wrap .ef-actions'), {isDirty: titleTyped, onSave: saveTitle, onDiscard: discardTitle});
  Object.assign(titleField.opts, {onEscape: discardTitle, onEnter: () => { if (!titleActions.el.hidden) saveTitle(); }});

  // The type editor compares with its own copy of the Task, which `refresh` brings up to date.
  const typeValues = () => Object.fromEntries(['id', 'task_type', 'record_type', 'overview', 'fields', 'customer_kind', 'customer_state', 'customer_profile', 'email_conversation_id']
    .map(key => [key, t[key]]));
  const typeBox = find('.task-type-detail');
  let typeTask = typeValues(), typeEditor = null, typeActions = null;
  const typeChanges = () => { try { return taskTypeChanges(typeTask, typeEditor.values()); } catch (_) { return null; } };
  const discardType = () => {
    typeEditor.reset();
    typeActions.sync();
  };
  async function saveType() {
    try {
      const changes = taskTypeChanges(typeTask, typeEditor.values());
      // Leaving Customer clears its profile and state: confirmed first, sent explicitly.
      if (!Object.keys(changes).length || !await typeEditor.confirmConversion()) return;
      void save(changes, 'the new details');
    } catch (error) { tell(error.message, {error: true}); }
  }
  function mountType() {
    typeEditor?.dispose();
    const email = t.email_conversation_id ? ` ${small('Historical email reference', 'data-task-read-email')}` : '';
    typeBox.innerHTML = `${taskTypeFields(typeTask)}${efActionsHtml({save: 'data-save-type', discard: 'data-type-discard'})}${email}`;
    typeEditor = taskTypeMount(typeBox, project, typeTask, {saved: true});
    typeActions = efActions(typeBox.querySelector('.ef-actions'), {isDirty: () => typeEditor.dirty(), onDiscard: discardType, onSave: saveType});
    efMount(typeBox, {onChange: () => typeActions.sync(), onEscape: discardType});
  }
  typeBox.addEventListener('change', () => typeActions?.sync());
  mountType();

  // One write at a time, each against the revision the last one returned. A function `change` is evaluated when its turn
  // comes, so a list is changed and never replaced by an older one.
  let queue = Promise.resolve(), writing = false;
  const waiting = {}; // writes under way per field
  function save(change, what, field = '') {
    waiting[field] = (waiting[field] || 0) + 1;
    return queue = queue.then(async () => {
      try { return alive() && await write(change, what); }
      catch (error) {
        failed(error);
        return false;
      } finally {
        writing = false;
        waiting[field]--;
        if (alive()) showChoices();
      }
    });
  }
  async function write(change, what) {
    if (Number(t.revision) !== whole) await readTask();
    if (!alive()) return false;
    const set = typeof change === 'function' ? change() : change;
    writing = true;
    const reply = await twrite(t, {set, expected_revision: whole},
      (text, error) => tell(text, {error: true, latest: error.code === 'revision_conflict'}),
      () => {
        // It is with the owner now: the page returns to what the Task says until approved.
        if ('title' in set && title.value.trim() === set.title) discardTitle();
        if (taskSameValue(typeChanges(), set)) discardType();
        tell(`Waiting for approval: ${what}. This page changes once it is approved.`);
      });
    if (!alive() || !reply) return false;
    settled();
    const fresh = reply.task || await tFetchTask(project, t.id);
    // The workspace owns a change of type: a handled result has replaced this page, or kept it on purpose.
    if (!onCanonical || !await onCanonical(fresh, {reload: false, body: {set}})) refresh(fresh, set);
    return true;
  }

  const drawn = {};
  function drawField(name) {
    const cell = find(`[data-task-field="${name}"]`), html = fields[name][1]();
    if (drawn[name] === html) return;
    const box = cell.querySelector('.fld-value'), focused = box.contains(document.activeElement);
    box.innerHTML = drawn[name] = html;
    cell.hidden = !html;
    if (focused) box.querySelector('button, input')?.focus({preventScroll: true});
  }
  let tagPicker = null, tagsShown = [];
  // Due date and tags show the Task again, also after a refused choice.
  function showChoices() {
    const due = find('#td-due');
    if (!waiting.due && due.value !== (t.due || '')) due.value = t.due || '';
    if (waiting.tags) return;
    tagsShown = tagNormalize(t.tags || []);
    if (!taskSameValue(tagPicker.labels(), tagsShown)) tagPicker.set(tagsShown);
  }
  function saveTags(labels) {
    const added = labels.filter(label => !tagsShown.includes(label)), removed = tagsShown.filter(label => !labels.includes(label));
    tagsShown = labels;
    void save(() => ({tags: tagNormalize([...(t.tags || []).filter(label => !removed.includes(label)), ...added])}), 'the new tags', 'tags');
  }
  function draw() {
    Object.keys(fields).forEach(drawField);
    find('#td-who .v').textContent = tAssigneeNames(t);
    // Values the type editor does not draw are listed read-only by field id.
    const extra = taskFieldsLeftOver(t).map(([key, value]) => `<div class="k">${esc(key)}</div><div class="v">${esc(String(value))}${taskContextLink(value)}</div>`).join('');
    if (drawn.extra !== extra) find('[data-task-extra]').innerHTML = drawn.extra = extra;
    taskRecordTypesFor([t], () => { if (alive()) draw(); });
    const snooze = find('#td-snooze');
    snooze.title = taskSnoozeLabel(t) || 'Later';
    snooze.setAttribute('aria-pressed', String(taskSnoozed(t)));
    tagPicker ||= tagPickerMount(find('[data-tag-picker]'), {project, labels: t.tags || [], label: 'Tags', onChange: saveTags});
    showChoices();
  }
  // Takes a newer copy (`sent` is what this page just saved). Unsaved typing stays; the page says when someone else
  // changed the same text meanwhile.
  let outcomes = null, overtaken = false;
  const typed = () => titleTyped() || typeEditor.dirty();
  const settled = () => tell(overtaken && typed() ? 'This task was changed elsewhere while you were typing. Save keeps your version; Discard shows the new one.' : '');
  function refresh(fresh, sent = null) {
    if (!alive() || Number(fresh.revision) < whole) return;
    const typedTitle = titleTyped() && title.value.trim() !== sent?.title;
    const typedType = typeEditor.dirty() && !taskSameValue(typeChanges(), sent);
    const before = overtaken;
    whole = Number(fresh.revision) || 0;
    for (const key of Object.keys(t)) if (!(key in fresh) && key !== 'project') delete t[key];
    Object.assign(t, fresh, {project: t.project || fresh.project});
    Object.assign(t, taskStateObserve(project, t));
    const values = typeValues(), changed = !taskSameValue(values, typeTask);
    if (!sent && (typedTitle && t.title !== titleField.saved || typedType && changed)) overtaken = true;
    titleField.set(t.title, {keepTyped: typedTitle && title.value.trim() !== t.title});
    titleActions.sync();
    Object.assign(typeTask, values);
    if (!(typedType && typeEditor.dirty()) && (changed || typeEditor.dirty())) mountType();
    else typeActions.sync();
    draw();
    outcomes?.sync({...t}, {adopted: true});
    if (!typed()) overtaken = false;
    if (overtaken !== before) settled();
  }
  async function readTask() {
    refresh(await tFetchTask(project, t.id));
    return t;
  }
  draw();

  const statusButton = find('#td-status');
  let ready = false, statusFailed = false;
  if (statusButton) {
    taskStateBind(statusButton, project, t, snapshot => {
      if (!ready || !alive()) return;
      if (snapshot.error) {
        statusFailed = true;
        failed(snapshot.error);
      } else if (statusFailed) {
        statusFailed = false;
        settled();
      }
      if (!snapshot.pending && !writing && Number(t.revision) !== whole) void readTask().catch(() => {}); // the next write reads again
    });
    const choice = s => ({value: s, label: T_LABEL[s], html: `<span class="towner">${tDotHtml(s)}<span class="tn">${T_LABEL[s]}</span></span>`});
    statusButton.onclick = () => dropdown(statusButton, T_STATES.filter(s => s !== 'needs_input').map(choice),
      v => { if (v !== (t.work_status ?? t.status)) taskStateSet(project, t, v); }, t.work_status ?? t.status);
  }
  ready = true;

  async function during(button, run) {
    button.disabled = true;
    try {
      await run();
      await readTask();
      settled();
    } catch (error) { failed(error); }
    finally { button.disabled = false; }
  }
  const follow = button => during(button, () => workCall(project, 'tasks_follow', {task_id: t.id, following: !t.following}));
  // The same title keeps its request key, so a retry after a lost reply makes no second child.
  let childRequest = null;
  async function addChild(button) {
    const input = find('.task-child-add input'), text = input.value.trim();
    if (!text || button.disabled) return;
    if (childRequest?.title !== text) childRequest = {title: text, key: newRequestId()};
    return during(button, async () => {
      await workCall(project, 'tasks_create', {title: text, parent_id: t.id}, {idempotency_key: childRequest.key});
      childRequest = null;
      if (input.value.trim() === text) input.value = '';
    });
  }
  function openSnooze(anchor) {
    const later = until => { void save({snoozed_until: until}, 'the new time'); };
    laterMenu(anchor, date => later(date.toISOString()), {clear: taskSnoozed(t) ? () => later(null) : null});
  }
  const chooseAssignees = button => tChooseAssignees(button, {project, read: readTask, why: () => line.textContent, save: (id, on) => save(() => {
    const others = tAssigneeIds(t).filter(other => other !== id);
    return {assignee_ids: on ? [...others, id] : others};
  }, 'the new assignees')}).catch(failed);
  async function loadLatest() {
    reload.disabled = true;
    try {
      const fresh = await tFetchTask(project, t.id);
      if (!alive() || onCanonical && await onCanonical(fresh, {reload: true})) return;
      refresh(fresh);
      settled();
    } catch (error) { tell(uiFailure(error, {load: true}), {error: true, latest: true}); }
    finally { reload.disabled = false; }
  }
  const actions = {
    '[data-open-task]': button => Promise.resolve(taskTarget(button.dataset.openTask, t.project_id ?? null, project, button.title || button.dataset.openTask)).catch(failed),
    '#td-who': chooseAssignees,
    '#td-snooze': openSnooze,
    '[data-task-follow]': follow,
    '[data-child-add]': addChild,
    '[data-parent-clear]': () => save({parent_id: null}, 'the removed parent'),
    '[data-parent-set]': () => workChooseTasks(project, [], chosen => {
      const parent = chosen.find(task => task.id !== t.id);
      if (parent) void save({parent_id: parent.id}, 'the new parent');
    }),
    '[data-task-read-email]': () => navigate({type: 'email', id: t.email_conversation_id, project_id: t.project_id ?? null, project_slug: project, label: 'Historical email reference'}),
  };
  page.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    const match = Object.keys(actions).find(selector => button.matches(selector));
    if (match) void actions[match](button);
    else if (button === reload) void loadLatest();
  });
  page.addEventListener('keydown', event => {
    if (event.key !== 'Enter' || !event.target.matches('.task-child-add input')) return;
    event.preventDefault();
    void addChild(find('[data-child-add]'));
  });
  page.addEventListener('change', event => {
    if (!event.target.matches('#td-due')) return;
    // A year typed digit by digit passes through 0002 and 0202.
    const due = event.target.value;
    if (due !== (t.due || '') && (!due || due >= '1000')) void save({due}, 'the new due date', 'due');
  });

  if (typeof taskOutcomesMount === 'function') outcomes = taskOutcomesMount(find('[data-task-outcomes]'), project, {...t}, {onTask: fresh => refresh(fresh)});
  taskLinksMount(find('.task-cross-links'), project, t, {onTask: fresh => refresh(fresh), open: link => {
    const id = link.id || link.task_id;
    return taskTarget(id, link.project_id ?? null, link.project_slug ?? null, link.label || link.title || id);
  }});
  const related = relatedMount?.(find('#td-work'), t) || null;

  const controller = {
    el: host, refresh,
    dirty: () => typed() || !!find('.task-child-add input')?.value.trim(),
    // The workspace found a newer version it did not open here, such as another type.
    changed: message => tell(message, {error: true, latest: true}),
    close() {
      related?.dispose?.();
      outcomes?.dispose();
      typeEditor.dispose();
      if (host.contains(page)) host.replaceChildren();
    },
  };
  onMount?.(controller);
  if (typeof uiSpeed !== 'undefined') uiSpeed.ready('task');
  return controller;
}
function tControlPopover(anchor, html, label) {
  if (anchor._taskPopover?.isConnected) {
    anchor._taskPopover.hidePopover();
    return null;
  }
  const el = anchor._taskPopover = document.createElement('div');
  el.className = 'menu task-controls-popover';
  el.popover = 'auto';
  el.setAttribute('aria-label', label);
  el.innerHTML = html;
  (anchor.closest('.tdetail') || document.body).appendChild(el);
  anchor.setAttribute('aria-expanded', 'true');
  const gone = () => {
    el.remove();
    anchor.setAttribute('aria-expanded', 'false');
  };
  const close = () => {
    if (el.isConnected) el.hidePopover();
    gone();
  };
  el.addEventListener('toggle', event => { if (event.newState === 'closed') gone(); });
  el.showPopover();
  const at = anchor.getBoundingClientRect();
  el.style.left = `${Math.max(8, Math.min(at.left, innerWidth - el.offsetWidth - 8))}px`;
  el.style.top = `${Math.max(8, Math.min(at.bottom + 6, innerHeight - el.offsetHeight - 8))}px`;
  el.querySelector('input,select,button')?.focus();
  return {el, close};
}
// Each tick saves one change, `save(id, on)`. Someone no longer offered stays listed and ticked until taken off.
async function tChooseAssignees(anchor, {project, read, save, why}) {
  if (anchor._taskPopover?.isConnected) {
    anchor._taskPopover.hidePopover();
    return;
  }
  anchor.setAttribute('aria-busy', 'true');
  let offered, task;
  try { [{assignees: offered}, task] = await Promise.all([workCall(project, 'assignees_list'), read()]); }
  finally { anchor.removeAttribute('aria-busy'); }
  if (!anchor.isConnected) return;
  const now = tPeople(task);
  if (!now) throw new Error('Could not read who this task is assigned to, so it cannot be changed here.');
  const people = (offered || []).map(person => ({...person, name: person.display_name || person.name}));
  for (const person of now) if (!people.some(other => other.id === person.id)) people.push({...person, gone: true});
  const options = people.map(person => {
    const note = person.gone ? 'no longer available' : person.is_owner ? 'owner' : '';
    return `<label><input type="checkbox" value="${esc(person.id)}" ${tAssigneeIds(task).includes(person.id) ? 'checked' : ''}><span class="towner">${tPersonAvatar(person)}<span class="tn">${esc(tPersonName(person))}</span>${note ? `<small class="muted">${note}</small>` : ''}</span></label>`;
  });
  const popup = tControlPopover(anchor, `<fieldset class="task-assignee-choices"><legend>Assignees</legend>${options.join('')}</fieldset><p class="ferr" role="alert" hidden></p><div class="task-popover-actions"><button type="button" class="btn-line btn-sm" data-assignee-done>Done</button></div>`, 'Assignees');
  if (!popup) return;
  const boxes = [...popup.el.querySelectorAll('input')], problem = popup.el.querySelector('.ferr');
  let waiting = 0;
  for (const box of boxes) {
    box.onchange = async () => {
      problem.hidden = true;
      waiting++;
      const saved = await save(box.value, box.checked);
      waiting--;
      if (!popup.el.isConnected) return;
      if (!saved) {
        problem.textContent = why() || 'This was not saved.';
        problem.hidden = false;
      }
      if (!waiting) for (const other of boxes) other.checked = tAssigneeIds(task).includes(other.value);
    };
  }
  popup.el.querySelector('[data-assignee-done]').onclick = popup.close;
}
function tWireHead(p, from, onTab) {
  const tabs = [...p.querySelectorAll('.ttab')];
  const select = v => {
    onTab(v);
    p.querySelector(`.ttab[data-v="${v}"]`)?.focus({preventScroll: true});
  };
  tabs.forEach((tab, i) => {
    tab.onclick = () => { if (!tab.classList.contains('on')) select(tab.dataset.v); };
    tab.onkeydown = event => {
      const to = {ArrowRight: i + 1, ArrowLeft: i - 1 + tabs.length, Home: 0, End: tabs.length - 1}[event.key];
      if (to === undefined) return;
      event.preventDefault();
      select(tabs[to % tabs.length].dataset.v);
    };
  });
  moveTInd(p, from);
}
// The head is rebuilt on every switch: the new indicator starts at the tab left, without transition, then slides.
function moveTInd(p, from) {
  const on = p.querySelector('.ttab.on'), indicator = p.querySelector('.tind');
  if (!on || !indicator) return;
  const under = tab => {
    indicator.style.width = `${tab.offsetWidth}px`;
    indicator.style.transform = `translateX(${tab.offsetLeft - indicator.offsetLeft}px)`;
  };
  const previous = from && p.querySelector(`.ttab[data-v="${from}"]`);
  if (previous && previous !== on) {
    indicator.style.transition = 'none';
    under(previous);
    indicator.hidden = false;
    indicator.offsetHeight; // reflow, so the start position is committed
    indicator.style.transition = '';
  } else indicator.hidden = false;
  under(on);
}
const TASK_TYPE_LABELS = {task: 'Task', story: 'Story', customer: 'Customer', email: 'Email'};
const TASK_SPECIAL_TYPES = ['story', 'customer', 'email'];
function taskTypeIcon(type) {
  if (!TASK_SPECIAL_TYPES.includes(type)) return '';
  const label = TASK_TYPE_LABELS[type];
  return `<span class="task-type-icon task-type-icon-${type}" role="img" aria-label="${label}" title="${label}"></span>`;
}
// Record types extensions add on top of the base types (active ones, from tasks_config_get). A record keeps its base
// `task_type` and sets `record_type`; only label and extra fields come from here, and an unlisted one shows as its base.
let taskRecordTypes = [];
// `ahead` may have the answer already. Resolves true when the list is no longer the one the caller painted from.
async function taskRecordTypesLoad(ahead = null) {
  const painted = taskRecordTypes;
  try {
    const data = await uiReads.read('task-record-types', async () => await ahead?.() || workCall(null, 'tasks_config_get'));
    const list = Array.isArray(data?.record_types) ? data.record_types : [];
    if (JSON.stringify(list) !== JSON.stringify(taskRecordTypes)) taskRecordTypes = list;
    return taskRecordTypes !== painted;
  } catch (_) {
    taskRecordTypesOnce = null;
    return false;
  }
}
// For a view that shows these Tasks' type labels: reads the list once per page (a failed read is tried again) when one has a
// record type, and calls `repaint` when the labels were painted from another list.
let taskRecordTypesOnce = null;
function taskRecordTypesFor(tasks, repaint, ahead = null) {
  if (!tasks.some(task => task?.record_type)) return;
  const painted = taskRecordTypes;
  taskRecordTypesOnce ||= taskRecordTypesLoad(ahead);
  void taskRecordTypesOnce.then(() => { if (taskRecordTypes !== painted) repaint(); });
}
const taskRecordType = task => task?.record_type ? taskRecordTypes.find(item => item.id === task.record_type && item.based_on === task.task_type) || null : null;
// A field value of the exact form `node:<id>` names a Context object.
const taskContextRef = value => pubRefKind(value) === 'node';
const taskContextLink = value => taskContextRef(value) ? `<a class="task-context-link" href="${esc(globalContextObjectRoute(value))}">Open in Context</a>` : '';
const taskTypeLabel = task => taskRecordType(task)?.label || TASK_TYPE_LABELS[task?.task_type] || 'Task';
// Values are `<base>` or `<base>:<record type>`; `sameBase` offers only the Task's own base.
function taskTypeOptionsHtml(task = {}, {sameBase = false} = {}) {
  const base = task.task_type || 'task', record = taskRecordType(task);
  const selected = record ? `${record.based_on}:${record.id}` : base;
  const options = Object.entries(TASK_TYPE_LABELS).filter(([value]) => sameBase ? value === base : value !== 'email' || task.task_type === 'email');
  for (const item of taskRecordTypes) if (!sameBase || item.based_on === base) options.push([`${item.based_on}:${item.id}`, esc(item.label)]);
  return options.map(([value, label]) => `<option value="${esc(value)}" ${selected === value ? 'selected' : ''}>${label}</option>`).join('');
}
function taskRecordFieldsHtml(task = {}) {
  const values = task.fields || {};
  const control = field => {
    const {id, type} = field, value = values[id], label = esc(field.label);
    const attributes = `data-record-field="${esc(id)}" data-record-kind="${esc(type)}"`;
    if (type === 'bool') return `<label class="ef-label"><input type="checkbox" ${attributes} ${value === true ? 'checked' : ''}> ${label}</label>`;
    if (type === 'enum') {
      // A stored value outside the choices stays, as its own option.
      const choices = field.values || [];
      const all = value != null && value !== '' && !choices.includes(value) ? [value, ...choices] : choices;
      const options = all.map(choice => `<option value="${esc(choice)}" ${choice === value ? 'selected' : ''}>${esc(choice)}</option>`);
      return `<label class="ef-label">${label}<select class="ef-control" ${attributes}><option value=""></option>${options.join('')}</select></label>`;
    }
    const kind = type === 'int' ? 'number" step="1' : type === 'date' ? 'date' : 'text';
    const input = `<label class="ef-label">${label}<input class="editable-field" type="${kind}" ${attributes} autocomplete="off" value="${esc(value ?? '')}"></label>`;
    const link = taskContextLink(value);
    return link ? `<div class="task-record-ref">${input}${link}</div>` : input;
  };
  return taskRecordTypes.map(item => `<fieldset class="task-record-fields global-task-wide" data-task-record="${esc(item.id)}" hidden><legend>${esc(item.label)} details</legend>${(item.fields || []).map(control).join('')}</fieldset>`).join('');
}
// [id, value] of the custom fields the active record type does not draw.
function taskFieldsLeftOver(task = {}) {
  const drawn = new Set((taskRecordType(task)?.fields || []).map(field => field.id));
  const fields = task.fields && typeof task.fields === 'object' ? task.fields : {};
  return Object.entries(fields).filter(([id]) => !drawn.has(id));
}
// A Customer's free-text state label. It never moves the Task's status.
const customerStateText = task => task?.task_type === 'customer' ? String(task.customer_state || '') : '';
const customerStateChip = task => {
  const text = customerStateText(task);
  return text ? `<span class="customer-state-chip" title="Customer state">${esc(text)}</span>` : '';
};
const CUSTOMER_PROFILE_FIELDS = [['company', 'Company'], ['contact_name', 'Contact name'], ['email', 'Email'], ['phone', 'Phone'], ['website', 'Website']];
const customerNormalizeState = value => String(value || '').replace(/\s+/gu, ' ').trim();
// The engine's comparison key: collapsed whitespace, Unicode-normalized, case-folded.
const customerStateKey = value => customerNormalizeState(String(value || '').normalize('NFKC').toUpperCase().toLowerCase().normalize('NFKC'));
let customerFieldSequence = 0;
function customerFieldsHtml(task = {}) {
  const profile = task.customer_profile || {}, list = `customer-states-${++customerFieldSequence}`;
  const company = task.customer_kind === 'company';
  const inputs = CUSTOMER_PROFILE_FIELDS.map(([key, label]) => `<label class="ef-label">${label}<input class="editable-field" data-customer-profile="${key}" maxlength="500" autocomplete="off" value="${esc(profile[key] || '')}"></label>`);
  return `<fieldset class="task-customer-fields global-task-wide" data-task-customer hidden><legend>Customer details</legend>
    <label class="ef-label">Kind<select class="ef-control" data-customer-kind><option value="person" ${company ? '' : 'selected'}>Person</option><option value="company" ${company ? 'selected' : ''}>Company</option></select></label>
    ${inputs.join('')}
    <label class="ef-label">State<input class="editable-field" data-customer-state maxlength="120" list="${list}" autocomplete="off" placeholder="Prospect, active, …" value="${esc(task.customer_state || '')}"></label><datalist id="${list}" data-customer-state-options></datalist>
    <p class="muted" data-customer-state-status role="status" aria-live="polite"></p>
    <label class="ef-label global-task-wide">Notes<textarea class="editable-field" data-customer-notes rows="3" maxlength="20000">${esc(profile.notes || '')}</textarea></label></fieldset>`;
}
function customerFieldsRead(root) {
  const value = name => root.querySelector(`[data-customer-${name}]`).value;
  const profile = Object.fromEntries(CUSTOMER_PROFILE_FIELDS.map(([key]) => [key, value(`profile="${key}"`).trim()]));
  profile.notes = value('notes');
  return {customer_kind: value('kind'), customer_state: customerNormalizeState(value('state')), customer_profile: profile};
}
// Suggests the states already used in this scope; free text works without them.
function customerStatesMount(root, project) {
  const list = root.querySelector('[data-customer-state-options]'), status = root.querySelector('[data-customer-state-status]');
  const option = value => Object.assign(document.createElement('option'), {value});
  let generation = 0;
  async function load() {
    const mine = ++generation, stale = () => mine !== generation || !root.isConnected;
    status.textContent = 'Loading suggestions…';
    try {
      const data = await workCall(project, 'tasks_config_get');
      if (stale()) return;
      list.replaceChildren(...(data.customer_states || []).map(option));
      status.textContent = '';
    } catch (_) {
      if (stale()) return;
      status.textContent = 'State suggestions unavailable. ';
      status.append(Object.assign(document.createElement('button'), {type: 'button', className: 'btn-line btn-sm', textContent: 'Try again', onclick: load}));
    }
  }
  // A saved new label is offered at once.
  function extend(label) {
    const key = customerStateKey(label);
    if (key && ![...list.options].some(known => customerStateKey(known.value) === key)) list.append(option(customerNormalizeState(label)));
  }
  return {load, extend, dispose() { generation++; }};
}
// `overviewOwned`: an existing Story or Customer edits its overview in the record panel, so it is hidden here.
function taskTypeFields(task = {}, {sameBase = false} = {}) {
  const overviewOwned = !!task.id && ['story', 'customer'].includes(task.task_type);
  return `<div class="task-type-editor global-task-wide"><label class="ef-label">Type<select class="ef-control" data-task-type aria-label="Task type">${taskTypeOptionsHtml(task, {sameBase})}</select></label>
    <label class="ef-label" data-task-overview-field ${overviewOwned ? 'hidden' : ''}>Overview<textarea class="editable-field" data-task-overview aria-label="Overview" rows="3" maxlength="20000" placeholder="Context, current situation and next steps…">${esc(task.overview || '')}</textarea></label>
    ${customerFieldsHtml(task)}${taskRecordFieldsHtml(task)}
    </div>`;
}
// Equal as JSON, whatever the order of object keys.
const taskSameValue = (a, b) => {
  const stable = value => JSON.stringify(value, (_, v) => v && typeof v === 'object' && !Array.isArray(v)
    ? Object.fromEntries(Object.entries(v).sort(([x], [y]) => x < y ? -1 : 1)) : v);
  return stable(a) === stable(b);
};
// A change of type sends every value. Otherwise only changed ones, and for a saved Story or Customer only the record
// type and its fields: the rest is edited in its record panel.
function taskTypeChanges(task, values) {
  const type = task.task_type || 'task';
  if (values.task_type !== type) return values;
  const known = {task_type: type, overview: task.overview || '', customer_kind: task.customer_kind ?? null, customer_state: task.customer_state || '',
    customer_profile: task.customer_profile || {}, record_type: task.record_type ?? null, fields: task.fields || {}};
  const inPanel = task.id && ['story', 'customer'].includes(type);
  return Object.fromEntries(Object.entries(values).filter(([key, value]) => (!inPanel || key === 'record_type' || key === 'fields') && !taskSameValue(value, known[key])));
}
// Resolves false on Cancel, Escape or the backdrop.
function taskConfirm({title, message, confirmLabel}) {
  return new Promise(resolve => {
    const answer = value => close => {
      resolve(value);
      close();
    };
    modal({title: esc(title), stack: true, width: 440, body: `<p>${esc(message)}</p>`,
      actions: [{label: 'Cancel', onClick: answer(false)}, {label: confirmLabel, primary: true, onClick: answer(true)}],
      onClose: () => resolve(false)});
  });
}
// `saved`: the owner wires Save / Discard itself, else the fields are live. `sameBase` as in taskTypeFields.
function taskTypeMount(host, project, task = {}, {saved = false, sameBase = false} = {}) {
  const find = selector => host.querySelector(selector), all = selector => host.querySelectorAll(selector);
  const type = find('[data-task-type]'), customerBox = find('[data-task-customer]'), overviewBox = find('[data-task-overview-field]');
  const originalType = task.task_type || 'task', ownedElsewhere = !!task.id && ['story', 'customer'].includes(originalType);
  const base = () => type.value.split(':')[0], chosenRecord = () => type.value.split(':')[1] || null;
  // The original choice comes from the Task, never from a select that may hold an unsaved one.
  let originalRecord, originalValue;
  const remember = () => {
    originalRecord = typeof taskRecordType === 'function' ? taskRecordType(task)?.id || null : null;
    originalValue = originalRecord ? `${originalType}:${originalRecord}` : originalType;
  };
  remember();
  let disposed = false, confirmation = null, statesLoaded = false;
  const states = customerStatesMount(customerBox, project);
  function update() {
    const picked = base(), stateless = picked !== 'task';
    all('[data-task-status-field], #td-status').forEach(el => { el.hidden = stateless; });
    const status = find('[name=status]');
    if (status) status.disabled = stateless;
    customerBox.hidden = picked !== 'customer' || originalType === 'customer' && ownedElsewhere;
    if (picked === 'customer' && !customerBox.hidden && !statesLoaded) {
      statesLoaded = true;
      states.load();
    }
    if (overviewBox) overviewBox.hidden = ownedElsewhere && picked === originalType;
    all('[data-task-record]').forEach(box => { box.hidden = box.dataset.taskRecord !== chosenRecord(); });
    // A Customer's title is its name.
    const label = find('input[name=title]')?.closest('label');
    if (label && label.firstChild?.nodeType === Node.TEXT_NODE && /^(Title|Name)$/.test(label.firstChild.textContent.trim())) label.firstChild.textContent = picked === 'customer' ? 'Name' : 'Title';
  }
  // Only touched record fields are written; the others keep their stored value exactly.
  const touch = ({target}) => { if (target?.dataset?.recordField !== undefined) target.dataset.recordTouched = '1'; };
  host.addEventListener?.('input', touch);
  host.addEventListener?.('change', touch);
  // The write replaces all custom fields, so the touched ones are laid over the rest.
  function recordFields(record) {
    const fields = {...task.fields};
    const definition = (typeof taskRecordTypes !== 'undefined' ? taskRecordTypes : []).find(item => item.id === record);
    all(`[data-task-record="${record}"] [data-record-field]`).forEach(input => {
      if (!input.dataset.recordTouched) return;
      const {recordField: name, recordKind: kind} = input.dataset;
      let value = input.value === '' ? undefined : input.value;
      if (kind === 'bool') value = input.checked ? true : name in fields ? false : undefined;
      else if (kind === 'int' && /^-?[0-9]+$/.test(value ?? '')) value = Number(value);
      else if (kind === 'enum' && value !== undefined) {
        const choice = definition?.fields?.find(field => field.id === name)?.values?.find(item => String(item) === value);
        if (choice !== undefined) value = choice;
      }
      if (value === undefined) delete fields[name];
      else fields[name] = value;
    });
    return fields;
  }
  // Record types switched on or off since the page loaded are drawn again.
  if (typeof taskRecordTypesLoad === 'function') taskRecordTypesLoad().then(changed => {
    if (!changed || disposed || !host.isConnected) return;
    const chosen = type.value, untouched = chosen === originalValue;
    type.innerHTML = taskTypeOptionsHtml(task, {sameBase});
    remember();
    if (!untouched && [...type.options].some(option => option.value === chosen)) type.value = chosen;
    all('[data-task-record]').forEach(box => box.remove());
    customerBox.insertAdjacentHTML('afterend', taskRecordFieldsHtml(task));
    update();
  });
  type.onchange = update;
  update();
  if (!saved && typeof efMount === 'function') efMount(host, {live: true});
  // Inside Focus the confirmation replaces the form instead of opening a modal.
  function confirmInline(message, selected) {
    if (disposed || !host.isConnected || confirmation) return false;
    const node = (tag, props) => Object.assign(document.createElement(tag), props);
    const covered = [...host.children].map(child => [child, child.hidden, child.inert]);
    const panel = node('section', {className: 'task-type-confirm'});
    const cancel = node('button', {type: 'button', textContent: 'Cancel'});
    const accept = node('button', {type: 'button', className: 'btn', textContent: 'Change type'});
    panel.setAttribute('aria-label', 'Remove customer details?');
    panel.append(node('h3', {textContent: 'Remove customer details?'}), node('p', {textContent: message}), cancel, accept);
    for (const [child] of covered) Object.assign(child, {hidden: true, inert: true});
    host.append(panel);
    return new Promise(resolve => {
      const finish = confirmation = accepted => {
        if (!confirmation) return;
        confirmation = null;
        panel.remove();
        for (const [child, hidden, inert] of covered) Object.assign(child, {hidden, inert});
        const usable = !disposed && host.isConnected;
        if (usable) type.focus?.();
        resolve(accepted && usable && type.value === selected);
      };
      cancel.onclick = () => finish(false);
      accept.onclick = () => finish(true);
      panel.onkeydown = event => {
        if (event.key !== 'Escape') return;
        event.preventDefault();
        event.stopPropagation();
        finish(false);
      };
      cancel.focus();
    });
  }
  // The legacy email link is display-only and never sent.
  function values() {
    const task_type = base(), record = chosenRecord(), result = {task_type};
    if (!overviewBox?.hidden) result.overview = find('[data-task-overview]').value;
    if (task_type === 'customer' && !customerBox.hidden) Object.assign(result, customerFieldsRead(customerBox));
    else if (task_type === 'customer' && originalType !== 'customer') result.customer_kind = 'person';
    else if (originalType === 'customer' && task_type !== 'customer') Object.assign(result, {customer_kind: null, customer_state: '', customer_profile: {}});
    // Cleared only when the Task had a drawn record type; an inactive one stays.
    if (record) Object.assign(result, {record_type: record, fields: recordFields(record)});
    else if (originalRecord) result.record_type = null;
    return result;
  }
  function reset() {
    type.value = originalValue;
    all('[data-record-field]').forEach(input => {
      delete input.dataset.recordTouched;
      const value = task.fields?.[input.dataset.recordField];
      if (input.dataset.recordKind === 'bool') input.checked = value === true;
      else input.value = value ?? '';
    });
    const profile = task.customer_profile || {};
    const set = (selector, value) => {
      const el = find(selector);
      if (el) el.value = value;
    };
    set('[data-task-overview]', task.overview || '');
    all('[data-customer-profile]').forEach(input => { input.value = profile[input.dataset.customerProfile] || ''; });
    set('[data-customer-notes]', profile.notes || '');
    set('[data-customer-kind]', task.customer_kind === 'company' ? 'company' : 'person');
    set('[data-customer-state]', task.customer_state || '');
    update();
    if (typeof efSettle === 'function') efSettle(host);
  }
  return {
    values, reset,
    // Converting a Customer away clears its details, which the owner confirms first.
    async confirmConversion() {
      if (originalType !== 'customer' || base() === 'customer') return true;
      const selected = type.value;
      const message = `Changing this Customer to ${TASK_TYPE_LABELS[selected] || type.selectedOptions?.[0]?.textContent} clears its kind, state, profile and notes. Its conversation and links stay.`;
      if (!host.closest('.agfocus')) return taskConfirm({title: 'Remove customer details?', message, confirmLabel: 'Change type'});
      return confirmInline(message, selected);
    },
    dirty() {
      try { return Object.keys(taskTypeChanges(task, this.values())).length > 0; } catch (_) { return true; }
    },
    dispose() {
      disposed = true;
      confirmation?.(false);
      states.dispose();
    },
  };
}
function taskEmailOpen(task) {
  if (task.email_conversation_id) historicalEmailOpen();
}
// The Focus content of "New task" for a project; nothing crosses from an embedded document into the parent.
function taskProjectCreateMount(host, session, project, initial, onCreated) {
  host.innerHTML = `<section class="task-create-project"><form data-project-create><label>Title<input class="inp" name="title" required maxlength="1000" value="${esc(initial.title || '')}" autocomplete="off"></label>${taskTypeFields(initial)}<p class="ferr" role="alert" data-project-error hidden></p><div class="task-inline-actions"><button type="button" data-project-cancel>Cancel</button><button type="submit" class="btn-main" data-project-submit>Create</button></div></form><section data-project-discard hidden aria-label="Discard task draft"><p data-project-discard-message></p><button type="button" class="btn-main" data-project-keep>Keep editing</button><button type="button" class="btn-line" data-project-discard-confirm>Discard</button></section></section>`;
  const find = name => host.querySelector(`[data-project-${name}]`);
  const form = find('create'), error = find('error'), panel = find('discard'), submit = find('submit');
  const editor = taskTypeMount(form, project, initial);
  let alive = true, busy = false, submission = null, decision = null;
  const {title} = form.elements;
  const snapshot = () => JSON.stringify([title.value, editor.values()]);
  let baseline = null;
  try { baseline = snapshot(); } catch (_) { /* counts as dirty */ }
  const dirty = () => {
    try { return snapshot() !== baseline; }
    catch (_) { return true; }
  };
  const settle = value => {
    const resolve = decision;
    decision = null;
    resolve?.(value);
  };
  const showPanel = on => {
    form.hidden = form.inert = on;
    panel.hidden = !on;
  };
  const lock = disabled => form.querySelectorAll('input,select,textarea').forEach(el => { el.disabled = disabled; });
  const showError = text => {
    error.textContent = text;
    error.hidden = false;
  };
  find('keep').onclick = () => {
    showPanel(false);
    title.focus();
    settle(false);
  };
  find('discard-confirm').onclick = () => settle(true);
  find('cancel').onclick = () => { void session.close(); };
  session.setBeforeLeave(() => {
    if (busy) return false;
    if (!submission && !dirty()) return true;
    if (decision) return false;
    showPanel(true);
    find('discard-message').textContent = submission ? 'The request may have succeeded. Discarding this draft does not undo it. Keep editing to retry the same request.'
      : 'Discard this unsaved task?';
    find('keep').focus();
    return new Promise(resolve => { decision = resolve; });
  });
  const leave = async () => {
    session.setBeforeLeave(null);
    await session.close();
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (busy || !alive) return;
    try {
      if (!submission) {
        if (!form.reportValidity()) return;
        const values = editor.values(), name = title.value.trim();
        if (!name) return showError('A title is required.');
        busy = true;
        const {assignees} = await workCall(project, 'assignees_list');
        if (!alive) return;
        const owner = assignees.find(person => person.is_owner);
        submission = {title: name, ...values, assignee_ids: owner ? [owner.id] : [], idempotency_key: newRequestId()};
      }
      busy = true;
      error.hidden = true;
      submit.disabled = true;
      lock(true);
      const {task} = await workCall(project, 'tasks_create', submission, {idempotency_key: submission.idempotency_key});
      if (typeof task?.id !== 'string' || !task.id.trim()) throw Object.assign(new Error('Invalid create result.'), {code: 'invalid_response'});
      submission = null;
      try {
        tGen++;
        clearEtagCache();
        void refreshTasks();
      } catch (_) { /* creation does not depend on the refresh */ }
      if (!alive) return;
      await leave();
      onCreated?.(task);
    } catch (failure) {
      if (!alive) return;
      const {code, httpStatus} = failure;
      if (code === 'signoff_required') {
        submission = null; // stored for approval: sending again would ask twice
        await leave();
        say('Waiting for approval. The task is created once it is approved.');
        return;
      }
      const uncertain = [408, 429].includes(httpStatus) || httpStatus >= 500 || ['request_timeout', 'invalid_response'].includes(code);
      if (!uncertain && ['validation_error', 'forbidden', 'not_found', 'revision_conflict'].includes(code)) submission = null;
      showError(submission ? 'Could not confirm creation. Retry to send the same request safely.' : uiFailure(failure));
      lock(!!submission);
      submit.textContent = submission ? 'Retry' : 'Create';
    } finally {
      busy = false;
      if (alive) submit.disabled = false;
    }
  };
  title.focus();
  return () => {
    alive = false;
    settle(false);
    editor.dispose();
  };
}
async function taskCreateProjectOpen(request, onCreated = null) {
  const project_slug = request?.project_slug, project_id = request?.project_id;
  let initial;
  try { initial = JSON.parse(JSON.stringify(request?.initial || {})); }
  catch (_) {
    say('This task draft is unavailable.', {error: true});
    return null;
  }
  if (typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane) return parent.taskCreateProjectOpen({project_slug, project_id, initial});
  const known = (state.projects || []).some(b => b.slug === project_slug && (b.id ?? b.project_id) === project_id);
  if (!known || !project_slug || project_id == null) {
    say('This task’s project is unavailable.', {error: true});
    return null;
  }
  const origin = document.activeElement;
  return window.focusExpansion.open({title: 'New task', mount(host, session) {
    return taskProjectCreateMount(host, session, project_slug, initial, task => {
      if (origin?.isConnected) onCreated?.(task);
    });
  }});
}
window.taskCreateProjectOpen = taskCreateProjectOpen;
function taskCreateDialog(slug, {onCreated = null, initial = {}} = {}) {
  const project = (state.projects || []).find(b => b.slug === slug);
  return taskCreateProjectOpen({project_slug: slug, project_id: project?.id ?? project?.project_id, initial}, onCreated);
}
