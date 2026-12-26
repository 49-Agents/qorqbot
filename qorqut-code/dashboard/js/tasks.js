// Task rows, state controls, the Task page of an open record, and the create forms.
// state.tasks holds the selected project's Tasks for its Tasks page; state.myTasks the current human's Tasks of every project.
// Every row and write carries its own project: a Task id alone does not say where it lives.

// The five fixed Task states; the engine owns them and they are not configurable.
const T_ORDER = ["open", "working", "waiting", "done"];        // the left-click cycle
const T_CLOSED = ["done", "cancelled"];
const T_STATES = ["open", "working", "blocked", "needs_input", "waiting", "done", "cancelled"];   // the detail's status picker
const T_LABEL = { open: "Open", working: "Working", blocked: "Blocked", needs_input: "Needs your input", waiting: "Waiting", done: "Done", cancelled: "Cancelled" };
const T_DAY = 86400000;

const SVG_TPLUS = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14M12 5v14"/></svg>`;
const SVG_TINBOX = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg>`;

// Who a Task is assigned to, by id, and the same people as {id, kind, name}. `assignees` names them; someone it does not name
// keeps their place without a name. Null means this copy of the Task does not say who it is assigned to.
const tAssigneeIds = t => t.assignee_ids || [];
function tPeople(task) {
  if (!Array.isArray(task?.assignee_ids)) return null;
  const named = new Map((task.assignees || []).map(person => [person.id, person]));
  return task.assignee_ids.map(id => ({id, kind: named.get(id)?.kind || '', name: named.get(id)?.name || ''}));
}
// The same people as `kind:name`, how an agent's own pane and the project list compare them.
const tAssignees = t => t.assignees?.map(person => `${person.kind}:${person.name}`) || t.owners || [];
const tDay = s => { const [y, m, d] = String(s).slice(0, 10).split("-").map(Number); return new Date(y, (m || 1) - 1, d || 1).getTime(); };
const tToday = () => { const d = new Date(); d.setHours(0, 0, 0, 0); return d.getTime(); };
const tDays = due => Math.round((tDay(due) - tToday()) / T_DAY);
const tClosed = t => T_CLOSED.indexOf(t.status) >= 0;
// a closed row sinks to the bottom of its section, except while its new state is still being saved
const tSunk = t => tClosed(t) && !taskStateSnapshot(tSlug(t), t.id).pending;
const tNext = s => { const i = T_ORDER.indexOf(s); return i < 0 ? "open" : T_ORDER[(i + 1) % T_ORDER.length]; };

let tGen = 0;                       // bumped when a write starts; a refresh that began before it is stale when it lands
let tSoonT = null;
state.tasks = [];
state.tasksProject = null;   // which project state.tasks belongs to
state.myTasks = [];
let tPersonalLoaded = false, tFetch = 0;
let tPrincipal = null;              // principal_id of the last applied /me/tasks response; personal membership is only patched when known

// ---------------------------------------------------------------- view names and icons
const T_VIEW_LABEL = { status: "Agent status", tasks: "Tasks", globalTasks: "Global tasks", notes: "Notes", globalNotes: "Global Notes", projectNotes: "Project notes", signoffs: "Signoffs", uploads: "Uploads", routines: "Routines", charts: "Charts", costs: "Costs", tables: "Tables", inbox: "Agent inbox", focus: "Focus", calendar: "Calendar", browser: "Browser", desktop: "Desktop", memory: "Working memory" };
const T_VIEW_ICON = {
  workflow: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12h-8M21 6H8M21 18h-8M3 6v4a2 2 0 0 0 2 2h3M3 10v6a2 2 0 0 0 2 2h3"/></svg>',

  calendar: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="5" width="18" height="16" rx="2"/><path d="M16 3v4M8 3v4M3 11h18M8 15h2M14 15h2"/></svg>`,
  status: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="3"/><path d="M7 15v-3m5 3V8m5 7v-5"/></svg>`,
  focus: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 3h8l-1 6 4 4v2H5v-2l4-4-1-6ZM12 15v7"/></svg>`,
  browser: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M6.5 6.5h.01M9 6.5h.01"/></svg>`,
  desktop: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 5h16v11H4zM8 20h8m-4-4v4"/></svg>`,
  memory: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path d="M4 4h12l4 4v12H4zM8 9h5M8 13h8M8 17h8M16 4v4h4"/></svg>`,
  inbox: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path d="M4 4h16l2 12v4H2v-4L4 4Z"/><path d="M2 16h6l2 3h4l2-3h6"/></svg>`,
  signoffs: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 5H5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-4"/><rect x="9" y="2" width="6" height="6" rx="1"/><path d="m9 14 2 2 4-4"/></svg>`,
  tasks: `<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 10.656V19a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h12.344"></path><path d="m9 11 3 3L22 4"></path></svg>`,
  notes: `<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12.67 19a2 2 0 0 0 1.416-.588l6.154-6.172a6 6 0 0 0-8.49-8.49L5.586 9.914A2 2 0 0 0 5 11.328V18a1 1 0 0 0 1 1z"></path><path d="M16 8 2 22"></path><path d="M17.5 15H9"></path></svg>`,
  routines: `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>`,
  charts: NAV_PROGRESS_ICON,
  costs: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${AICONS.calculator}</svg>`,
  uploads: ICO_UPLOAD,  // defined in core.js: the same glyph leads every upload button
  activity: `<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 12h-2.48a2 2 0 0 0-1.93 1.46l-2.35 8.36a.25.25 0 0 1-.48 0L9.24 2.18a.25.25 0 0 0-.48 0l-2.35 8.36A2 2 0 0 1 4.49 12H2"></path></svg>`,
};
// Action: a lightning bolt (the timeline mark of an Action row).
T_VIEW_ICON.actions = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.2 2.8 5 13.4h6.2l-.8 7.8 8.6-11h-6.2l.4-7.4Z"/></svg>`;
T_VIEW_ICON.globalNotes = T_VIEW_ICON.projectNotes = T_VIEW_ICON.notes;
const embeddedTaskPane = typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane;
globalThis.ovInitialView?.();
// The framed Journal sets this to 'notes' (js/agent-workspace.js); js/notes.js reads it.
let tView = 'tasks';
T_VIEW_ICON.globalTasks = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M3 12h7M12 3c-4 5-4 13 0 18M12 3c2 3 3 5 3 7m-4 5 3 3 7-8"/></svg>`;

const tProject = t => t.project || (t.project_id && (state.projects || []).find(b => b.id === t.project_id || b.project_id === t.project_id)) || tProjectBySlug();
const tSlug = t => tProject(t).slug;
const tKey = t => JSON.stringify([t.project_id || tProject(t).id || tSlug(t), t.id]);
const taskById = (id, project = state.project) => typeof id === 'object' ? id : [...(state.myTasks || []), ...(state.tasks || [])].find(t => tKey(t) === id || t.id === id && tSlug(t) === project);
const tProjectBySlug = (project = state.project) => (state.projects || []).find(x => x.slug === project) || {};
// A repaint replaces every row, so it must not fire while a dropdown is open: it would lose its anchor.
function tEditingNow() { return !!document.querySelector(".menu"); }

// ---------------------------------------------------------------- data
function refreshTasksSoon() { clearTimeout(tSoonT); tSoonT = setTimeout(refreshTasks, 500); }

let tRefreshPending = null;
// An embedded pane reads tasks only for its project Tasks section.
const tReadsNeeded = () => !embeddedTaskPane || !!document.querySelector('[data-project-task-page]');
function refreshTasks() {
  if (!tReadsNeeded()) return Promise.resolve();
  const localNeeded = state.scope !== 'global' && !!state.project;
  const key = JSON.stringify([tGen, state.project, localNeeded]);
  if (tRefreshPending?.key === key) return tRefreshPending.promise;
  const pending = {key};
  pending.promise = tLoadTasks(localNeeded).finally(() => { if (tRefreshPending === pending) tRefreshPending = null; });
  tRefreshPending = pending;
  return pending.promise;
}
async function tLoadTasks(localNeeded) {
  const gen = tGen, project = state.project, request = ++tFetch;
  const current = () => gen === tGen && request === tFetch;
  loadGlobalAgentProfiles().catch(() => {}); // A directory failure must not hide otherwise usable tasks.
  const personal = api('/me/tasks').then(data => {
    if (!current()) return;
    if (!Array.isArray(data?.tasks)) throw new Error('Invalid task feed');
    state.myTasks = data.tasks;
    tPrincipal = typeof data.principal_id === 'string' && data.principal_id ? data.principal_id : null;
    tPersonalLoaded = true;
    state.myTasks.forEach(t => Object.assign(t, taskStateObserve(tSlug(t), t)));
  }).catch(() => {}); // The last list read stays.
  const local = localNeeded && project ? projectTasksLoad(false, current) : Promise.resolve();
  await Promise.allSettled([personal, local]);
}
async function tFetchTask(project, id) {
  const result = await api(`/project/${encodeURIComponent(project)}/task/${encodeURIComponent(id)}`);
  if (!result?.task) throw new Error('Task is no longer available.');
  return {...result.task, project: tProjectBySlug(project)};
}

// Reload the lists without holding the caller: a committed save must never wait on, or fail because of, a read.
function tRefreshInBackground() {
  try { Promise.resolve(refreshTasks()).catch(() => {}); } catch (_) { /* the load reports its own error state */ }
}

// Reflect the server's canonical task in the lists it belongs to, before the background reload lands.
// `project` is the identity captured when the write started; nothing here reads state.project for a destination.
function tAcceptCanonical(task, project, {id = null} = {}) {
  uiReads.invalidate('project-tasks:');
  tGen++;   // a full-list read that began before this acknowledgement is stale and must not overwrite it
  try {
    const slug = project?.slug;
    if (!slug || !task || typeof task !== 'object' || task.id == null || (id != null && String(task.id) !== String(id))) return false;
    if (!Number.isInteger(Number(task.revision)) || Number(task.revision) < 1) return false;
    if (task.project_id != null && project.id != null && task.project_id !== project.id) return false;
    const merged = taskStateObserve(slug, task);   // an older response resolves to the newest acknowledged revision
    const same = row => row.id === merged.id && tSlug(row) === slug;
    const next = row => ({...row, ...merged, project: row.project || project});
    if (state.tasksProject === slug && state.project === slug && Array.isArray(state.tasks)) state.tasks = state.tasks.map(row => same(row) ? next(row) : row);
    if (tPersonalLoaded && Array.isArray(state.myTasks)) {
      const known = tPrincipal && Array.isArray(merged.assignee_ids);
      const mine = known && merged.assignee_ids.includes(tPrincipal);
      if (state.myTasks.some(same)) state.myTasks = known && !mine ? state.myTasks.filter(row => !same(row)) : state.myTasks.map(row => same(row) ? next(row) : row);
      else if (mine && project.id != null) state.myTasks = [...state.myTasks, {...merged, project}];
    }
    if (typeof projectTasksPaint === 'function') projectTasksPaint();
    return true;
  } catch (_) { return false; }   // the save is committed; the background reload repairs the lists
}

// Write one Task and return the reply, or null when nothing was saved. The caller shows the reason: `onError(text, error)` when it
// was refused or could not be confirmed, `onWaiting()` when it now waits for the owner's approval.
async function twrite(identity, body, onError, onWaiting) {
  const task = taskById(identity); if (!task) return null;
  const project = tProject(task), slug = project.slug;
  tGen++;
  try {
    const r = await post(`/project/${encodeURIComponent(slug)}/task/${encodeURIComponent(task.id)}`, {expected_revision: task.revision, ...body});
    if (r?.error) throw Object.assign(new Error(typeof r.error === 'string' ? r.error : r.error.message), {code: r.error?.code, httpStatus: r.httpStatus});
    if (r?.status === 'signoff_required') { onWaiting?.(); tRefreshInBackground(); return null; }
    tAcceptCanonical(r?.task, project, {id: task.id}); tRefreshInBackground();
    if (typeof refreshSideSoon === 'function' && state.project === slug) refreshSideSoon();
    return r;
  } catch (error) { onError?.(uiFailure(error), error); tRefreshInBackground(); return null; }
}

const tDotHtml = s => `<span class="sdot ${esc(s)}"></span>`;

// ---------------------------------------------------------------- assignees
const tPersonName = person => person.name || 'Unavailable person';
const tPersonAvatar = person => identityAvatar(person.kind === 'human' ? 'founder' : person.kind === 'agent' ? 'agent' : 'unknown', tPersonName(person), globalAgentProfile(person.id) || {}, tPersonName(person));
const tAssigneeNames = task => { const people = tPeople(task); return people ? people.map(tPersonName).join(', ') || 'Unassigned' : 'Not known'; };
function tAssigneeAvatars(task) {
  const people = tPeople(task) || [];
  return `<span class="task-assignee-column">${people.slice(0, 2).map(person => `<button type="button" class="task-assignee-avatar" data-task-assignees title="Assigned to ${esc(tPersonName(person))}">${tPersonAvatar(person)}</button>`).join('')}${people.length > 2 ? `<button type="button" class="task-assignee-avatar task-assignee-more" data-task-assignees title="${esc(tAssigneeNames(task))}">+${people.length - 2}</button>` : ''}</span>`;
}
function tAssignerAvatars(task) {
  const project = {...tProjectBySlug(tSlug(task)), ...tProject(task)};
  const actors = task.created_by ? [{id: task.created_by, name: task.created_by_name, kind: task.created_by_kind}] : [];
  return `<span class="task-assigner-column" aria-label="Created by">${(actors.length ? actors : [{name:'Unknown creator'}]).map(actor => {
    const name = actor.name || globalAgentProfile(actor.id)?.display_name || 'Unknown creator';
    const agent = globalAgentProfile(actor.id);
    const kind = actor.kind === 'agent' || agent ? 'agent' : actor.kind === 'human' || name === project.owner ? 'founder' : 'unknown';
    return identityAvatar(kind, name, agent || {}, name === 'Unknown creator' ? name : `Created by ${name || 'unknown'}`, true);
  }).join('')}</span>`;
}

function tDue(t) {
  if (!t.due || tClosed(t)) return "";
  const n = tDays(t.due);
  const text = n === 0 ? "today" : n > 0 ? `${n}d` : `-${-n}d`;
  const tone = n < 0 ? "over" : n <= 1 ? "soon" : "far";
  return `<span class="tdl ${tone}" title="Due ${esc(t.due)}">${text}</span>`;
}

function taskShowsState(task) { return !TASK_SPECIAL_TYPES.includes(task?.task_type); }
function tBall(t) {
  if (!taskShowsState(t)) return `<span class="task-type-marker">${taskTypeIcon(t.task_type)}</span>`;
  const s = t.status, label = T_LABEL[s] || s;
  return `<button class="ball ${esc(s)}" type="button"
    aria-label="Status: ${esc(label)}. Click to change."><span class="core"></span></button>`;
}

// A child Task shows its parent work group as a chip; everything else related is reached from the detail.
function tRelatedItems(task) {
  return task.parent ? [{type: 'task', id: task.parent.id, label: task.parent.title}] : [];
}
const tChipLabel = label => {const chars=Array.from(String(label));return chars.length>20?chars.slice(0,19).join('')+'…':chars.join('');};
function tChips(task) {
  const chip=(label,title,extra='')=>`<button type="button" class="task-chip" title="${esc(title)}" ${extra}>${esc(tChipLabel(label))}</button>`;
  const related=tRelatedItems(task).map((item,i)=>chip(item.label,'Parent: '+item.label,`data-task-related="${i}"`)).join('');
  return `<span class="task-chips" ${related ? 'aria-label="Parent task"' : 'aria-hidden="true"'}>${related}</span>`;
}

// The deadline slot is reserved on every row, whether or not it has a due date, so the columns line up.
function taskRowLayout(t, {attributes = '', leading = '', assigner = '', trailing = '', closed = false} = {}) {
  return `<div class="trow ${esc(t.status)}${closed ? ' off' : ''} personal-task" ${attributes}><span class="task-project-column">${leading}</span><div class="task-headline">${tBall(t)}<p class="ttl">${esc(t.title)}${customerStateChip(t)}${taskSnoozed(t) ? `<small class="task-snooze-label">${esc(taskSnoozeLabel(t))}</small>` : ''}</p></div>${assigner}${trailing}</div>`;
}

function tRow(t) {
  Object.assign(t, taskStateObserve(tSlug(t), t));
  const project = tProject(t);
  return taskRowLayout(t, {
    attributes: `data-id="${esc(t.id)}" data-key="${esc(tKey(t))}"`,
    leading: taskProjectLabel(project.name || project.slug),
    assigner: tAssignerAvatars(t),
    trailing: (tDue(t) || '<span class="tdl"></span>') + tAssigneeAvatars(t) + tChips(t),
    closed: tClosed(t),
  });
}

function tWireRows(body) {
  body.querySelectorAll(".trow").forEach(row => {
    const t = taskById(row.dataset.key || row.dataset.id); if (!t) return;
    taskStateBind(row.querySelector('.ball'), tSlug(t), t);
    row.querySelectorAll('[data-task-related]').forEach(button=>button.onclick=event=>{
      event.stopPropagation();const item=tRelatedItems(t)[Number(button.dataset.taskRelated)];
      if(item)contextOpenItem(tSlug(t),item).catch(e=>say(uiFailure(e,{load:true}),{at:row,error:true}));
    });
    row.querySelectorAll('[data-task-assignees]').forEach(button=>button.onclick=event=>{event.stopPropagation();tDetail(t);});
  });
}

const tTabId = (view, bodyId) => `${bodyId}-tab-${view}`;
function tTabs(views, active, bodyId) {
  return `<div class="ttabs" role="tablist" aria-label="Agent pane"><div class="tind" hidden></div>${views.map(v => {
    // An undeclared workspace type still gets a labeled, icon-free tab.
    return `<button class="ttab${v === active ? " on" : ""}" id="${esc(tTabId(v, bodyId))}" role="tab" aria-selected="${v === active}" aria-controls="${esc(bodyId)}" type="button" data-v="${v}" aria-label="${esc(v === 'globalTasks' ? 'Tasks' : T_VIEW_LABEL[v] || v)}">${T_VIEW_ICON[v === 'globalTasks' ? 'tasks' : v] || ''}</button>`;
  }).join("")}</div>`;
}

function tHead({ view, views, bodyId }) {
  return `<div class="thead nott">
    ${tTabs(views.filter(v => v !== 'globalTasks' || state.scope === 'global'), view, bodyId)}
  </div><div class="tbody" id="${esc(bodyId)}" role="tabpanel" aria-labelledby="${esc(tTabId(view, bodyId))}"></div>`;
}

function tEmptyHtml(title) {
  return `<div class="tempty"><div class="ic">${SVG_TINBOX}</div><p class="t">${esc(title)}</p></div>`;
}

// ---------------------------------------------------------------- state controls
// Bind state controls without replacing their DOM nodes or interrupting input drafts.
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
  const task = button._taskStateRecord;
  Object.assign(task, snapshot.task);
  for (const status of T_STATES) button.classList.toggle(status, status === task.status);
  button.setAttribute('aria-label', (button.classList.contains('agfocus-task-state') ? '' : 'Status: ') + (T_LABEL[task.status] || task.status));
  button.setAttribute('aria-busy', String(!!snapshot.pending));
  button.setAttribute('aria-invalid', String(!!snapshot.error));
  button.dataset.saving = String(!!snapshot.pending);
  button.dataset.saveError = String(!!snapshot.error);
  button.removeAttribute('title');
  const row = button.closest('.trow');
  if (row) {
    for (const status of T_STATES) row.classList.toggle(status, status === task.status);
    row.classList.toggle('off', tClosed(task));
  }
  button._taskStateChange?.(snapshot);
}
const tStateTold = new WeakSet();   // failures already said, so a later repaint does not repeat them
taskStateSubscribe((scope, id, snapshot) => {
  for (const task of [...(state.myTasks || []), ...(state.tasks || [])]) {
    if (task.id === id && (tSlug(task) || null) === scope) Object.assign(task, snapshot.task);
  }
  const key = JSON.stringify([scope, id]);
  let at = null, shown = false;
  for (const button of document.querySelectorAll('[data-task-state-key]')) {
    if (button.dataset.taskStateKey !== key) continue;
    taskStatePaintControl(button, snapshot);
    at ||= button; shown ||= !!button._taskStateChange;
  }
  // The Task page writes the reason under its title; for a row it is said once at the bottom of the pane.
  if (snapshot.error && !shown && !tStateTold.has(snapshot.error)) say(uiFailure(snapshot.error), {at, error: snapshot.error.code !== 'signoff_required'});
  if (snapshot.error) tStateTold.add(snapshot.error);
});


async function tOpenTask(id) {
  const project = state.project;
  if (!project) return;
  let t = taskById(id, project);
  if (!t) {
    try { t = await tFetchTask(project, id); }
    catch (error) { say(error.httpStatus === 404 || error.message === 'Task is no longer available.' ? 'Task is no longer available.' : 'Could not load task.', {error: true}); return; }
    if (state.project !== project) return;
  }
  return tDetail(t);
}

// Build only a canonical reference; the parent owns the record workspace and
// any iframe may disappear as soon as navigation begins.
function taskRecordReference(task, scopeSlug = undefined) {
  if (!task?.id) return null;
  const hasId = Object.hasOwn(task, 'project_id') && task.project_id !== undefined;
  const project = task.project || null;
  let id = hasId ? task.project_id : project?.id ?? project?.project_id;
  let slug = task.project_slug || project?.slug || scopeSlug || null;
  if (id === null) {
    if (slug) return null;
    return {type:'task', id:task.id, project_id:null, project_slug:null, label:task.label || task.title || null, task_type:task.task_type || null};
  }
  const list = state.projects || [];
  const byId = id != null ? list.find(b => (b.id ?? b.project_id) === id) : null;
  const bySlug = slug ? list.find(b => b.slug === slug) : null;
  if (id == null && bySlug) id = bySlug.id ?? bySlug.project_id;
  if (!slug && byId) slug = byId.slug;
  if (id == null || !slug || !list.some(b => (b.id ?? b.project_id) === id && b.slug === slug)) return null;
  return {type:'task', id:task.id, project_id:id, project_slug:slug, label:task.label || task.title || null, task_type:task.task_type || null};
}
function taskOpenReference(task, scopeSlug = undefined) {
  const reference = taskRecordReference(task, scopeSlug);
  if (!reference) { say('This task’s project is unavailable.', {error: true}); return Promise.resolve(false); }
  return agentOpenRecordReference(reference);
}

// The Task page inside an open record (js/record-workspace.js). A choice saves at once; the title and the type fields have Save
// and Discard. A save changes on the page only what it changed on the Task, so typed text, the caret and the scroll position stay.
function tDetail(t, {host = null, navigate = null, relatedMount = null, onMount = null, onCanonical = null} = {}) {
  if (!host) return taskOpenReference(t, t.project || Object.hasOwn(t, 'project_id') ? undefined : state.project);
  const project = tSlug(t);
  // The revision of the last whole copy read. A list elsewhere can show a newer revision with only a few fields; writing against
  // that one with older values here could undo someone else's change, so the Task is read whole again first.
  let whole = Number(t.revision) || 0;
  Object.assign(t, taskStateObserve(project, t));
  const none = s => `<span class="none">${esc(s)}</span>`;
  const stateChip = task => !taskShowsState(task) ? taskTypeIcon(task.task_type) + customerStateChip(task) : `<span class="task-state-chip"><span class="sdot ${esc(task.status)}" aria-hidden="true"></span>${esc(T_LABEL[task.status] || task.status)}</span>`;
  const relatedTask = task => `<button type="button" class="chip task-link-chip" data-open-task="${esc(task.id)}" title="${esc(task.title)}">${stateChip(task)} ${esc(tChipLabel(task.title))}</button>`;
  const small = (label, attrs) => `<button type="button" class="btn-line btn-sm" ${attrs}>${esc(label)}</button>`;
  // Each field by name: its label, what it shows for the Task as last read (nothing hides the row), and a line of help.
  // A field that holds something typed shows a constant frame and is brought up to date in `refresh`.
  const fields = {
    assignees: ['Assignees', () => '<button class="selbtn" id="td-who" type="button"><span class="v"></span></button>'],
    due: ['Due', () => '<input id="td-due" class="ef-control" type="date">'],
    following: ['Following', () => `<button type="button" class="btn-line btn-sm" data-task-follow role="switch" aria-label="Following" aria-checked="${!!t.following}"${t.following && t.follow_reason ? ` title="You follow this task as its ${esc(String(t.follow_reason).replace(/_/g, ' '))}"` : ''}>${t.following ? 'On' : 'Off'}</button>`],
    snoozed: ['Snoozed', () => t.snoozed_until ? esc(taskSnoozeLabel(t) || 'Snooze ended ' + workDate(t.snoozed_until)) : none('not snoozed')],
    tags: ['Tags', () => '<div data-tag-picker></div>'],
    parent: ['Parent', () => t.parent ? `${relatedTask(t.parent)} ${small('Change', 'data-parent-set aria-label="Change parent"')} ${small('Remove', 'data-parent-clear aria-label="Remove parent"')}` : small('Set parent', 'data-parent-set')],
    children: ['Children', () => (t.children || []).map(relatedTask).join(' ') + (t.children_has_more ? ' <span class="muted">and more</span>' : '')],
    child: ['Add a child', () => `<div class="task-child-add"><input class="ef-control" aria-label="New child task title" placeholder="Title of the new task" maxlength="1000">${small('Add', 'data-child-add aria-label="Add child task"')}</div>`],
    depends: ['Depends on', () => {
      const blockers = t.blockers || (t.blocked_by || []).map(id => ({id, title: null}));
      return blockers.length ? `<span class="task-dependency-chips">${blockers.map(task => task.title ? `<button type="button" class="chip" data-open-task="${esc(task.id)}" title="${esc(task.title)}">${esc(task.title)}</button>` : '<button type="button" class="chip" disabled>Unavailable task</button>').join(' ')}</span>` : '';
    }, 'For information only: it never blocks this task or changes its state.'],
    informs: ['Informs', () => (t.blocks || []).length ? esc(`${t.blocks.length} task${t.blocks.length === 1 ? '' : 's'}`) : ''],
    created: ['Created', () => esc([workDate(t.created_at || t.created), t.created_by_name].filter(Boolean).join(' · '))],
    updated: ['Updated', () => esc(workDate(t.updated_at || t.updated))],
  };
  const row = (name, label, help) => `<div class="fld" data-task-field="${name}"><div class="k">${esc(label)}</div><div class="v"><div class="fld-value"></div>${help ? `<small class="muted task-field-help">${esc(help)}</small>` : ''}</div></div>`;
  host.innerHTML = `<div class="tdetail">
    <div class="task-detail-heading">${taskShowsState(t) ? `<button class="ball task-status-control ${esc(t.status)}" id="td-status" type="button" aria-label="Status: ${esc(T_LABEL[t.status] || t.status)}"><span class="core"></span></button>` : tBall(t)}<div class="dtitle-wrap"><textarea class="dtitle editable-field ef-title" data-ef-single rows="1" maxlength="1000" aria-label="Task title">${esc(t.title)}</textarea>${efActionsHtml({save:'data-title-save',discard:'data-title-discard'})}</div><button class="task-snooze-control" id="td-snooze" type="button" aria-label="Later"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><circle cx="12" cy="12" r="8"/><path d="M12 7v5l3 2"/></svg></button></div>
    <div class="task-message" id="td-message" hidden><p role="status"></p><button type="button" class="btn-line btn-sm" id="td-reload" hidden>Load the latest</button></div>
    <div class="task-type-detail"></div>
    <div class="flds">${Object.entries(fields).map(([name, [label, , help]]) => row(name, label, help)).join('')}<div class="fld-more" data-task-extra></div></div>
    <section data-task-outcomes aria-label="Required outcomes" hidden></section>
    <h4>Linked tasks</h4><div class="task-cross-links"></div>
    <h4>Related context</h4><div id="td-work" class="small muted">Loading…</div>
  </div>`;
  const page = host.firstElementChild, find = selector => page.querySelector(selector);
  const alive = () => page.isConnected;
  const goTask = (id, label) => navigate({type: 'task', id, project_id: t.project_id ?? null, project_slug: project, label: label || id});

  // ---- the message under the title: why something was not saved, or that it waits for approval
  const messageBox = find('#td-message'), line = messageBox.querySelector('p'), reload = find('#td-reload');
  const tell = (text, {error = false, latest = false} = {}) => {
    if (!alive()) return;
    line.setAttribute('role', error ? 'alert' : 'status'); line.textContent = text;
    messageBox.dataset.kind = error ? 'error' : 'info'; messageBox.hidden = !text; reload.hidden = !latest;
  };
  const failed = error => tell(uiFailure(error), {error: error.code !== 'signoff_required', latest: error.code === 'revision_conflict'});

  // ---- the title
  const title = find('.dtitle');
  const titleField = efField(title, {onChange: () => titleActions.sync()});
  const titleTyped = () => title.value.trim() !== titleField.saved.trim();
  const discardTitle = () => { titleField.reset(); titleActions.sync(); };
  const saveTitle = () => {
    const value = title.value.trim();
    if (!value) { tell('A task needs a title.', {error: true}); return; }
    if (titleTyped()) void save({title: value}, 'the new title'); else discardTitle();
  };
  const titleActions = efActions(find('.dtitle-wrap .ef-actions'), {isDirty: titleTyped, onSave: saveTitle, onDiscard: discardTitle});
  Object.assign(titleField.opts, {onEscape: discardTitle, onEnter: () => { if (!titleActions.el.hidden) saveTitle(); }});

  // ---- the type, overview and record fields. The editor compares with its own copy of the Task, brought up to date in `refresh`.
  const TYPE_KEYS = ['id', 'task_type', 'record_type', 'overview', 'fields', 'customer_kind', 'customer_state', 'customer_profile', 'email_conversation_id'];
  const typeValues = () => Object.fromEntries(TYPE_KEYS.map(key => [key, t[key]]));
  const typeChanges = () => { try { return taskTypeChanges(typeTask, typeEditor.values()); } catch (_) { return null; } };
  const typeBox = find('.task-type-detail');
  let typeTask = typeValues(), typeEditor = null, typeActions = null;
  function mountType() {
    typeEditor?.dispose();
    typeBox.innerHTML = `${taskTypeFields(typeTask)}${efActionsHtml({save:'data-save-type',discard:'data-type-discard'})}${t.email_conversation_id ? ` ${small('Historical email reference', 'data-task-read-email')}` : ''}`;
    typeEditor = taskTypeMount(typeBox, project, typeTask, {saved: true});
    const discard = () => { typeEditor.reset(); typeActions.sync(); };
    typeActions = efActions(typeBox.querySelector('.ef-actions'), {isDirty: () => typeEditor.dirty(), onDiscard: discard, onSave: async () => {
      try {
        const changes = taskTypeChanges(typeTask, typeEditor.values());
        // Leaving Customer clears its profile and state, so that is confirmed first and sent explicitly.
        if (!Object.keys(changes).length || !await typeEditor.confirmConversion()) return;
        void save(changes, 'the new details');
      } catch (error) { tell(error.message, {error: true}); }
    }});
    efMount(typeBox, {onChange: () => typeActions.sync(), onEscape: discard});
  }
  typeBox.addEventListener('change', () => typeActions?.sync());
  mountType();

  // ---- saving: one write at a time, each against the revision the one before it returned. `set` may be a function of the Task as it
  // is when its turn comes, so a list is changed and never replaced by an older one.
  let queue = Promise.resolve(), writing = false;
  const waiting = {};   // how many writes of a field are on their way
  function save(set, what, field = '') {
    waiting[field] = (waiting[field] || 0) + 1;
    const run = queue.then(async () => {
      try { return alive() && await write(set, what); }
      catch (error) { failed(error); return false; }
      finally { writing = false; waiting[field]--; if (alive()) showChoices(); }
    });
    queue = run;
    return run;
  }
  async function write(change, what) {
    if (Number(t.revision) !== whole) await readTask();
    if (!alive()) return false;
    const set = typeof change === 'function' ? change() : change;
    writing = true;
    const reply = await twrite(t, {set, expected_revision: whole},
      (text, error) => tell(text, {error: true, latest: error.code === 'revision_conflict'}),
      () => {
        // What was sent is with the owner now; the page goes back to what the Task says until it is approved.
        if ('title' in set && title.value.trim() === set.title) discardTitle();
        if (taskSameValue(typeChanges(), set)) { typeEditor.reset(); typeActions.sync(); }
        tell(`Waiting for approval: ${what}. This page changes once it is approved.`);
      });
    if (!alive() || !reply) return false;
    settled();
    const fresh = reply.task || await tFetchTask(project, t.id);
    // The workspace owns a change of type: a handled result has replaced this page, or kept it on purpose.
    if (onCanonical && await onCanonical(fresh, {reload: false, body: {set}})) return true;
    refresh(fresh, set);
    return true;
  }

  // ---- showing the Task as last read
  const drawn = {};
  function drawField(name) {
    const cell = find(`[data-task-field="${name}"]`), html = fields[name][1]();
    if (drawn[name] === html) return;
    const box = cell.querySelector('.fld-value'), focused = box.contains(document.activeElement);
    drawn[name] = html; box.innerHTML = html; cell.hidden = !html;
    if (focused) box.querySelector('button, input')?.focus({preventScroll: true});
  }
  let tagPicker = null, tagsShown = [];
  // The due date and the tags show the Task again, also after a choice was refused.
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
    for (const name of Object.keys(fields)) drawField(name);
    find('#td-who .v').textContent = tAssigneeNames(t);
    // The values the type editor does not draw, an inactive record type's included, are listed read-only by their field id.
    const extra = taskFieldsLeftOver(t).map(([key, value]) => `<div class="k">${esc(key)}</div><div class="v">${esc(String(value))}${taskContextLink(value)}</div>`).join('');
    if (drawn.extra !== extra) find('[data-task-extra]').innerHTML = drawn.extra = extra;
    taskRecordTypesFor([t], () => { if (alive()) draw(); });
    const snooze = find('#td-snooze');
    snooze.title = taskSnoozeLabel(t) || 'Later'; snooze.setAttribute('aria-pressed', String(taskSnoozed(t)));
    tagPicker ||= tagPickerMount(find('[data-tag-picker]'), {project, labels: t.tags || [], label: 'Tags', onChange: saveTags});
    showChoices();
  }
  // Take a newer copy of this Task; `sent` is what this page just saved. What is typed and not saved stays, for the new revision,
  // and the page says so when someone else changed the same text meanwhile.
  const settled = () => tell(overtaken && (titleTyped() || typeEditor.dirty()) ? 'This task was changed elsewhere while you were typing. Save keeps your version; Discard shows the new one.' : '');
  function refresh(fresh, sent = null) {
    if (!alive() || Number(fresh.revision) < whole) return;
    const typedTitle = titleTyped() && title.value.trim() !== sent?.title, typedType = typeEditor.dirty() && !taskSameValue(typeChanges(), sent);
    const before = overtaken;
    whole = Number(fresh.revision) || 0;
    for (const key of Object.keys(t)) if (!(key in fresh) && key !== 'project') delete t[key];
    Object.assign(t, fresh, {project: t.project || fresh.project});
    Object.assign(t, taskStateObserve(project, t));
    const values = typeValues(), changed = !taskSameValue(values, typeTask);
    if (!sent && (typedTitle && t.title !== titleField.saved || typedType && changed)) overtaken = true;
    titleField.set(t.title, {keepTyped: typedTitle && title.value.trim() !== t.title}); titleActions.sync();
    Object.assign(typeTask, values);
    const keepType = typedType && typeEditor.dirty();
    if (!keepType && (changed || typeEditor.dirty())) mountType(); else typeActions.sync();
    draw();
    outcomes?.sync({...t}, {adopted: true});
    if (!titleTyped() && !typeEditor.dirty()) overtaken = false;
    if (overtaken !== before) settled();
  }
  async function readTask() { refresh(await tFetchTask(project, t.id)); return t; }
  let outcomes = null, popup = null, overtaken = false;
  draw();

  // ---- status
  const statusButton = find('#td-status');
  let ready = false, statusFailed = false;
  if (statusButton) {
    taskStateBind(statusButton, project, t, snapshot => {
      if (!ready || !alive()) return;
      if (snapshot.error) { statusFailed = true; failed(snapshot.error); }
      else if (statusFailed) { statusFailed = false; settled(); }
      if (!snapshot.pending && !writing && Number(t.revision) !== whole) void readTask().catch(() => {});   // the next write reads again
    });
    statusButton.onclick = () => dropdown(statusButton, T_STATES.filter(s => s !== 'needs_input').map(s => ({ value: s, label: T_LABEL[s], html: `<span class="towner">${tDotHtml(s)}<span class="tn">${T_LABEL[s]}</span></span>` })),
      v => { if (v !== (t.work_status ?? t.status)) taskStateSet(project, t, v); }, t.work_status ?? t.status);
  }
  ready = true;

  // ---- choices
  async function follow(button) {
    button.disabled = true;
    try { await workCall(project, 'tasks_follow', {task_id: t.id, following: !t.following}); await readTask(); settled(); }
    catch (error) { failed(error); }
    finally { button.disabled = false; }
  }
  // The same title keeps its request key, so a retry after a lost reply does not make a second child.
  let childRequest = null;
  async function addChild(button) {
    const input = find('.task-child-add input'), text = input.value.trim(); if (!text || button.disabled) return;
    if (childRequest?.title !== text) childRequest = {title: text, key: newRequestId()};
    button.disabled = true;
    try {
      await workCall(project, 'tasks_create', {title: text, parent_id: t.id}, {idempotency_key: childRequest.key});
      childRequest = null; if (input.value.trim() === text) input.value = '';
      await readTask(); settled();
    } catch (error) { failed(error); }
    finally { button.disabled = false; }
  }
  function openSnooze(anchor) {
    const later = until => { void save({snoozed_until: until}, 'the new time'); };
    laterMenu(anchor, date => later(date.toISOString()), {clear: taskSnoozed(t) ? () => later(null) : null});
  }
  page.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if (button.matches('[data-open-task]')) void Promise.resolve(goTask(button.dataset.openTask, button.title)).catch(failed);
    else if (button.matches('#td-who')) void tChooseAssignees(button, {project, read: readTask, why: () => line.textContent, save: (id, on) => save(() => {
      const others = tAssigneeIds(t).filter(other => other !== id);
      return {assignee_ids: on ? [...others, id] : others};
    }, 'the new assignees')}).catch(failed);
    else if (button.matches('#td-snooze')) openSnooze(button);
    else if (button.matches('[data-task-follow]')) void follow(button);
    else if (button.matches('[data-child-add]')) void addChild(button);
    else if (button.matches('[data-parent-clear]')) void save({parent_id: null}, 'the removed parent');
    else if (button.matches('[data-parent-set]')) workChooseTasks(project, [], chosen => {
      const parent = chosen.find(task => task.id !== t.id);
      if (parent) void save({parent_id: parent.id}, 'the new parent');
    });
    else if (button.matches('[data-task-read-email]')) navigate({type: 'email', id: t.email_conversation_id, project_id: t.project_id ?? null, project_slug: project, label: 'Historical email reference'});
    else if (button === reload) void (async () => {
      reload.disabled = true;
      try {
        const fresh = await tFetchTask(project, t.id);
        if (!alive() || onCanonical && await onCanonical(fresh, {reload: true})) return;
        refresh(fresh); settled();
      } catch (error) { tell(uiFailure(error, {load: true}), {error: true, latest: true}); }
      finally { reload.disabled = false; }
    })();
  });
  page.addEventListener('keydown', event => {
    if (event.key === 'Enter' && event.target.matches('.task-child-add input')) { event.preventDefault(); void addChild(find('[data-child-add]')); }
  });
  page.addEventListener('change', event => {
    if (!event.target.matches('#td-due')) return;
    // A year typed digit by digit passes through 0002 and 0202 before it is the one meant.
    const due = event.target.value;
    if (due !== (t.due || '') && (!due || due >= '1000')) void save({due}, 'the new due date', 'due');
  });

  // ---- the parts with their own reads
  if (typeof taskOutcomesMount === 'function') outcomes = taskOutcomesMount(find('[data-task-outcomes]'), project, {...t}, {onTask: fresh => refresh(fresh)});
  taskLinksMount(find('.task-cross-links'), project, t, {onTask: fresh => refresh(fresh), open: link => navigate({type: 'task', id: link.id || link.task_id, project_id: link.project_id ?? null,
    project_slug: link.project_slug ?? null, label: link.label || link.title || link.id || link.task_id})});
  const related = relatedMount?.(find('#td-work'), t) || null;

  const controller = {
    el: host, refresh,
    dirty: () => titleTyped() || typeEditor.dirty() || !!find('.task-child-add input')?.value.trim(),
    // The workspace found a newer version it did not open here, such as another type.
    changed: message => tell(message, {error: true, latest: true}),
    close() {
      popup?.close(); related?.dispose?.(); outcomes?.dispose(); typeEditor.dispose();
      if (host.contains(page)) host.replaceChildren();
    },
  };
  onMount?.(controller);
  if (typeof uiSpeed !== 'undefined') uiSpeed.ready('task');
  return controller;
}

function tControlPopover(anchor,html,label) {
  if(anchor._taskPopover?.isConnected){anchor._taskPopover.hidePopover();return null;}
  const el=document.createElement('div');el.className='menu task-controls-popover';el.popover='auto';
  el.setAttribute('aria-label',label);el.innerHTML=html;
  (anchor.closest('.tdetail') || document.body).appendChild(el);
  anchor._taskPopover=el;anchor.setAttribute('aria-expanded','true');
  const close=()=>{if(el.isConnected)el.hidePopover();el.remove();anchor.setAttribute('aria-expanded','false');};
  el.addEventListener('toggle',event=>{if(event.newState==='closed'){el.remove();anchor.setAttribute('aria-expanded','false');}});
  el.showPopover();
  const rect=anchor.getBoundingClientRect();
  el.style.left=Math.max(8,Math.min(rect.left,innerWidth-el.offsetWidth-8))+'px';
  el.style.top=Math.max(8,Math.min(rect.bottom+6,innerHeight-el.offsetHeight-8))+'px';
  el.querySelector('input,select,button')?.focus();
  return {el,close};
}

// Pick who a Task is assigned to; each tick saves one change, `save(id, on)`. The Task is read again when the picker opens, and
// someone the project no longer offers stays in the list, named and ticked, until the owner takes them off.
async function tChooseAssignees(anchor, {project, read, save, why}) {
  if (anchor._taskPopover?.isConnected) { anchor._taskPopover.hidePopover(); return; }
  anchor.setAttribute('aria-busy', 'true');
  let offered, task;
  try { [{assignees: offered}, task] = await Promise.all([workCall(project, 'assignees_list'), read()]); }
  finally { anchor.removeAttribute('aria-busy'); }
  if (!anchor.isConnected) return;
  const now = tPeople(task);
  if (!now) throw new Error('Could not read who this task is assigned to, so it cannot be changed here.');
  const people = (offered || []).map(person => ({...person, name: person.display_name || person.name}));
  for (const person of now) if (!people.some(other => other.id === person.id)) people.push({...person, gone: true});
  const note = person => person.gone ? 'no longer available' : person.is_owner ? 'owner' : '';
  const popup = tControlPopover(anchor, `<fieldset class="task-assignee-choices"><legend>Assignees</legend>${people.map(person => `<label><input type="checkbox" value="${esc(person.id)}" ${tAssigneeIds(task).includes(person.id) ? 'checked' : ''}><span class="towner">${tPersonAvatar(person)}<span class="tn">${esc(tPersonName(person))}</span>${note(person) ? `<small class="muted">${note(person)}</small>` : ''}</span></label>`).join('')}</fieldset><p class="ferr" role="alert" hidden></p><div class="task-popover-actions"><button type="button" class="btn-line btn-sm" data-assignee-done>Done</button></div>`, 'Assignees');
  if (!popup) return;
  const boxes = [...popup.el.querySelectorAll('input')], problem = popup.el.querySelector('.ferr');
  let waiting = 0;
  for (const box of boxes) box.onchange = async () => {
    problem.hidden = true; waiting++;
    const saved = await save(box.value, box.checked);
    waiting--;
    if (!popup.el.isConnected) return;
    if (!saved) { problem.textContent = why() || 'This was not saved.'; problem.hidden = false; }
    // Once nothing is on its way, the boxes show who is assigned now.
    if (!waiting) for (const other of boxes) other.checked = tAssigneeIds(task).includes(other.value);
  };
  popup.el.querySelector('[data-assignee-done]').onclick = popup.close;
}

// ---------------------------------------------------------------- wiring
function tWireHead(p, from, onTab) {
  const tabs = [...p.querySelectorAll(".ttab")];
  const select = v => {
    onTab(v);
    const selected = p.querySelector(`.ttab[data-v="${v}"]`);
    if (selected) selected.focus({ preventScroll: true });
  };
  tabs.forEach((b, i) => {
    b.onclick = () => { if (!b.classList.contains("on")) select(b.dataset.v); };
    b.onkeydown = e => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
      e.preventDefault();
      const next = e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1 : (i + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
      select(tabs[next].dataset.v);
    };
  });
  moveTInd(p, from);
}
// .thead (tabs included) is rebuilt from scratch on every switch, so .tind is a brand-new node each
// time: left to its own devices it'd render at its CSS default (translateX(0), i.e. sat under the
// first tab) for a frame before jumping to the real target. Instead, plant it at the tab we came FROM
// with transitions off, force a reflow, then re-enable transitions and slide to the real target.
function moveTInd(p, from) {
  const on = p.querySelector(".ttab.on"), ind = p.querySelector(".tind");
  if (!on || !ind) return;
  const fromBtn = from && p.querySelector(`.ttab[data-v="${from}"]`);
  if (fromBtn && fromBtn !== on) {
    ind.style.transition = "none";
    ind.style.width = `${fromBtn.offsetWidth}px`;
    ind.style.transform = `translateX(${fromBtn.offsetLeft - ind.offsetLeft}px)`;
    ind.hidden = false;
    ind.offsetHeight;          // force reflow so the line above commits before transitions come back
    ind.style.transition = "";
  } else {
    ind.hidden = false;
  }
  ind.style.width = `${on.offsetWidth}px`;
  ind.style.transform = `translateX(${on.offsetLeft - ind.offsetLeft}px)`;
}

// Presentation subtypes share Task identity, permissions, state and discussion.
const TASK_TYPE_LABELS = {task: 'Task', story: 'Story', customer: 'Customer', email: 'Email'};
const TASK_SPECIAL_TYPES = ['story', 'customer', 'email'];
function taskTypeIcon(type) {
  if(!TASK_SPECIAL_TYPES.includes(type))return '';
  return `<span class="task-type-icon task-type-icon-${type}" role="img" aria-label="${TASK_TYPE_LABELS[type]}" title="${TASK_TYPE_LABELS[type]}"></span>`;
}
// Record types extensions add on top of the Task types: the owner's list of active types from tasks_config_get. A record is
// stored as its base type with `record_type` set, so everything keyed by `task_type` (icons, panels, Focus) treats it as its
// base; only its label and its extra fields come from here. A record whose type is not in the list shows as its base type.
let taskRecordTypes = [];
// Read when a type editor opens (`ahead` may have the answer already); resolves true when the list is no longer the one the caller painted from.
async function taskRecordTypesLoad(ahead = null) {
  const painted = taskRecordTypes;
  try {
    const data = await uiReads.read('task-record-types', async () => await ahead?.() || workCall(null, 'tasks_config_get'));
    const list = Array.isArray(data?.record_types) ? data.record_types : [];
    if (JSON.stringify(list) !== JSON.stringify(taskRecordTypes)) taskRecordTypes = list;
    return taskRecordTypes !== painted;
  } catch (_) { taskRecordTypesOnce = null; return false; }
}
// A view that shows these Tasks' type labels: with a record type among them the list is read, once per page (a failed read is
// tried again), and `repaint` runs when the labels were painted from another list. Without one nothing is read.
let taskRecordTypesOnce = null;
function taskRecordTypesFor(tasks, repaint, ahead = null) {
  if (!tasks.some(task => task?.record_type)) return;
  const painted = taskRecordTypes;
  taskRecordTypesOnce ||= taskRecordTypesLoad(ahead);
  void taskRecordTypesOnce.then(() => { if (taskRecordTypes !== painted) repaint(); });
}
const taskRecordType = task => task?.record_type ? taskRecordTypes.find(item => item.id === task.record_type && item.based_on === task.task_type) || null : null;
// A record field whose value is exactly `node:<id>`, in any record type, names that Context object (the id form is
// js/context-published.js's). Its link opens the object in the Context view.
const taskContextRef = value => pubRefKind(value) === 'node';
const taskContextLink = value => taskContextRef(value) ? `<a class="task-context-link" href="${esc(globalContextObjectRoute(value))}">Open in Context</a>` : '';
// The type a Task is shown as: its active record type's label, else its base type's.
const taskTypeLabel = task => taskRecordType(task)?.label || TASK_TYPE_LABELS[task?.task_type] || 'Task';
// The Type select's options: the base types, then each active record type by label, as `<base>:<record type>`. With
// `sameBase` only the Task's own base type and the record types on it are offered, so the base never changes.
function taskTypeOptionsHtml(task = {}, {sameBase = false} = {}) {
  const base = task.task_type || 'task', record = taskRecordType(task), selected = record ? `${record.based_on}:${record.id}` : base;
  const options = [...Object.entries(TASK_TYPE_LABELS).filter(([value]) => sameBase ? value === base : value !== 'email' || task.task_type === 'email'),
    ...taskRecordTypes.filter(item => !sameBase || item.based_on === base).map(item => [`${item.based_on}:${item.id}`, esc(item.label)])];
  return options.map(([value, label]) => `<option value="${esc(value)}" ${selected === value ? 'selected' : ''}>${label}</option>`).join('');
}
// One "<Label> details" fieldset per active record type, shown while that type is chosen; values come from the Task's fields.
function taskRecordFieldsHtml(task = {}) {
  const values = task.fields || {};
  const control = field => {
    const attrs = `data-record-field="${esc(field.id)}" data-record-kind="${esc(field.type)}"`, value = values[field.id];
    if (field.type === 'bool') return `<label class="ef-label"><input type="checkbox" ${attrs} ${value === true ? 'checked' : ''}> ${esc(field.label)}</label>`;
    if (field.type === 'enum') {
      // A stored value that is not one of the choices shows as its own selected option.
      const choices = field.values || [], own = value != null && value !== '' && !choices.some(choice => choice === value) ? [value] : [];
      return `<label class="ef-label">${esc(field.label)}<select class="ef-control" ${attrs}><option value=""></option>${[...own, ...choices].map(choice => `<option value="${esc(choice)}" ${choice === value ? 'selected' : ''}>${esc(choice)}</option>`).join('')}</select></label>`;
    }
    const input = field.type === 'int' ? 'number" step="1' : field.type === 'date' ? 'date' : 'text';
    const box = `<label class="ef-label">${esc(field.label)}<input class="editable-field" type="${input}" ${attrs} autocomplete="off" value="${esc(value ?? '')}"></label>`;
    const link = taskContextLink(value);
    return link ? `<div class="task-record-ref">${box}${link}</div>` : box;
  };
  return taskRecordTypes.map(item => `<fieldset class="task-record-fields global-task-wide" data-task-record="${esc(item.id)}" hidden><legend>${esc(item.label)} details</legend>${(item.fields || []).map(control).join('')}</fieldset>`).join('');
}
// The Task's custom values its active record type does not draw, by field id: what the detail lists read-only, an inactive
// record type's leftover values included.
function taskFieldsLeftOver(task = {}) {
  const drawn = new Set((taskRecordType(task)?.fields || []).map(field => field.id));
  const fields = task.fields && typeof task.fields === 'object' ? task.fields : {};
  return Object.entries(fields).filter(([id]) => !drawn.has(id));
}
// A Customer's free-text state label. It is a label only and never moves the Task's status.
const customerStateText = task => task?.task_type === 'customer' ? String(task.customer_state || '') : '';
const customerStateChip = task => customerStateText(task) ? `<span class="customer-state-chip" title="Customer state">${esc(customerStateText(task))}</span>` : '';
const CUSTOMER_PROFILE_FIELDS = [['company', 'Company'], ['contact_name', 'Contact name'], ['email', 'Email'], ['phone', 'Phone'], ['website', 'Website']];
const customerNormalizeState = value => String(value || '').replace(/\s+/gu, ' ').trim();
// The comparison key the engine uses for a label: whitespace-collapsed, Unicode-normalized and case-folded.
const customerStateKey = value => customerNormalizeState(String(value || '').normalize('NFKC').toUpperCase().toLowerCase().normalize('NFKC'));
let customerFieldSequence = 0;
// Typed Customer fields shared by the create form, the generic type editor and the Customer context panel.
function customerFieldsHtml(task = {}) {
  const profile = task.customer_profile || {}, list = `customer-states-${++customerFieldSequence}`;
  const text = ([key, label]) => `<label class="ef-label">${label}<input class="editable-field" data-customer-profile="${key}" maxlength="500" autocomplete="off" value="${esc(profile[key] || '')}"></label>`;
  return `<fieldset class="task-customer-fields global-task-wide" data-task-customer hidden><legend>Customer details</legend>
    <label class="ef-label">Kind<select class="ef-control" data-customer-kind><option value="person" ${task.customer_kind !== 'company' ? 'selected' : ''}>Person</option><option value="company" ${task.customer_kind === 'company' ? 'selected' : ''}>Company</option></select></label>
    ${CUSTOMER_PROFILE_FIELDS.map(text).join('')}
    <label class="ef-label">State<input class="editable-field" data-customer-state maxlength="120" list="${list}" autocomplete="off" placeholder="Prospect, active, …" value="${esc(task.customer_state || '')}"></label><datalist id="${list}" data-customer-state-options></datalist>
    <p class="muted" data-customer-state-status role="status" aria-live="polite"></p>
    <label class="ef-label global-task-wide">Notes<textarea class="editable-field" data-customer-notes rows="3" maxlength="20000">${esc(profile.notes || '')}</textarea></label></fieldset>`;
}
function customerFieldsRead(root) {
  const profile = {};
  for (const [key] of CUSTOMER_PROFILE_FIELDS) profile[key] = root.querySelector(`[data-customer-profile="${key}"]`).value.trim();
  profile.notes = root.querySelector('[data-customer-notes]').value;
  return {customer_kind: root.querySelector('[data-customer-kind]').value, customer_state: customerNormalizeState(root.querySelector('[data-customer-state]').value), customer_profile: profile};
}
// Suggestions are the states already used in this exact scope (project or Global); a failed read leaves free text usable.
function customerStatesMount(root, project) {
  const list = root.querySelector('[data-customer-state-options]'), status = root.querySelector('[data-customer-state-status]');
  let generation = 0;
  async function load() {
    const own = ++generation;
    status.textContent = 'Loading suggestions…';
    try {
      const data = await workCall(project, 'tasks_config_get');
      if (own !== generation || !root.isConnected) return;
      list.replaceChildren(...(data.customer_states || []).map(label => { const option = document.createElement('option'); option.value = label; return option; }));
      status.textContent = '';
    } catch (error) {
      if (own !== generation || !root.isConnected) return;
      status.textContent = 'State suggestions unavailable. ';
      const retry = document.createElement('button'); retry.type = 'button'; retry.className = 'btn-line btn-sm'; retry.textContent = 'Try again'; retry.onclick = load;
      status.append(retry);
    }
  }
  // A saved new label joins the choices at once; the next read confirms the scope's stored vocabulary.
  function extend(label) {
    const key = customerStateKey(label);
    if (!key || [...list.options].some(option => customerStateKey(option.value) === key)) return;
    const option = document.createElement('option'); option.value = customerNormalizeState(label); list.append(option);
  }
  return {load, extend, dispose() { generation++; }};
}
// `overviewOwned`: an existing Story or Customer edits its overview in the record panel, so the generic editor hides it.
function taskTypeFields(task = {}, {sameBase = false} = {}) {
  const ownedElsewhere = !!task.id && ['story', 'customer'].includes(task.task_type);
  return `<div class="task-type-editor global-task-wide"><label class="ef-label">Type<select class="ef-control" data-task-type aria-label="Task type">${taskTypeOptionsHtml(task, {sameBase})}</select></label>
    <label class="ef-label" data-task-overview-field ${ownedElsewhere ? 'hidden' : ''}>Overview<textarea class="editable-field" data-task-overview aria-label="Overview" rows="3" maxlength="20000" placeholder="Context, current situation and next steps…">${esc(task.overview || '')}</textarea></label>
    ${customerFieldsHtml(task)}${taskRecordFieldsHtml(task)}
    </div>`;
}
// What the type editor changed relative to the Task as last known. A type change sends every deliberate value;
// an unchanged Story or Customer is edited in its record panel, so the generic editor sends none of its fields.
const taskSameValue = (a, b) => JSON.stringify(a, (_, v) => v && typeof v === 'object' && !Array.isArray(v) ? Object.fromEntries(Object.entries(v).sort(([x], [y]) => x < y ? -1 : x > y ? 1 : 0)) : v) === JSON.stringify(b, (_, v) => v && typeof v === 'object' && !Array.isArray(v) ? Object.fromEntries(Object.entries(v).sort(([x], [y]) => x < y ? -1 : x > y ? 1 : 0)) : v);
// A record type and its fields are sent only when they changed, also for a Story or Customer.
function taskTypeChanges(task, values) {
  const type = task.task_type || 'task';
  if (values.task_type !== type) return values;
  const known = {task_type: type, overview: task.overview || '', customer_kind: task.customer_kind ?? null, customer_state: task.customer_state || '', customer_profile: task.customer_profile || {},
    record_type: task.record_type ?? null, fields: task.fields || {}};
  const changed = ([key, value]) => !taskSameValue(value, known[key]);
  if (task.id && ['story', 'customer'].includes(type)) return Object.fromEntries(Object.entries(values).filter(([key]) => key === 'record_type' || key === 'fields').filter(changed));
  return Object.fromEntries(Object.entries(values).filter(changed));
}
// Shared confirmation for a deliberate, destructive conversion. Resolves false on cancel, Escape or backdrop.
function taskConfirm({title, message, confirmLabel}) {
  return new Promise(resolve => {
    let settled = false;
    const finish = value => { if (!settled) { settled = true; resolve(value); } };
    modal({title: esc(title), stack: true, width: 440, body: `<p>${esc(message)}</p>`,
      actions: [{label: 'Cancel', onClick: close => { finish(false); close(); }}, {label: confirmLabel, primary: true, onClick: close => { finish(true); close(); }}],
      onClose: () => finish(false)});
  });
}
// `saved`: the owner wires Save / Discard for these fields itself (the Task detail); otherwise every field is live.
// `sameBase`: the editor was drawn with `taskTypeFields(task, {sameBase: true})` and is redrawn the same way.
function taskTypeMount(host, project, task = {}, {saved = false, sameBase = false} = {}) {
  const type=host.querySelector('[data-task-type]');
  const customerBox=host.querySelector('[data-task-customer]'), overviewField=host.querySelector('[data-task-overview-field]');
  const originalType=task.task_type || 'task', ownedElsewhere=!!task.id && ['story','customer'].includes(originalType);
  // A record type is chosen as `<base>:<record type>`. The record's own type comes from the Task, never from the select,
  // so a select that already holds an unsaved choice when the editor is mounted again does not become the original.
  const base=()=>type.value.split(':')[0], recordChosen=()=>type.value.split(':')[1] || null;
  const recordOfTask=()=>typeof taskRecordType==='function'?taskRecordType(task)?.id || null:null;
  let originalRecord=recordOfTask(), originalValue=originalRecord?`${originalType}:${originalRecord}`:originalType;
  let disposed=false, confirmation=null;
  let statesLoaded=false;
  const states=customerStatesMount(customerBox,project);
  function update(){
    const showState=base()==='task';
    host.querySelectorAll('[data-task-status-field], #td-status').forEach(el=>{el.hidden=!showState;});
    const status=host.querySelector('[name=status]');if(status)status.disabled=!showState;
    // Existing Customers edit their details in the record panel; a conversion to Customer shows them here.
    customerBox.hidden=base()!=='customer' || originalType==='customer' && ownedElsewhere;
    if(base()==='customer' && !customerBox.hidden && !statesLoaded){statesLoaded=true;states.load();}
    if(overviewField)overviewField.hidden=ownedElsewhere && base()===originalType;
    host.querySelectorAll('[data-task-record]').forEach(box=>{box.hidden=box.dataset.taskRecord!==recordChosen();});
    // A Customer's title is its name.
    const title=host.querySelector('input[name=title]'), label=title?.closest('label');
    if(label && label.firstChild?.nodeType===Node.TEXT_NODE && /^(Title|Name)$/.test(label.firstChild.textContent.trim()))label.firstChild.textContent=base()==='customer'?'Name':'Title';
  }
  // The owner's edits mark the record field they touched; a field not touched keeps its stored value exactly.
  const touch=event=>{const input=event.target;if(input?.dataset?.recordField!==undefined)input.dataset.recordTouched='1';};
  host.addEventListener?.('input',touch);host.addEventListener?.('change',touch);
  // The record type values laid over the Task's other custom fields, which the write replaces as a whole. A touched field
  // that was emptied is left out.
  function recordFields(record){
    const fields={...(task.fields||{})}, definition=(typeof taskRecordTypes!=='undefined'?taskRecordTypes:[]).find(item=>item.id===record);
    host.querySelectorAll(`[data-task-record="${record}"] [data-record-field]`).forEach(input=>{
      if(!input.dataset.recordTouched)return;
      const name=input.dataset.recordField, kind=input.dataset.recordKind;
      let value=input.value===''?undefined:input.value;
      if(kind==='bool')value=input.checked?true:name in fields?false:undefined;
      else if(kind==='int'&&value!==undefined&&/^-?[0-9]+$/.test(value))value=Number(value);
      else if(kind==='enum'&&value!==undefined){
        const choice=(definition?.fields||[]).find(field=>field.id===name)?.values?.find(item=>String(item)===value);
        if(choice!==undefined)value=choice;
      }
      if(value===undefined)delete fields[name];else fields[name]=value;
    });
    return fields;
  }
  function recordReset(){
    const values=task.fields||{};
    host.querySelectorAll('[data-record-field]').forEach(input=>{
      delete input.dataset.recordTouched;
      const value=values[input.dataset.recordField];
      if(input.dataset.recordKind==='bool')input.checked=value===true;else input.value=value??'';
    });
  }
  // A record type switched on or off since the page loaded: the choices and fieldsets are drawn again from the new list.
  if(typeof taskRecordTypesLoad==='function')taskRecordTypesLoad().then(changed=>{
    if(!changed || disposed || !host.isConnected)return;
    // A choice the owner made is kept while it is still offered; otherwise the Task's own type is selected as drawn.
    const chosen=type.value, untouched=chosen===originalValue;
    type.innerHTML=taskTypeOptionsHtml(task,{sameBase});
    originalRecord=recordOfTask();originalValue=originalRecord?`${originalType}:${originalRecord}`:originalType;
    if(!untouched&&[...type.options].some(option=>option.value===chosen))type.value=chosen;
    host.querySelectorAll('[data-task-record]').forEach(box=>box.remove());
    customerBox.insertAdjacentHTML('afterend',taskRecordFieldsHtml(task));
    update();
  });
  type.onchange=update;
  update();
  if(!saved && typeof efMount==='function')efMount(host,{live:true});
  return {
    // Converting a Customer away clears its kind, state and profile; the owner confirms that first.
    async confirmConversion(){
      if(originalType!=='customer' || base()==='customer')return true;
      const selectedType=type.value;
      const message=`Changing this Customer to ${TASK_TYPE_LABELS[selectedType] || type.selectedOptions?.[0]?.textContent} clears its kind, state, profile and notes. Its conversation and links stay.`;
      if(!host.closest('.agfocus'))return taskConfirm({title:'Remove customer details?',message,confirmLabel:'Change type'});
      if(disposed || !host.isConnected || confirmation)return false;
      const children=[...host.children].map(node=>({node,hidden:node.hidden,inert:node.inert}));
      const panel=document.createElement('section');panel.className='task-type-confirm';panel.setAttribute('aria-label','Remove customer details?');
      const heading=document.createElement('h3');heading.textContent='Remove customer details?';
      const text=document.createElement('p');text.textContent=message;
      const cancel=document.createElement('button');cancel.type='button';cancel.textContent='Cancel';
      const accept=document.createElement('button');accept.type='button';accept.className='btn';accept.textContent='Change type';
      panel.append(heading,text,cancel,accept);children.forEach(({node})=>{node.hidden=true;node.inert=true;});host.append(panel);
      return new Promise(resolve=>{
        const finish=accepted=>{
          if(!confirmation)return;
          confirmation=null;panel.remove();children.forEach(({node,hidden,inert})=>{node.hidden=hidden;node.inert=inert;});
          const ok=accepted && !disposed && host.isConnected && type.value===selectedType;
          if(!disposed && host.isConnected)type.focus?.();
          resolve(ok);
        };
        confirmation=finish;cancel.onclick=()=>finish(false);accept.onclick=()=>finish(true);
        panel.onkeydown=event=>{if(event.key==='Escape'){event.preventDefault();event.stopPropagation();finish(false);}};
        cancel.focus();
      });
    },
    values(){
      // The legacy email link is display-only: it is never sent in a create, update or type change.
      const task_type=base(), record=recordChosen(), values={task_type};
      if(!overviewField?.hidden)values.overview=host.querySelector('[data-task-overview]').value;
      if(task_type==='customer'&&!customerBox.hidden)Object.assign(values,customerFieldsRead(customerBox));
      else if(task_type==='customer'&&originalType!=='customer')values.customer_kind='person';
      else if(originalType==='customer'&&task_type!=='customer')Object.assign(values,{customer_kind:null,customer_state:'',customer_profile:{}});
      // A record type is sent while one is chosen, and cleared only when the Task had one drawn here (an inactive one stays).
      if(record)Object.assign(values,{record_type:record,fields:recordFields(record)});
      else if(originalRecord)values.record_type=null;
      return values;
    },
    // Back to the Task as last known: type, overview and Customer fields.
    reset(){
      type.value=originalValue;
      recordReset();
      const overview=host.querySelector('[data-task-overview]');if(overview)overview.value=task.overview||'';
      const profile=task.customer_profile||{};
      host.querySelectorAll('[data-customer-profile]').forEach(input=>{input.value=profile[input.dataset.customerProfile]||'';});
      const notes=host.querySelector('[data-customer-notes]');if(notes)notes.value=profile.notes||'';
      const kind=host.querySelector('[data-customer-kind]');if(kind)kind.value=task.customer_kind==='company'?'company':'person';
      const customerState=host.querySelector('[data-customer-state]');if(customerState)customerState.value=task.customer_state||'';
      update();
      if(typeof efSettle==='function')efSettle(host);
    },
    // True while the editor holds a change that has not been saved.
    dirty(){try{return Object.keys(taskTypeChanges(task,this.values())).length>0;}catch(_){return true;}},
    dispose(){disposed=true;confirmation?.(false);states.dispose();},
  };
}
function taskEmailOpen(task) {
  if(task.email_conversation_id)historicalEmailOpen();
}

// The Project creation controller owns only its Focus content. No callback or
// DOM node crosses from an embedded document into the parent.
function taskProjectCreateMount(host, session, project, initial, onCreated) {
  host.innerHTML = `<section class="task-create-project"><form data-project-create><label>Title<input class="inp" name="title" required maxlength="1000" value="${esc(initial.title || '')}" autocomplete="off"></label>${taskTypeFields(initial)}<p class="ferr" role="alert" data-project-error hidden></p><div class="task-inline-actions"><button type="button" data-project-cancel>Cancel</button><button type="submit" class="btn-main" data-project-submit>Create</button></div></form><section data-project-discard hidden aria-label="Discard task draft"><p data-project-discard-message></p><button type="button" class="btn-main" data-project-keep>Keep editing</button><button type="button" class="btn-line" data-project-discard-confirm>Discard</button></section></section>`;
  const form = host.querySelector('[data-project-create]'), error = host.querySelector('[data-project-error]');
  const panel = host.querySelector('[data-project-discard]'), submit = host.querySelector('[data-project-submit]');
  const editor = taskTypeMount(form, project, initial);
  let alive = true, busy = false, submission = null, decision = null;
  const title = form.elements.title;
  const baselineTitle = title.value;
  let baseline;
  try { baseline = JSON.stringify(editor.values()); } catch (_) { baseline = null; }
  const dirty = () => {
    try { return title.value !== baselineTitle || baseline === null || JSON.stringify(editor.values()) !== baseline; }
    catch (_) { return true; }
  };
  const restore = () => { panel.hidden = true; form.hidden = false; form.inert = false; title.focus(); };
  const settle = value => { const resolve = decision; decision = null; if (resolve) resolve(value); };
  const beforeLeave = () => {
    if (busy) return false;
    if (!submission && !dirty()) return true;
    if (decision) return false;
    form.hidden = true; form.inert = true; panel.hidden = false;
    host.querySelector('[data-project-discard-message]').textContent = submission
      ? 'The request may have succeeded. Discarding this draft does not undo it. Keep editing to retry the same request.'
      : 'Discard this unsaved task?';
    host.querySelector('[data-project-keep]').focus();
    return new Promise(resolve => { decision = resolve; });
  };
  host.querySelector('[data-project-keep]').onclick = () => { restore(); settle(false); };
  host.querySelector('[data-project-discard-confirm]').onclick = () => settle(true);
  host.querySelector('[data-project-cancel]').onclick = () => { void session.close(); };
  session.setBeforeLeave(beforeLeave);
  form.onsubmit = async event => {
    event.preventDefault();
    if (busy || !alive) return;
    try {
      if (!submission) {
        if (!form.reportValidity()) return;
        const values = editor.values(), taskTitle = title.value.trim();
        if (!taskTitle) { error.textContent = 'A title is required.'; error.hidden = false; return; }
        busy = true;
        const {assignees} = await workCall(project, 'assignees_list');
        if (!alive) return;
        const owner = assignees.find(person => person.is_owner);
        submission = {title:taskTitle,...values,assignee_ids:owner?[owner.id]:[],idempotency_key:newRequestId()};
      }
      busy = true; error.hidden = true; submit.disabled = true;
      form.querySelectorAll('input,select,textarea').forEach(el => { el.disabled = true; });
      const {task} = await workCall(project, 'tasks_create', submission, {idempotency_key:submission.idempotency_key});
      if (typeof task?.id !== 'string' || !task.id.trim()) throw Object.assign(new Error('Invalid create result.'), {code:'invalid_response'});
      submission = null;
      try { tGen++; clearEtagCache(); void refreshTasks(); } catch (_) { /* refresh is independent of creation */ }
      if (!alive) return;
      session.setBeforeLeave(null);
      await session.close();
      onCreated?.(task);
    } catch (failure) {
      if (!alive) return;
      if (failure.code === 'signoff_required') {
        // The request is stored and waits for a decision; sending it again would ask twice.
        submission = null; session.setBeforeLeave(null); await session.close();
        say('Waiting for approval. The task is created once it is approved.');
        return;
      }
      const uncertain = [408,429].includes(failure.httpStatus) || failure.httpStatus >= 500 || ['request_timeout','invalid_response'].includes(failure.code);
      const decided = !uncertain && ['validation_error','forbidden','not_found','revision_conflict'].includes(failure.code);
      if (decided) submission = null;
      error.textContent = submission ? 'Could not confirm creation. Retry to send the same request safely.' : uiFailure(failure);
      error.hidden = false;
      form.querySelectorAll('input,select,textarea').forEach(el => { el.disabled = !!submission; });
      submit.textContent = submission ? 'Retry' : 'Create';
    } finally { busy = false; if (alive) submit.disabled = false; }
  };
  title.focus();
  return () => { alive = false; settle(false); editor.dispose(); };
}

async function taskCreateProjectOpen(request, onCreated = null) {
  const slug = request?.project_slug, id = request?.project_id;
  let initial;
  try { initial = JSON.parse(JSON.stringify(request?.initial || {})); }
  catch (_) { say('This task draft is unavailable.', {error: true}); return null; }
  if (typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane) {
    return parent.taskCreateProjectOpen({project_slug:slug,project_id:id,initial});
  }
  const project = (state.projects || []).find(b => b.slug === slug && (b.id ?? b.project_id) === id);
  if (!project || !slug || id == null) { say('This task’s project is unavailable.', {error: true}); return null; }
  const origin = document.activeElement;
  return window.focusExpansion.open({title:'New task', mount(host, session) {
    return taskProjectCreateMount(host, session, slug, initial, task => {
      if (origin?.isConnected) onCreated?.(task);
    });
  }});
}
window.taskCreateProjectOpen = taskCreateProjectOpen;

function taskCreateDialog(slug, {onCreated = null, initial = {}} = {}) {
  const project = (state.projects || []).find(b => b.slug === slug);
  return taskCreateProjectOpen({project_slug: slug, project_id: project?.id ?? project?.project_id, initial}, onCreated);
}
