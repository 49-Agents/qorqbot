// One full-width pane per record; entries stay mounted in a bounded Back stack so edits, drafts and scroll survive.
const RW_MAX_STACK = 20;
// Unsaved CRM cell/stage edits, keyed by table scope so they survive tab switches.
const rwCrmDrafts = new Map();
const RW_CHAT_ICON = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 15a3 3 0 0 1-3 3H8l-4 3V6a3 3 0 0 1 3-3h10a3 3 0 0 1 3 3z"/><path d="M8 8h8M8 12h5"/></svg>';
const RW_PROJECT_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="7" width="18" height="14" rx="2"/><path d="M8 7V5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M3 12a24 24 0 0 0 18 0M10 13h4"/></svg>';
const RW_LINK_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 14 14 10M8 16l-1 1a4 4 0 0 1-6-6l4-4a4 4 0 0 1 6 0M16 8l1-1a4 4 0 0 1 6 6l-4 4a4 4 0 0 1-6 0"/></svg>';
const RW_FILE_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 3H5v18h14V8zM14 3v5h5M8 13h8M8 17h8"/></svg>';
const RW_TABLE_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M9 4v16"/></svg>';
// The page listing every table (tables.js), opened like a record so Back returns to it.
const RW_TABLES_REF = {type: 'tables', id: 'all', project_id: null, label: 'Tables', can_thread: false};
// Source types with a private Chat of their own; a Focus reference has one only with a conversation binding.
const RW_THREAD_TYPES = new Set(['task', 'signoff', 'project', 'reference', 'table']);
let rwPanelSequence = 0;

// null: no Tasks tab (the Work view is not loaded, or the Project has no reachable scope).
function rwTasksProject(record) {
  if (record?.source?.type !== 'project' || record.scopeMissing || !record.project || typeof agentWorkMount !== 'function') return null;
  return {id: record.source.id, slug: record.project, name: record.project_name || record.label};
}
function rwAutomationProject(record) {
  return record?.source?.type === 'project' && !record.scopeMissing ? {id: record.source.id} : null;
}
const rwDashboardLabel = record => ({project: 'Project', tables: 'Tables'})[record?.source?.type] || `${rwTypeLabel(record)} dashboard`;
function rwEsc(value) { return esc(value == null ? '' : value); }

// A bare id does not tell two scopes apart.
function rwSourceKey(source) {
  return source ? [source.type, source.project_id ?? 'global', source.id].join(':') : '';
}
function rwRecordKey(record) { return rwSourceKey(record.source); }
// Story dashboards expose hasUnsaved(), Customer dashboards dirty().
function rwDirty(dashboard) {
  if (typeof dashboard?.hasUnsaved === 'function') return !!dashboard.hasUnsaved();
  return typeof dashboard?.dirty === 'function' && !!dashboard.dirty();
}
function rwTypeLabel(record) {
  const source = record.source || {};
  if (source.type === 'task') {
    const task = {task_type: record.task_type || source.task_type, record_type: record.record_type ?? source.record_type};
    return typeof taskTypeLabel === 'function' ? taskTypeLabel(task) : TASK_TYPE_LABELS[task.task_type] || 'Task';
  }
  return {project: 'Project', tables: 'Tables', table: 'Table', signoff: 'Signoff', email: 'Email', reference: 'Reference',
    action: 'Action', job: 'Job', material: 'Material', person: 'Person', topic: 'Topic'}[source.type]
    || {data_tables: 'Table', documents: 'Document', action_logs: 'Action', agent_profiles: 'Agent', context_entities: 'Reference',
      owner_reminders: 'Reminder', routines: 'Routine', routine_runs: 'Routine run', jobs: 'Job'}[record.resource_type] || 'Record';
}
function rwTypeIcon(record) {
  const source = record.source || {}, {type} = source, kind = record.resource_type;
  const routine = name => (typeof RT_ICONS === 'object' && RT_ICONS[name]) || T_VIEW_ICON.calendar;
  if (type === 'project') return RW_PROJECT_ICON;
  if (type === 'signoff' || kind === 'signoffs') return T_VIEW_ICON.signoffs;
  const special = taskTypeIcon(record.task_type || source.task_type);
  if (special) return special;
  if (type === 'task') return T_VIEW_ICON.tasks;
  if (type === 'email') return '<span class="task-type-icon task-type-icon-email" role="img" aria-label="Email"></span>';
  if (type === 'table' || type === 'tables' || kind === 'data_tables') return RW_TABLE_ICON;
  if (kind === 'documents') return RW_FILE_ICON;
  if (type === 'action' || kind === 'action_logs') return T_VIEW_ICON.activity;
  if (kind === 'owner_reminders') return T_VIEW_ICON.calendar;
  if (kind === 'routines') return routine('active');
  if (type === 'job' || kind === 'jobs') return routine('logs');
  if (record.url || record.opening_target?.type === 'url') return RW_LINK_ICON;
  return T_VIEW_ICON.tasks;
}
// Everything a Task's page shows first, in one read: the Task, the first page of its timeline, its related records, the people it
// can be given to and, for a record type, the list of record types. `take(name)` gives a part's data once, to the first reader of
// that part. Null means "read it yourself": the part was taken before or it failed, this server does not have the read, or something
// changed since it began.
const RW_VIEW_MS = 3000, RW_CLICK_MS = 500;
// The kinds of change that can show on a Task's page: the Task, its timeline, who can be assigned, and any record related to it.
const RW_VIEW_KINDS = ['tasks', 'timeline', 'signoffs', 'documents', 'action_logs', 'tables', 'agents'];
function rwTaskView(record) {
  const taken = new Set();
  const project = record.project ? (state.projects || []).find(row => row.slug === record.project)?.id : null;
  const ask = () => {
    const began = dataChanges;
    return api(`/root/task-view?task_id=${encodeURIComponent(record.source.id)}&project=${encodeURIComponent(record.project || '')}`)
      .then(parts => ({parts, began, at: performance.now()})).catch(() => null);
  };
  const changed = view => dataChangedSince(view.began, RW_VIEW_KINDS, project), old = view => performance.now() - view.at > RW_VIEW_MS;
  const first = ask();
  let second = null;   // after a change the whole view is read once more; only when that one is void too, each part by its reader
  return {key: rwRecordKey(record), async take(name) {
    if (taken.has(name)) return null;
    taken.add(name);
    let view = await first;
    if (view?.parts?.task && changed(view) && (second || !old(view))) view = await (second ||= ask());
    const part = view?.parts?.[name];
    if (part?.status !== 'ok' || changed(view) || old(view)) return null;
    return coreData(cloneJson(part));
  }};
}
// The read starts with the press on a Task's row, for the opening that follows it. A press that ends elsewhere drops it.
let rwTaskPressed = null;
function rwTaskPress(record) {
  if (record?.source?.type !== 'task' || record.scopeMissing) return;
  const view = rwTaskPressed = rwTaskView(record);
  const over = event => {
    for (const type of ['pointerup', 'pointercancel']) window.removeEventListener(type, over, true);
    // The click follows the pointerup, on a touch screen some time later.
    setTimeout(() => { if (rwTaskPressed === view) rwTaskPressed = null; }, event.type === 'pointerup' ? RW_CLICK_MS : 0);
  };
  for (const type of ['pointerup', 'pointercancel']) window.addEventListener(type, over, true);
}
function rwRecordFromItem(item, options = {}) {
  if (!item) return null;
  const binding = item.conversation || null;
  const source = item.resolved_source || item.source
    || (binding?.type === 'reference' ? {...binding, label: item.reference?.title || item.label, resource_type: 'focus_cards'} : null);
  if (!source?.type || !source.id) return null;
  // An explicit null project_id means Global and never falls back to another scope.
  const scoped = [source, item.source, item.conversation].find(value => value && Object.hasOwn(value, 'project_id'));
  const projectId = scoped ? scoped.project_id : null;
  // A project id without a resolvable slug is reported as scopeMissing, never routed to /root.
  const project = projectId == null ? (scoped ? null : options.project || null)
    : source.project_slug || item.context_project_slug
      || (typeof state !== 'undefined' && (state.projects || []).find(row => [row.id, row.project_id, row.slug].includes(projectId))?.slug) || null;
  const first = key => source[key] || item[key] || null;
  return {
    source: {type: source.type, id: source.id, project_id: projectId},
    project, project_name: source.project_name || null,
    label: source.type === 'project' ? source.label || source.project_name || 'Project'
      : source.label || item.label || source.title || item.reference?.title || 'Record',
    task_type: first('task_type') || '', record_type: source.record_type ?? item.record_type ?? null, state: first('state'),
    resource_type: first('resource_type'), summary: first('summary'), opening_target: item.opening_target || null,
    url: source.url || item.url || item.opening_target?.url || item.reference?.target?.url || null,
    can_thread: options.can_thread ?? (source.type === 'reference' ? !!binding : RW_THREAD_TYPES.has(source.type)),
    revision: item.source_revision ?? source.revision ?? null,
    project_id: options.project_id || null, project_item: options.project_item || null,
    scopeMissing: projectId != null && !project,
  };
}
function rwRecordFromProjectItem(item, project) {
  if (!item?.type || !item.id) return null;
  const {type, id, project_slug, project_name, resource_type, task_type, state, label, revision} = item;
  const thread = item.can_thread === undefined ? {} : {can_thread: item.can_thread};
  return rwRecordFromItem({source: {type, id, project_id: item.project_id ?? null, project_slug, project_name, resource_type, task_type, state, label, revision},
    item, ...thread}, {project_id: project?.id ?? null, ...thread});
}

function rwConfirmDiscard(entry) {
  return new Promise(resolve => {
    // modal runs onClose synchronously inside close(), so every path resolves before closing.
    const done = (value, close) => { resolve(value); close(); };
    const actions = [{label: 'Keep editing', onClick: close => done(false, close)}];
    if (typeof entry?.dashboard?.save === 'function') actions.push({label: 'Save', primary: true, onClick: async (close, el) => {
      try {
        if (await entry.dashboard.save() === false) throw new Error('The dashboard could not save. Your edits are still here.');
        done(!!entry.alive, close);
      } catch (failure) {
        const show = node => { if (node) { node.textContent = uiFailure(failure); node.hidden = false; } };
        if (entry.alive) {
          if (entry.dashboard) show(entry.dashHost?.querySelector('[data-story-error], [data-customer-error], .ferr'));
          show(el.querySelector('[role="alert"]'));
        }
        done(false, close);
      }
    }});
    actions.push({label: 'Discard', onClick: close => { try { entry?.dashboard?.discard?.(); } catch (_) {} done(true, close); }});
    modal({stack: true, width: 460, title: 'Unsaved changes', body: '<p>This record dashboard has unsaved changes.</p><p class="ferr" role="alert" hidden></p>',
      actions, onClose: () => resolve(false)});
  });
}

// options: entry, paired, independentChat, visible(), onClose(), onPairedSource(record, parentTable) (false vetoes), onRead/onUnread/onSent(source)
function recordWorkspaceMount(host, options = {}) {
  if (!host) return null;
  host.classList.add('rw');
  const recordsHost = elt('div', 'rw-records');
  host.replaceChildren(recordsHost);
  let stack = [], disposed = false, pendingEviction = false;
  // Record threads show in this window's Chat area, or the parent's when Focus runs in its frame.
  const chatWindow = (() => { try { return window.parent !== window && typeof window.parent.globalChatPairedSource === 'function' ? window.parent : window; } catch (_) { return window; } })();
  chatWindow.addEventListener?.('global-chat-paired', onPairedThread);
  const entry = () => stack[stack.length - 1] || null;
  const find = key => stack.find(item => rwRecordKey(item.record) === key);
  const api = {
    open, navigate, back, close, dispose,
    current: () => entry()?.alive ? entry().record : null,
    refresh,
    hasUnsaved: () => stack.some(item => item.alive && rwDirty(item.dashboard)),
    isOpen: () => stack.length > 0, entry, root: () => stack[0] || null, alive: () => !disposed, replace, invalidate,
    parentTable: () => entry()?.pairedParent || entry()?.crmTable || null,
  };
  return api;

  function inlineChoice(item, message, choices) {
    if (item.leaveChoice) return item.leaveChoice.promise;
    const focused = document.activeElement, hostItem = item.recordEl.hidden ? entry() : item;
    const covered = [...new Set([item.recordEl, hostItem?.recordEl].filter(Boolean))]
      .flatMap(element => [...element.children]).map(child => [child, child.inert]);
    for (const [child] of covered) child.inert = true;
    const panel = elt('section', 'rw-leave-choice'), error = elt('p', 'ferr');
    panel.setAttribute('role', 'group'); panel.setAttribute('aria-label', 'Unsaved work');
    error.hidden = true;
    panel.append(elt('p', '', message), error);
    let finish;
    const promise = new Promise(resolve => { finish = resolve; });
    const settle = value => {
      if (item.leaveChoice?.panel !== panel) return;
      item.leaveChoice = null; panel.remove();
      for (const [child, wasInert] of covered) child.inert = wasInert;
      if (focused?.isConnected && !focused.closest?.('[hidden], [inert]')) focused.focus?.({preventScroll: true});
      finish(value);
    };
    item.leaveChoice = {promise, panel, settle};
    const busy = on => { panel.querySelectorAll('button').forEach(button => { button.disabled = on; }); };
    for (const [label, run] of choices) {
      const button = elt('button', 'btn-line btn-sm', label);
      button.type = 'button';
      button.onclick = async () => {
        if (panel.dataset.busy) return;
        panel.dataset.busy = 'yes'; busy(true);
        try { settle(await run()); }
        catch (failure) { error.textContent = uiFailure(failure); error.hidden = false; delete panel.dataset.busy; busy(false); }
      };
      panel.append(button);
    }
    hostItem?.recordEl.append(panel); panel.querySelector('button')?.focus({preventScroll: true});
    return promise;
  }
  async function confirmRecordDiscard(item) {
    if (options.entry !== 'focus' || item.record.source.type !== 'task') return rwConfirmDiscard(item);
    const choices = [['Keep editing', () => false]];
    if (typeof item.dashboard?.save === 'function') choices.push(['Save', async () => {
      if (await item.dashboard.save() === false) throw new Error('The dashboard could not save. Your edits are still here.');
      return true;
    }]);
    choices.push(['Discard', () => {
      if (typeof item.dashboard?.discard === 'function') item.dashboard.discard();
      else {
        item.dashboard?.dispose?.();
        item.dashboard = null;
        item.dashboardLoaded = item.dashboardMounting = false;
        mountDashboard(item);
      }
      return true;
    }]);
    return inlineChoice(item, 'This record dashboard has unsaved changes.', choices);
  }
  async function beforeLeave(item, {guardDirty = true} = {}) {
    if (!item?.alive) return false;
    const here = () => !disposed && item.alive && entry() === item;
    // Concurrent requests to leave share one pending answer.
    const guard = item.leaveGuard ||= (async () => {
      if (item.moveDialog && !await leaveMove(item)) return false;
      if (item.dashboard?.beforeLeave && await item.dashboard.beforeLeave() === false) return false;
      return here();
    })();
    let allowed;
    try { allowed = await guard; } finally { if (item.leaveGuard === guard) item.leaveGuard = null; }
    if (!allowed || !here()) return false;
    if (guardDirty && rwDirty(item.dashboard) && !await confirmRecordDiscard(item)) return false;
    return here();
  }
  async function leaveMove(item) {
    const dialog = item.moveDialog;
    if (!dialog) return true;
    const {pending, uncertain} = dialog.status?.() || {};
    if (!pending && !uncertain) { dialog.close(); return true; }
    return inlineChoice(item, pending ? 'The move is still in progress. Leaving cannot undo a move that may succeed.'
      : 'The move outcome is unknown. Leaving cannot undo a move that may have succeeded.', [
      ['Keep', () => false],
      ...(uncertain ? [['Retry move', () => { dialog.retry(); return false; }]] : []),
      ['Leave', () => { item.leaveChoice?.settle(true); dialog.close(); return true; }],
    ]);
  }

  function timelineItem(record) {
    const source = record?.source || {};
    if (record?.scopeMissing || typeof timelineJournalMount !== 'function') return null;
    if (source.type === 'task') return {type: 'task', id: source.id, project_id: source.project_id ?? null};
    return source.type === 'project' ? {type: 'project', id: source.id, project_id: source.id} : null;
  }
  // The one read of a Task's page, begun by whichever part of this record needs it first.
  function takePart(item, name) {
    if (item.record?.source?.type !== 'task') return null;
    if (!item.view) {
      item.view = rwTaskPressed?.key === rwRecordKey(item.record) ? rwTaskPressed : rwTaskView(item.record);
      rwTaskPressed = null;
    }
    return item.view.take(name);
  }
  function defaultTab(record) {
    if (record?.source?.type === 'project') return 'dashboard';
    // mountTimeline falls back to the Task's own page when the timeline is empty.
    if (timelineItem(record) && !taskTypeIcon(record.task_type || record.source?.task_type)) return 'timeline';
    return options.paired || !record.can_thread ? 'dashboard' : 'chat';
  }
  function tabTypeIcon(record) { return (record.source?.type === 'project' && T_VIEW_ICON.files) || rwTypeIcon(record); }

  function tabsHtml(record, item) {
    const tab = (name, label, icon) => `<button type="button" class="rw-tab" role="tab" data-rw-tab="${name}" id="${item.panes[name].id}-tab" aria-controls="${item.panes[name].id}" aria-label="${label}" title="${label}">${icon}</button>`;
    return [
      timelineItem(record) && tab('timeline', 'Timeline', T_VIEW_ICON.timeline || ''),
      tab('dashboard', rwEsc(rwDashboardLabel(record)), tabTypeIcon(record)),
      rwTasksProject(record) && tab('tasks', 'Tasks', agentFilesIcon('tasks')),
      rwAutomationProject(record) && tab('automation', 'Automation', T_VIEW_ICON.routines || ''),
      record.can_thread && !options.paired && tab('chat', 'Chat', RW_CHAT_ICON),
      record.source.type === 'task' && tab('activity', 'Activity', '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><path d="M3 12a9 9 0 1 0 2.7-6.4L3 8M3 3v5h5"/><path d="M12 7v5l3 2"/></svg>'),
    ].filter(Boolean).join('');
  }
  function paintTabs(item) {
    item.tabs.querySelectorAll('[data-rw-tab]').forEach(tab => {
      const on = tab.dataset.rwTab === item.tab;
      tab.setAttribute('aria-selected', String(on));
      tab.tabIndex = on ? 0 : -1;
      tab.classList.toggle('rw-tab-on', on);
    });
    for (const pane of [item.dashHost, item.chatHost]) pane.setAttribute('role', 'tabpanel');
    item.tabs.querySelector('[data-rw-tab="dashboard"]')?.setAttribute('aria-controls', item.dashHost.id);
  }
  // Only the type tab changes on a Task conversion; the Chat tab and its draft are never rebuilt.
  function paintTypeTab(item) {
    const tab = item.tabs.querySelector('[data-rw-tab="dashboard"]');
    if (!tab) return;
    tab.title = `${rwTypeLabel(item.record)} dashboard`;
    tab.setAttribute('aria-label', tab.title);
    tab.innerHTML = tabTypeIcon(item.record);
    paintMove(item);
    typeLabelLoad(item);
  }
  // The label of an extension's record type comes from a list that is read when a record needs it.
  function typeLabelLoad(item) {
    if (typeof taskRecordTypesFor === 'function') taskRecordTypesFor([item.record], () => { if (item.alive) paintTypeTab(item); }, () => takePart(item, 'record_types'));
  }
  function tabKey(item, event) {
    const tabs = [...item.tabs.querySelectorAll('[data-rw-tab]')], at = tabs.indexOf(event.currentTarget), last = tabs.length - 1;
    const next = {Home: 0, End: last, ArrowLeft: at ? at - 1 : last, ArrowRight: at < last ? at + 1 : 0}[event.key];
    if (next === undefined && event.key !== 'Enter' && event.key !== ' ') return;
    event.preventDefault();
    if (next === undefined) tabs[at].click();
    else tabs[next].focus({preventScroll: true});
  }
  function makeEntry(record) {
    const recordEl = elt('article', 'rw-record'), panelId = `rw-${++rwPanelSequence}`;
    const names = ['timeline', 'dashboard', 'activity', 'tasks', 'automation', 'chat'];
    const inner = {timeline: '<section class="agent-timeline" aria-label="Timeline"></section>', chat: '<div class="agfocus-conversation rw-conversation"></div>'};
    recordEl.dataset.rwType = record.source.type;
    recordEl.innerHTML = `<header class="rw-head">
      <button type="button" class="rw-back" aria-label="Back" hidden>← Back</button>
      <span class="rw-context" hidden>CRM /</span><span class="rw-title" role="heading" aria-level="2"></span>
      <div class="rw-tabs" role="tablist" aria-label="Record views"></div>
      <button type="button" class="rw-open-thread" aria-pressed="false" hidden>${RW_CHAT_ICON}</button>
      <button type="button" class="rw-close" aria-label="Close record"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg><span class="rw-close-label">Close</span></button>
    </header><div class="rw-body">${names.map(name => `<div class="rw-pane rw-${name}" role="tabpanel" tabindex="0" hidden>${inner[name] || ''}</div>`).join('')}</div>`;
    const part = selector => recordEl.querySelector(selector);
    // tabUnchosen: the tab is still the one the record opened on by itself.
    const item = {record, alive: true, tab: defaultTab(record), tabUnchosen: true, dashboard: null, dashboardLoaded: false, chat: null,
      recordEl, panelId, panes: {}, scrolls: {}, back: part('.rw-back'), tabs: part('.rw-tabs'), openThreadButton: part('.rw-open-thread'),
      conversationHost: part('.rw-conversation'), moveRow: elt('p', 'rw-move-row'), crmRemove: elt('button', 'btn-line btn-sm')};
    for (const name of names) {
      const pane = item.panes[name] = item[name === 'dashboard' ? 'dashHost' : `${name}Host`] = part(`.rw-${name}`);
      pane.id = `${panelId}-${name}`;
    }
    item.tabs.innerHTML = tabsHtml(record, item);
    typeLabelLoad(item);
    item.tabs.querySelectorAll('[data-rw-tab]').forEach(tab => {
      tab.onclick = () => selectTab(item, tab.dataset.rwTab);
      tab.onkeydown = event => tabKey(item, event);
    });
    item.back.onclick = () => { void back(); };
    const move = elt('button', 'btn-line btn-sm rw-move', 'Move to project…');
    move.type = item.crmRemove.type = 'button';
    move.onclick = () => { void moveRecord(item); };
    item.crmRemove.onclick = () => { void removeFromCrm(item); };
    item.moveRow.append(move, item.crmRemove);
    paintOpenThread(item);
    const thread = item.openThreadButton;
    thread.onclick = async () => {
      if (thread.disabled) return;
      thread.disabled = true;
      try { await (thread.getAttribute('aria-pressed') === 'true' ? options.onPairedSource?.(null, null) : openOwnThread(item)); }
      catch (error) { say(error.message || 'This thread is unavailable.', {at: thread, error: true}); }
      finally { if (item.alive) thread.disabled = false; }
    };
    part('.rw-close').onclick = () => { void close(); };
    return item;
  }
  // Dashboards redraw their host; the Move row is kept as its last child.
  function keepMoveRow(item) {
    if (item.record?.source?.type !== 'task') return;
    const place = () => { if (item.dashboardLoaded && item.dashHost.lastElementChild !== item.moveRow) item.dashHost.append(item.moveRow); };
    place();
    if (!item.moveWatch) (item.moveWatch = new MutationObserver(place)).observe(item.dashHost, {childList: true});
  }
  function paintMove(item) {
    const {record} = item, source = record?.source;
    const movable = source?.type === 'task' && (record.task_type || source.task_type) !== 'email'
      && source.project_id !== undefined && !record.scopeMissing && !(source.project_id == null && record.project);
    const crm = item.pairedParent?.entry_id ? item.pairedParent : null;
    item.moveRow.querySelector('.rw-move').hidden = !movable;
    item.crmRemove.hidden = !crm;
    if (crm) item.crmRemove.textContent = `Remove from ${crm.label || 'this CRM'}`;
    item.moveRow.hidden = !movable && !crm;
  }
  async function removeFromCrm(item) {
    const crm = item.pairedParent, button = item.crmRemove;
    if (disposed || !item.alive || !crm?.entry_id || button.disabled || !await crmConfirmRemove()) return;
    button.disabled = true;
    try {
      const slug = crm.project_id == null ? null : workspaceProjects().find(project => workspaceProjectId(project) === crm.project_id)?.slug;
      if (slug === undefined) throw new Error('This CRM’s project is unavailable.');
      const {table} = await crmCall(slug, 'tables_get', {table_id: crm.id});
      await crmCall(slug, 'crm_entries_remove', {table_id: crm.id, entry_id: crm.entry_id, expected_revision: table.revision, idempotency_key: newRequestId()});
      item.pairedParent = {...crm, entry_id: null};
      paintMove(item);
      say(`Removed from ${crm.label || 'the CRM'}.`);
      if (item.alive && entry() === item) await back();
    } catch (error) { say(`Not removed. ${uiFailure(error)}`, {at: button, error: true}); }
    finally { button.disabled = false; }
  }
  async function moveRecord(item) {
    const usable = () => !disposed && item.alive;
    if (!usable() || item.moveDialog) return;
    if (item.dashboard?.beforeLeave && await item.dashboard.beforeLeave() === false) return;
    if (!usable() || entry() !== item) return;
    if (rwDirty(item.dashboard) && (!await confirmRecordDiscard(item) || !usable() || entry() !== item || item.moveDialog || rwDirty(item.dashboard))) return;
    const {record} = item, {source} = record;
    let panel = null, focused = null, restore = () => {};
    if (options.entry === 'focus') {
      const scroll = item.dashHost.scrollTop, body = item.recordEl.querySelector('.rw-body');
      focused = document.activeElement;
      panel = elt('section', 'rw-move-panel');
      body.hidden = body.inert = true;
      body.after(panel);
      restore = () => { panel.remove(); body.hidden = body.inert = false; item.dashHost.scrollTop = scroll; };
    }
    const moved = reference => { void replaceWithReference(item, reference); };
    let dialog;
    dialog = taskMoveOpen({
      hostedContent: panel,
      onRequestClose: () => { void leaveMove(item); },
      onClosed: () => {
        if (!dialog || item.moveDialog === dialog) item.moveDialog = null;
        if (panel) { restore(); if (item.alive) focused?.focus?.({preventScroll: true}); }
        item.leaveChoice?.settle(false);
      },
      task: {id: source.id, title: record.label, task_type: record.task_type},
      sourceProjectId: source.project_id ?? null, sourceSlug: record.project || null,
      onSourceLost: () => { void rwRecordUnavailable(item); },
      onSourceMoved: error => showMoved(item, error), sourceName: source.project_id == null ? 'Global' : record.project_name || '',
      onMoved: moved, onMovedElsewhere: moved,
    });
    if (!dialog) return restore();
    item.moveDialog = dialog;
    panel?.querySelector('select')?.focus({preventScroll: true});
  }
  // A moved Task is a new canonical record: it takes this entry's place so Back never shows the old scope.
  function replaceWithReference(item, {id, project_id, project_slug, project_name, label, task_type}) {
    const target = rwRecordFromItem({source: {type: 'task', id, project_id, project_slug, project_name, label, task_type}});
    return target ? replace(item, target, {tab: item.tab, confirmedMove: true}) : false;
  }
  async function replace(oldItem, record, {tab = null, confirmedMove = false} = {}) {
    if (disposed || !record) return false;
    if (!confirmedMove && oldItem === entry() && !await beforeLeave(oldItem)) return false;
    if (oldItem !== entry()) return navigate(record, {tab});
    stack.pop();
    removeEntry(oldItem);
    return pushEntry(record, tab);
  }
  function showMoved(item, error) {
    const where = item?.alive && taskMoveDestination(error);
    if (!where) return;
    const {task, destination} = where;
    const notice = elt('p', 'rw-moved ferr'), open = elt('button', 'btn-line btn-sm', 'Open in new project');
    notice.setAttribute('role', 'alert');
    open.type = 'button';
    open.onclick = async () => {
      if (!await beforeLeave(item) || disposed || !item.alive) return;
      void replaceWithReference(item, {id: task.id, project_id: task.project_id ?? destination.id, project_slug: destination.slug ?? null,
        project_name: destination.name ?? null, label: item.record.label, task_type: item.record.task_type});
    };
    notice.append(elt('span', '', `This record moved to ${destination.name || 'another project'}. `), open);
    item.recordEl.querySelector('.rw-moved')?.remove();
    item.recordEl.querySelector('.rw-head').after(notice);
  }
  function titlePaint(item) {
    const {recordEl, pairedParent} = item, label = item.record.label || 'Record';
    const title = recordEl.querySelector('.rw-title'), context = recordEl.querySelector('.rw-context');
    if (title.textContent !== label) title.textContent = label;
    title.removeAttribute('title');
    context.hidden = !pairedParent;
    if (pairedParent) {
      context.textContent = `${pairedParent.label || 'CRM'} /`;
      recordEl.dataset.navigationContext = 'crm-record';
    } else delete recordEl.dataset.navigationContext;
    recordEl.setAttribute('aria-label', label);
  }

  async function open(record, {tab = null, root = true} = {}) {
    if (disposed || !record) return false;
    const key = rwRecordKey(record);
    let paired = false;
    if (!root) {
      const existing = find(key);
      if (existing) return finishExistingNavigation(existing, tab);
    } else if (stack.length) {
      if (rwRecordKey(entry().record) === key) {
        if (tab) selectTab(entry(), tab);
        return true;
      }
      // Another root selection starts a fresh path, even if the record sits deeper in the old one.
      if (!await discardAny() || disposed) return false;
      if (options.paired && !(paired = await pairedSelect(record, null))) return false;
      clearEntries();
    }
    return pushEntry(record, tab, null, paired);
  }
  async function navigate(record, {tab = null, parentTable = null} = {}) {
    if (disposed || !record) return false;
    const leaving = entry(), key = rwRecordKey(record), existing = find(key);
    if (leaving && rwRecordKey(leaving.record) !== key && !await beforeLeave(leaving, {guardDirty: !!existing})) return false;
    return existing ? finishExistingNavigation(existing, tab, leaving) : pushEntry(record, tab, parentTable);
  }
  // Pops the entries above `existing` once each is allowed to go, unless the stack changed while asking.
  async function finishExistingNavigation(existing, tab, guardedItem = null) {
    const index = stack.indexOf(existing);
    if (index < 0) return false;
    const above = stack.slice(index + 1);
    if (above.length && !await confirmDiscardEntries(above, guardedItem)) return false;
    const now = stack.indexOf(existing);
    if (disposed || !existing.alive || now < 0) return false;
    const leaving = stack.slice(now + 1);
    if (leaving.length !== above.length || leaving.some((item, i) => item !== above[i])
      || options.paired && !await pairedSelect(existing.record, existing.pairedParent)) { reveal(); return false; }
    leaving.forEach(removeEntry);
    stack.splice(now + 1);
    if (tab) selectTab(existing, tab, {initial: true, restore: true});
    reveal();
    return true;
  }
  async function pushEntry(record, tab, parentTable = null, paired = false) {
    if (disposed) return false;
    const oldest = stack.length >= RW_MAX_STACK ? stack[0] : null;
    if (oldest && rwDirty(oldest.dashboard)) {
      // The caller is not held while asking; a save or discard then completes this navigation.
      if (pendingEviction) return false;
      pendingEviction = true;
      void confirmRecordDiscard(oldest).then(chosen => {
        pendingEviction = false;
        if (!chosen || disposed || !oldest.alive || stack[0] !== oldest) return;
        removeEntry(stack.shift());
        void pushEntry(record, tab, parentTable, paired);
      });
      reveal();
      return false;
    }
    if (oldest && !oldest.alive) return false;
    // No await unless paired: the entry then exists as soon as open() is called.
    if (options.paired && !paired && !await pairedSelect(record, parentTable)) return false;
    if (oldest) removeEntry(stack.shift());
    captureScroll(entry());
    const item = makeEntry(record);
    item.pairedParent = parentTable;
    paintMove(item);
    titlePaint(item);
    stack.push(item);
    recordsHost.append(item.recordEl);
    for (const other of stack) other.recordEl.hidden = other !== item;
    paintBack();
    if (tab) { item.tab = tab; item.tabUnchosen = false; }
    selectTab(item, item.tab, {initial: true});
    return true;
  }
  async function confirmDiscardEntries(items, guardedItem) {
    for (const item of items) {
      if (!item.alive || item === guardedItem) continue;
      if (item === entry()) {
        if (await beforeLeave(item)) continue;
      } else {
        if (!rwDirty(item.dashboard)) continue;
        if (await confirmRecordDiscard(item)) {
          if (disposed || !item.alive) return false;
          continue;
        }
      }
      reveal();
      return false;
    }
    return true;
  }
  function reveal() {
    if (disposed) return;
    const item = entry();
    for (const other of stack) other.recordEl.hidden = other !== item;
    if (!item) return;
    paintTabs(item);
    paintBack();
    restoreScroll(item);
    if (item.tab === 'dashboard') shown(item);
    if (!options.paired) mountChat(item);
    if (item.tab === 'chat') { showChat(item); void item.chat?.refresh?.(); }
    mountPane(item);
    syncChatVisibility();
  }
  function shown(item) {
    try { item.dashboard?.onShow?.(); } catch (_) {}
  }
  function paintBack() {
    const item = entry(), prior = stack[stack.length - 2];
    if (!item) return;
    item.back.hidden = !prior;
    if (!prior) return;
    const parent = item.pairedParent, label = parent ? parent.label || 'CRM' : prior.record.label || 'previous record';
    item.back.textContent = parent ? `← Back to ${label}` : '← Back';
    item.back.setAttribute('aria-label', `Back to ${label}`);
  }
  // A report has no thread of its own: it uses its Task's, known once the report has loaded.
  function threadRecord(item) {
    if (item.report) return item.reportThread;
    return item.record?.can_thread ? item.record : null;
  }
  function onPairedThread() { stack.forEach(paintOpenThread); }
  function paintOpenThread(item) {
    const button = item.openThreadButton, thread = threadRecord(item);
    let pairedSource = null;
    try { pairedSource = chatWindow.globalChatPairedSource?.(); } catch (_) {}
    const on = !!thread && !!pairedSource && rwSourceKey(pairedSource) === rwSourceKey(thread.source);
    const label = on ? 'Hide thread' : 'Show thread';
    button.hidden = !(options.paired && options.independentChat && thread);
    button.setAttribute('aria-pressed', String(on));
    button.setAttribute('aria-label', label);
    button.title = label;
  }
  function openOwnThread(item) {
    const thread = threadRecord(item);
    return thread ? options.onPairedSource?.(thread, item.report ? null : item.pairedParent) : false;
  }
  function setReportThread(item, task) {
    if (!item.alive) return;
    const thread = task?.id ? rwRecordFromItem({source: {type: 'task', id: task.id, project_id: task.project_id ?? null,
      label: task.title || task.label || null}}, {can_thread: true}) : null;
    const reportKey = rwSourceKey(thread?.source);
    if (item.report && item.reportKey === reportKey) return;
    Object.assign(item, {report: true, reportKey, reportThread: thread});
    // A Chat tab here would be a second, separate conversation.
    item.tabs.querySelector('[data-rw-tab="chat"]')?.remove();
    if (item.tab === 'chat') selectTab(item, 'dashboard');
    paintOpenThread(item);
    if (thread && options.paired && options.independentChat) void Promise.resolve(openOwnThread(item)).catch(() => {});
  }
  function removeEntry(item) {
    if (!item?.alive) return;
    item.alive = false;
    item.leaveChoice?.settle(false);
    try { item.moveDialog?.close(); } catch (_) {}
    item.moveDialog = null;
    item.moveWatch?.disconnect();
    for (const key of ['dashboard', 'chat', 'activity', 'timeline']) {
      // A controller that fails to close must not keep the stack alive.
      try { item[key]?.dispose?.(); } catch (_) {}
      item[key] = null;
    }
    item.chatMounted = false;
    const focusInside = item.recordEl.contains(document.activeElement);
    item.recordEl.remove();
    if (focusInside) entry()?.tabs.querySelector('[data-rw-tab]')?.focus({preventScroll: true});
  }
  function clearEntries() {
    stack.splice(0).forEach(removeEntry);
  }
  function captureScroll(item) {
    if (!item || item.recordEl.hidden) return;
    for (const [name, pane] of Object.entries(item.panes))
      if (name !== 'chat' && !pane.hidden) item.scrolls[name] = pane.scrollTop || 0;
  }
  // A hidden pane can lose its scroll position, so the kept one is written back.
  function restoreScroll(item) {
    for (const [name, pane] of Object.entries(item.panes))
      if (name === 'dashboard' || name !== 'chat' && !pane.hidden) pane.scrollTop = item.scrolls[name] || 0;
  }
  async function back() {
    if (disposed || stack.length < 2) return false;
    const leaving = entry();
    if (!await beforeLeave(leaving)) { reveal(); return false; }
    const prior = stack[stack.length - 2];
    if (options.paired && !await pairedSelect(prior.record, prior.pairedParent)) { reveal(); return false; }
    captureScroll(leaving);
    leaving.chat?.collapse?.();
    stack.pop();
    removeEntry(leaving);
    const item = entry();
    if (disposed || !item?.alive) return false;
    item.recordEl.hidden = false;
    restoreScroll(item);
    paintBack();
    selectTab(item, item.tab, {initial: true, restore: true});
    shown(item);
    if (item.tab === 'chat') void item.chat?.refresh?.();
    item.tabs.querySelector('[data-rw-tab]')?.focus({preventScroll: true});
    return true;
  }
  async function discardAny() {
    if (entry() && !await beforeLeave(entry())) return false;
    // Each dirty dashboard on the Back path gets its own choice; the stack can change while one is open.
    const asked = new Set();
    for (;;) {
      if (disposed) return false;
      const dirty = stack.find(item => !asked.has(item) && rwDirty(item.dashboard));
      if (!dirty) return true;
      asked.add(dirty);
      if (!await confirmRecordDiscard(dirty)) { reveal(); return false; }
      if (disposed || !dirty.alive) return false;
    }
  }
  async function pairedSelect(record, parentTable) {
    if (!options.paired || options.independentChat || typeof options.onPairedSource !== 'function') return true;
    return await options.onPairedSource(record || null, parentTable || null) !== false;
  }
  async function invalidate(record) {
    const source = record?.source || record?.type && record;
    const item = find(source ? rwSourceKey(source) : String(record || ''));
    if (!item) return false;
    await rwRecordUnavailable(item);
    return true;
  }
  function refresh() {
    const item = entry();
    if (!item?.alive) return;
    item.chat?.refresh?.();
    if (item.tab === 'timeline') mountTimeline(item);
    else if (['activity', 'tasks', 'automation'].includes(item.tab)) item[item.tab]?.refresh();
  }
  async function close() {
    if (disposed || !await discardAny() || disposed) return;
    if (options.paired && !await pairedSelect(null, null)) return;
    dispose();
    options.onClose?.();
  }
  function dispose() {
    if (disposed) return;
    disposed = true;
    try { chatWindow.removeEventListener?.('global-chat-paired', onPairedThread); } catch (_) {}
    clearEntries();
    host.replaceChildren();
    host.classList.remove('rw');
  }

  function selectTab(item, tab, {initial = false, restore = false} = {}) {
    if (!item?.alive) return;
    const {record} = item;
    if (tab === 'activity' && record.source.type !== 'task' || tab === 'timeline' && !timelineItem(record)
      || tab === 'tasks' && !rwTasksProject(record) || tab === 'automation' && !rwAutomationProject(record)) tab = 'dashboard';
    if (tab === 'chat' && (!record.can_thread || options.paired)) tab = defaultTab(record);
    // A hidden dashboard reads scrollTop 0, which must not overwrite the kept position.
    if (!restore) captureScroll(item);
    item.tab = tab;
    if (!initial) item.tabUnchosen = false;
    item.recordEl.dataset.tab = tab;
    for (const [name, pane] of Object.entries(item.panes)) pane.hidden = tab !== name;
    paintTabs(item);
    if (tab === 'dashboard') {
      if (!item.dashboardLoaded) mountDashboard(item);
      else if (!initial) shown(item);
    }
    if (tab === 'chat') {
      mountChat(item);
      showChat(item);
    } else {
      item.chat?.collapse?.();
      mountPane(item);
      restoreScroll(item);
    }
    syncChatVisibility();
  }
  function mountPane(item) {
    ({activity: mountActivity, timeline: mountTimeline, tasks: mountTasks, automation: mountAutomation})[item.tab]?.(item);
  }
  function showChat(item) {
    item.chat?.expand?.();
    const input = item.conversationHost.querySelector('.conversation-inline-compose textarea, .gchat-composer textarea');
    if (input && item.chatWasFocused) input.focus({preventScroll: true});
  }
  function syncChatVisibility() {
    const item = entry();
    if (!item) return;
    if (item.tab !== 'chat') item.chat?.collapse?.();
    else if (!item.chatHost.hidden) showChat(item);
  }

  function mountTasks(item) {
    const project = rwTasksProject(item.record);
    if (!project) return;
    if (item.tasks) item.tasks.refresh();
    else item.tasks = agentWorkMount(null, {host: item.tasksHost, scope: project.slug, project, open: record => api.navigate(record)});
  }
  function mountAutomation(item) {
    const project = rwAutomationProject(item.record);
    if (!project) return;
    if (item.automation) void item.automation.refresh();
    else item.automation = rwProjectInventory(item.automationHost, project, ['automation'], {navigate: record => api.navigate(record), label: 'automations'});
  }
  function mountTimeline(item) {
    const target = item.alive ? timelineItem(item.record) : null;
    if (!target) return;
    item.timeline ||= timelineJournalMount(item.timelineHost.querySelector('.agent-timeline'), {
      read: async args => (!args.cursor && await takePart(item, 'timeline')) || rwProjectCall('timeline_view', {item: target, history: true, limit: 50, ...args}),
      // A Project's Actions and Signoffs join its journal as dated rows that open like inventory rows.
      ...(target.type === 'project' && {
        extra: () => rwProjectTimelineRows(target.id),
        open: row => { const record = row?.item && rwRecordFromProjectItem(row.item, {id: target.id}); if (record) void api.navigate(record); },
      }),
    });
    // A Task that opened here by itself with an empty timeline shows its own page, unless a tab was picked meanwhile.
    void Promise.resolve(item.timeline.refresh()).then(() => {
      const empty = item.timelineHost.querySelector('.agent-timeline-empty');
      if (item.alive && item.tabUnchosen && item.tab === 'timeline' && entry() === item && empty && !empty.hidden) selectTab(item, 'dashboard');
      item.tabUnchosen = false;
      if (target.type === 'task' && item.alive && item.tab === 'timeline' && item.timelineHost.querySelector('[data-entry-id]') && typeof uiSpeed !== 'undefined') uiSpeed.ready('task');
    });
  }
  function mountActivity(item) {
    const {record} = item;
    if (record.source.type !== 'task') return;
    if (item.activity) { void item.activity.refresh(); return; }
    item.activity = taskActivityMount(item.activityHost, {id: record.source.id}, record.project || null, {
      revalidate: async () => {
        if (record.scopeMissing) throw Object.assign(new Error('Project unavailable'), {code: 'forbidden'});
        if (!record.project_id) return;
        const found = await rwProjectCall('project_item_get', {project_id: record.project_id, item: {...record.source, project_id: record.source.project_id ?? null}});
        if (!found.item) throw Object.assign(new Error('Record unavailable'), {code: 'not_found'});
      },
      openReference: ref => rwOpenChatReference(item, ref),
      onUnavailable: () => { void rwRecordUnavailable(item); },
      onMoved: error => showMoved(item, error),
    });
  }

  function mountDashboard(item) {
    if (!item.alive || item.dashboardLoaded || item.dashboardMounting) return;
    item.dashboardMounting = true;
    const attempt = item.dashboardGeneration = (item.dashboardGeneration || 0) + 1;
    // prefetchedTask hands an adopted subtype's own Task response to its replacement dashboard.
    const {dashHost, record, prefetchedTask = null} = item;
    item.prefetchedTask = null;
    dashHost.innerHTML = '<p class="muted rw-status" role="status">Loading…</p>';
    const alive = () => item.alive && attempt === item.dashboardGeneration && dashHost.isConnected;
    const revalidateProject = async () => {
      if (!record.project_id) return true;
      try {
        const check = await rwProjectCall('project_item_get', {project_id: record.project_id, item: {...record.source, project_id: record.source.project_id ?? null}});
        if (!alive()) return false;
        if (!check.item) throw Object.assign(new Error('This record is no longer in this Project.'), {code: 'not_found'});
        return true;
      } catch (failure) {
        if (!alive()) return false;
        if (accessLost(failure) || sourceGone(failure)) { void rwRecordUnavailable(item); return false; }
        return true;
      }
    };
    const changed = message => {
      if (!alive()) return;
      if (item.dashboard?.changed) return item.dashboard.changed(message);
      let notice = dashHost.querySelector('.rw-changed');
      if (!notice) {
        notice = elt('p', 'rw-changed ferr');
        notice.setAttribute('role', 'alert');
        dashHost.prepend(notice);
      }
      notice.textContent = message;
    };
    const retype = (fresh, task_type) => {
      const old = item.record;
      item.record = {...old, task_type, record_type: fresh.record_type ?? null, revision: fresh.revision ?? old.revision,
        state: fresh.status ?? old.state, label: fresh.title || old.label};
    };
    // The canonical Task read decides the subtype; `force` repaints the type tab even when unchanged.
    const normalizeTaskType = (fresh, {force = false} = {}) => {
      if (!alive() || !fresh) return;
      const type = String(fresh.task_type || 'task'), old = item.record;
      if (!force && type === String(old.task_type || 'task') && type === String(old.source?.task_type || 'task')
        && (old.record_type ?? null) === (fresh.record_type ?? null)) return;
      retype(fresh, type);
      titlePaint(item);
      paintTypeTab(item);
    };
    // Replaces only the dashboard when the subtype changed; Chat, selected tab and stack stay.
    const adoptTaskType = (fresh, {force = false} = {}) => {
      if (!alive() || !fresh) return false;
      const type = String(fresh.task_type || 'task');
      // Historical email keeps its read-only route.
      if (type === (item.record.task_type || 'task') || type === 'email') return false;
      if (!force && rwDirty(item.dashboard)) {
        changed('This task changed type elsewhere. Save or discard your edits to reload.');
        return false;
      }
      item.scrolls.dashboard = dashHost.scrollTop;
      retype(fresh, type);
      item.dashboardLoaded = item.dashboardMounting = false;
      item.prefetchedTask = fresh;
      try { item.dashboard?.dispose?.(); } catch (_) {}
      item.dashboard = null;
      dashHost.replaceChildren();
      titlePaint(item);
      paintTypeTab(item);
      mountDashboard(item);
      return true;
    };
    (async () => {
      try {
        const dashboard = await rwDashboardMount(dashHost, record, {
          alive, navigate(target, navigation = {}) { if (target) void api.navigate(target, navigation); }, workspace: api, entry: item, options,
          markCrmTable(table) {
            if (alive()) item.crmTable = {type: 'table', id: table.id, project_id: table.project_id ?? null, label: table.label || table.title || item.record.label || 'CRM'};
          },
          unavailable: () => rwRecordUnavailable(item), revalidateProject,
          report: task => setReportThread(item, task), take: name => takePart(item, name),
          adoptTaskType, normalizeTaskType, changed, moved: failure => showMoved(item, failure), prefetchedTask,
          title(next) {
            if (!alive() || !next?.label || next.label === item.record.label) return;
            item.record.label = next.label;
            titlePaint(item);
          },
        });
        if (!alive()) { try { dashboard?.dispose?.(); } catch (_) {} return; }
        item.dashboard = dashboard || {};
        item.dashboardLoaded = true;
        if (item.record.source.type === 'task' && typeof uiSpeed !== 'undefined') uiSpeed.ready('task');
        keepMoveRow(item);
        if (item.scrolls.dashboard) dashHost.scrollTop = item.scrolls.dashboard;
      } catch (failure) {
        if (!alive()) return;
        if (accessLost(failure) || sourceGone(failure)) { void rwRecordUnavailable(item); return; }
        dashHost.replaceChildren();
        item.dashboardLoaded = false;
        if (failure?.code === 'record_moved' && taskMoveDestination(failure)) showMoved(item, failure);
        else dashHost.append(stateBlock('failed', uiFailure(failure, {load: true}), {run: () => mountDashboard(item)}));
      } finally {
        if (attempt === item.dashboardGeneration) item.dashboardMounting = false;
      }
    })();
  }

  function mountChat(item) {
    if (!item.alive || !item.record.can_thread || item.chatMounted) return;
    item.chatMounted = true;
    const {record, conversationHost} = item, source = {...record.source}, {type, id, project_id} = source;
    item.chat = conversationMount(conversationHost, {type, id, project: record.project || null, revision: record.revision || null}, {
      inlineComposer: true, related: true, sourceTitle: record.label,
      // Focus is a Global projection; the canonical source names the owning Project.
      privateGlobal: true, privateSource: {type, id, ...(project_id != null && {project_id})},
      isVisible: () => item.alive && item.tab === 'chat' && !item.chatHost.hidden && !document.hidden
        && options.visible?.() !== false && item.recordEl.isConnected && !item.recordEl.hidden,
      openReference: ref => rwOpenChatReference(item, ref),
      onRead: () => options.onRead?.(source),
      onUnread: () => options.onUnread?.(source),
      onSent: () => options.onSent?.(source),
      onUnavailable: () => { void rwRecordUnavailable(item); },
      onMoved: error => showMoved(item, error),
    });
    // The pane is the only composer, so no Comment toggle.
    conversationHost.querySelector('.conversation-toggle')?.remove();
    conversationHost.addEventListener('focusin', () => { item.chatWasFocused = true; });
  }
  // A denial reached through any pane drops the whole entry: no stale text and no Back replay.
  async function rwRecordUnavailable(item) {
    const index = item?.alive ? stack.indexOf(item) : -1;
    if (index < 0) return;
    const wasTop = index === stack.length - 1;
    if (wasTop && options.paired) await pairedSelect(stack[index - 1]?.record, stack[index - 1]?.pairedParent);
    if (item.record) Object.assign(item.record, {project_item_prefetched: null, url: null, opening_target: null, summary: null});
    stack.splice(index, 1);
    removeEntry(item);
    for (const key of ['tasks', 'automation']) {
      try { item[key]?.dispose(); } catch (_) {}
      item[key] = null;
    }
    for (const pane of [item.dashHost, item.conversationHost, item.activityHost, item.timelineHost, item.tasksHost, item.automationHost]) pane.replaceChildren();
    item.record = null;
    if (!stack.length) { dispose(); options.onClose?.(); }
    else if (wasTop) reveal();
    else paintBack();
  }
  async function rwOpenChatReference(item, ref) {
    if (!ref) return;
    const {type, id, project_slug, project_name, label, state, resource_type} = ref, project_id = ref.project_id ?? null;
    if (resource_type === 'email_conversations' || type === 'email') {
      const target = rwRecordFromItem({source: {type: 'email', id, project_id, project_slug, label}}, {can_thread: false});
      if (target) void navigate(target);
      return;
    }
    let card = null, canThread = ref.can_thread;
    // Whether a Focus Reference has a Chat comes from its current, authorized conversation binding.
    if (type === 'reference') {
      try {
        const data = await rwProjectCall('focus_get', {item_id: id});
        if (!item.alive) return;
        card = data.item || null;
        if (card) canThread = !!(card.conversation?.type || card.conversation?.id);
      } catch (failure) {
        if (!item.alive) return;
        if (accessLost(failure) || sourceGone(failure)) return false;
      }
    }
    const target = card
      ? rwRecordFromItem({...card, source: card.resolved_source || card.source || {type, id, project_id: card.conversation?.project_id ?? project_id}}, {can_thread: canThread})
      : rwRecordFromItem({source: {type, id, project_id, project_slug, project_name, label, state, resource_type}},
        {can_thread: canThread ?? ['task', 'signoff', 'project'].includes(type)});
    if (!target) return false;
    void navigate(target);
  }
}

async function rwDashboardMount(host, record, ctx) {
  host.replaceChildren();
  host.classList.add('rw-dashboard-panel');
  if (record.scopeMissing) throw new Error('This record’s Project scope is unavailable.');
  const {source} = record;
  // Every Project inventory record passes this authorization before any dashboard read.
  if (record.project_id && !record.project_item_prefetched) {
    const authorized = await rwProjectCall('project_item_get', {project_id: record.project_id, item: {...source, project_id: source.project_id ?? null}});
    if (!ctx.alive()) return null;
    if (!authorized.item) throw new Error('This record is no longer in this Project.');
    record.project_item_prefetched = authorized;
  }
  const path = record.project ? `/project/${encodeURIComponent(record.project)}` : '/root';
  const call = async (operation, args = {}, options = {}) => coreData(await post(`${path}/operations/${operation}`, {...args, ...options}));
  if (source.type === 'project') return rwProjectDashboard(host, record, ctx, call);
  if (source.type === 'tables') return tablesListMount(host, {navigate: target => ctx.navigate(target)});
  if (source.type === 'signoff') return rwSignoffDashboard(host, record, ctx);
  if (source.type === 'action' && !record.project_id) return rwActionDashboard(host, record, ctx, call);
  if ((source.type === 'table' || record.resource_type === 'data_tables') && !record.project_id) return rwTableDashboard(host, record, ctx, call);
  if (source.type === 'job') return rwJobDashboard(host, record, ctx);
  if (source.type === 'task') return rwWithActivity(host, record, ctx, await rwTaskDashboard(host, record, ctx, call));
  if (source.type === 'email' || record.resource_type === 'email_conversations') {
    host.classList.add('record-panel');
    historicalEmailMount(host);
    return {dirty: () => false, dispose() {}};
  }
  return rwReferenceDashboard(host, record, ctx, call);
}

function rwWithActivity(host, record, ctx, controller) {
  if (!controller || typeof crmActivityMount !== 'function') return controller;
  const section = elt('details', 'rw-activity-section'), body = elt('div', 'rw-activity-body');
  section.append(elt('summary', '', 'Related history'), body);
  let activity = null;
  section.addEventListener('toggle', () => {
    if (section.open) activity ||= crmActivityMount(body, {project: record.project || null, task: {id: record.source.id},
      navigate: ref => { const target = rwRecordFromItem({source: ref}); return target ? ctx.navigate(target) : null; }});
  });
  host.append(section);
  // An editor that repaints its host must not drop the section.
  const observer = new MutationObserver(() => { if (!section.isConnected && host.isConnected) host.append(section); });
  observer.observe(host, {childList: true});
  const added = {
    dispose() { observer.disconnect(); activity?.dispose(); controller.dispose?.(); },
    hasUnsaved: () => rwDirty(controller) || !!activity?.dirty(),
  };
  return new Proxy(controller, {
    get(target, key) {
      if (Object.hasOwn(added, key)) return added[key];
      const value = Reflect.get(target, key);
      return typeof value === 'function' ? value.bind(target) : value;
    },
  });
}

async function rwTaskDashboard(host, record, ctx, call) {
  host.classList.add('record-panel');
  const {id, project_id: ownProject} = record.source;
  const task = ctx.prefetchedTask || (await ctx.take?.('task') || await call('tasks_get', {task_id: id})).task;
  if (!ctx.alive()) return null;
  if (!task) throw new Error('Task is no longer available.');
  // A related item may arrive with only its id as a label.
  if (task.title && (!record.label || record.label === 'Record' || record.label === id)) ctx.title?.({label: task.title});
  const type = task.task_type || 'task';
  let outcomes = null, page = null;
  ctx.normalizeTaskType?.(task);
  const stale = advice => { ctx.changed?.(`This task changed type elsewhere. ${advice}`); return false; };
  // Rechecked on every reveal: a denial drops the entry, a transient failure keeps content and edits.
  const revalidateTask = async () => {
    if (!(await ctx.revalidateProject?.() ?? true)) return false;
    try {
      const fresh = (await call('tasks_get', {task_id: id})).task;
      if (!ctx.alive()) return false;
      if (!fresh) throw Object.assign(new Error('Task is no longer available.'), {code: 'not_found'});
      if ((fresh.task_type || 'task') !== type) {
        // A dirty editor keeps its type and revision until the owner saves, discards or reloads.
        if (rwDirty(ctx.entry?.dashboard)) return stale('Save or discard your edits to reload.');
        return await ctx.adoptTaskType?.(fresh) ? false : stale('Reload to read the latest version.');
      }
      outcomes?.sync(fresh);
      page?.refresh?.(fresh);
      return true;
    } catch (failure) {
      if (!ctx.alive()) return false;
      if (accessLost(failure) || sourceGone(failure)) { await ctx.unavailable?.(); return false; }
      if (failure?.code === 'record_moved') { ctx.moved?.(failure); return false; }
      return true;
    }
  };
  // `overrides` replaces fields of the linked record; a missing project_id means Global.
  const openOther = (other, overrides) => {
    const {project_slug, project_name, resource_type, revision, state, task_type} = other;
    const target = rwRecordFromItem({source: {type: other.type, id: other.id, project_id: other.project_id ?? null, project_slug, project_name,
      resource_type, revision, state, task_type, label: other.label || other.title, ...overrides}});
    return target ? ctx.navigate(target) : null;
  };
  if (TASK_SPECIAL_TYPES.includes(type) && typeof RECORD_RENDERERS === 'object' && RECORD_RENDERERS[type]) {
    const local = {task, ...task};
    const controller = RECORD_RENDERERS[type](host, {
      task: local, project: record.project || null,
      current: () => ctx.alive() && host.isConnected,
      apply(fresh) { Object.assign(local, fresh); Object.assign(task, fresh); },
      typeEditor: true,
      typeShown: () => ctx.normalizeTaskType?.(local, {force: true}),
      openTask: ({task_id, project_id, project_slug, label, title}) => { void openOther({type: 'task', id: task_id, project_id, project_slug, label, title}); },
      // Unlike an explicit null, an omitted scope inherits the Task's.
      openRelated: other => openOther(other, {task_type: undefined, project_id: Object.hasOwn(other, 'project_id') ? other.project_id : ownProject ?? null}),
      beforeNavigate: () => {},
      navigate: link => ctx.navigate(link),
    });
    if (typeof taskOutcomesMount === 'function') {
      const section = document.createElement('section');
      section.setAttribute('aria-label', 'Required outcomes');
      host.append(section);
      outcomes = taskOutcomesMount(section, record.project || null, task);
    }
    const onShow = controller?.onShow;
    return {...controller,
      async onShow() { if (await revalidateTask()) await onShow?.call(controller); },
      dispose() { outcomes?.dispose(); controller?.dispose?.(); },
    };
  }
  const navigate = link => openOther(link, {label: link.label, revision: undefined});
  const relatedMount = (relatedHost, fresh) => rwTaskRelatedMount(relatedHost, record, fresh, ctx);
  // The answer of an editor that saved or reread a Task whose type differs; false leaves it to the editor.
  const canonical = async (fresh, reload, requested, editor) => {
    const next = fresh.task_type || 'task';
    if (next === (record.task_type || type)) return false;
    // The owner's own saved type change is adopted although the old editor still reports it as dirty.
    const force = reload || requested === next;
    if (!force && editor?.dirty?.()) editor.changed?.('This task changed type elsewhere. Save or discard your edits to reload.');
    else if (!await ctx.adoptTaskType?.(fresh, {force})) editor.changed?.('This task changed type elsewhere. Reload to read the latest version.');
    return true;
  };
  if (ownProject == null && typeof globalTasksMount === 'function') {
    const editor = globalTasksMount(host, {initialTaskId: task.id, initialTask: task, takeAssignees: () => ctx.take?.('assignees'), embedded: true, onNavigate: navigate, renderRelated: relatedMount,
      onCanonical: (fresh, {reload = false, changes = null} = {}) => canonical(fresh, reload, changes?.task_type, editor)});
    page = editor;
    const dirty = () => !!editor?.dirty?.();
    return {dirty, hasUnsaved: dirty, onShow: revalidateTask,
      beforeLeave: () => editor?.beforeLeave?.() ?? true,
      changed(message) { editor?.changed?.(message); },
      dispose() { editor?.dispose?.(); host.replaceChildren(); }};
  }
  // tDetail redraws itself after a save, so one adapter serves as long as the page does.
  let live = null;
  const dirty = () => !!live?.dirty?.();
  const adapter = {
    get el() { return live?.el || null; },
    dirty, hasUnsaved: dirty,
    close: () => live?.close?.(),
    onShow: revalidateTask,
    changed(message) { if (live?.changed) live.changed(message); else ctx.changed?.(message); },
    dispose() { live?.close?.(); host.replaceChildren(); },
  };
  page = live = tDetail(task, {host, navigate, relatedMount, onMount: next => { page = live = next; },
    onCanonical: (fresh, {reload = false, body = null} = {}) => canonical(fresh, reload, body?.set?.task_type || body?.changes?.task_type, adapter)});
  return adapter;
}

function rwTaskRelatedMount(host, record, task, ctx) {
  const path = record.project ? `/project/${encodeURIComponent(record.project)}` : '/root';
  let generation = 0;
  const open = other => {
    const {type, id, project_slug, project_name, resource_type, revision, state, task_type} = other;
    const target = rwRecordFromItem({source: {type, id, project_id: other.project_id ?? null, project_slug: project_slug ?? null, project_name,
      label: other.label || other.title, resource_type, revision, state, task_type}}, {project: null});
    if (target) void ctx.navigate(target);
  };
  const load = async () => {
    const own = ++generation;
    host.innerHTML = '<span class="muted">Loading related records…</span>';
    try {
      const data = await ctx.take?.('related') || coreData(await post(`${path}/operations/relationships_list`,
        {item: {type: 'task', id: task.id}, direction: 'both', include_archived: false, limit: 50}));
      if (own !== generation || !host.isConnected || !ctx.alive()) return;
      host.replaceChildren();
      const seen = new Set();
      for (const edge of data.items || []) {
        const other = edge.source?.type === 'task' && edge.source?.id === task.id ? edge.target_item : edge.source_item;
        if (!other?.id || other.type === 'agent' || seen.has(rwSourceKey(other))) continue;
        seen.add(rwSourceKey(other));
        const row = elt('div', 'rw-related-row'), button = elt('button', 'rw-related-open');
        const typed = {source: {type: other.type}, resource_type: other.resource_type, task_type: other.task_type};
        button.type = 'button';
        button.innerHTML = `${rwTypeIcon(typed)}<span>${esc(rwTypeLabel(typed))}</span> ${esc(other.label || other.title || other.id)}`;
        button.onclick = () => open(other);
        row.append(button);
        host.append(row);
      }
      if (!host.children.length) host.innerHTML = '<p class="muted">No related records.</p>';
    } catch (error) {
      if (own !== generation || !host.isConnected) return;
      host.replaceChildren(stateBlock('failed', uiFailure(error, {load: true}), {run: () => { void load(); }}));
    }
  };
  void load();
  return {refresh: load, dispose() { generation++; }};
}

function rwSignoffDashboard(host, record, ctx) {
  host.classList.add('record-panel', 'rw-signoff-panel', 'sg-focus');
  const {id, project_id} = record.source;
  const active = () => ctx.alive() && host.isConnected;
  const view = sgCreateView({
    active, body: () => host, focusLayout: true, workspace: () => record.project || 'scope:global',
    global: project_id == null, category: record.category, item: () => ({id, projectId: project_id ?? null}),
    dropOnDenied: true,
    onUnavailable: () => { void ctx.unavailable?.(); },
    // A report's conversation is its Task's thread.
    onSelectedItem: selected => { if (typeof sgIsAcknowledge === 'function' && sgIsAcknowledge(selected)) ctx.report?.(selected.report_task || null); },
  });
  queueMicrotask(() => { if (active()) view.paint(); });
  const dirty = () => view.hasUnsaved();
  return {dirty, hasUnsaved: dirty, save: () => view.save(),
    onShow: async () => { if (await ctx.revalidateProject?.() ?? true) await view.refresh(); },
    dispose() { view.dispose(); host.replaceChildren(); }};
}

function rwActionContent(host, action, call = null) {
  if (typeof acActionReader !== 'function') throw new Error('The Action reader is unavailable.');
  return acActionReader(host, action, call ? {op: (name, body) => call(name, body)} : {});
}
async function rwActionDashboard(host, record, ctx, call) {
  host.classList.add('record-panel');
  const read = async () => (await call('actions_get', {action_id: record.source.id})).action;
  const action = await read();
  if (!ctx.alive()) return null;
  if (!action) throw new Error('Action is no longer available.');
  let reader = rwActionContent(host, action, call);
  return {dirty: () => false,
    async onShow() {
      try {
        const next = await read();
        if (!ctx.alive()) return;
        if (!next) throw Object.assign(new Error('Action is no longer available.'), {code: 'not_found'});
        reader?.dispose?.();
        reader = rwActionContent(host, next, call);
      } catch (failure) {
        // A transient failure keeps the last authorized read.
        if (ctx.alive() && (accessLost(failure) || sourceGone(failure))) await ctx.unavailable?.();
      }
    },
    dispose() { reader?.dispose?.(); host.replaceChildren(); },
  };
}

function rwFormatTime(value) {
  if (!value) return '—';
  if (typeof rtTime === 'function') return rtTime(value);
  try { return new Intl.DateTimeFormat('en-US', {weekday: 'short', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false}).format(new Date(value)); }
  catch (_) { return String(value); }
}
function rwReminderReader(host, record, item, reminder) {
  const box = elt('section', 'rw-reader rw-reminder'), text = item.label || record.label;
  box.append(elt('h3', '', 'Reminder'));
  host.append(box);
  if (typeof remindersDetailMount === 'function') {
    const view = remindersDetailMount(box, {text, ...reminder}, {project: record.project || null});
    return {dirty: () => false, hasUnsaved: () => false, onShow: () => view.refresh(), dispose() { view.dispose(); host.replaceChildren(); }};
  }
  const facts = [`Scheduled for: ${rwFormatTime(reminder.at)}`, `State: ${reminder.state || '—'}`];
  if (reminder.revision != null) facts.push(`Revision: ${reminder.revision}`);
  box.append(elt('p', 'rw-reminder-text', reminder.text || text || 'Reminder'), elt('p', 'muted rw-reminder-meta', facts.join(' · ')));
  return {dirty: () => false, hasUnsaved: () => false, dispose() { host.replaceChildren(); }};
}
function rwRoutineReader(host, record, ctx, routine) {
  let disposed = false, loading = false, cursor = null, generation = 0;
  const routineId = routine.id || record.source.id, base = record.project ? `/project/${encodeURIComponent(record.project)}` : '/root';
  const shell = elt('section', 'rw-reader rw-routine');
  shell.innerHTML = `<h3></h3><dl class="rw-routine-meta"></dl><div class="rw-routine-history"><h4>Run history</h4>
    <div class="rw-run-list"></div><p class="muted rw-run-empty">Loading runs…</p>
    <div class="rw-run-actions"><button type="button" class="btn-line btn-sm" data-routine-more hidden>More runs</button><button type="button" class="btn-line btn-sm" data-routine-retry hidden>Try again</button></div>
    <p class="ferr" role="alert" data-routine-error hidden></p></div>`;
  host.append(shell);
  const part = selector => shell.querySelector(selector);
  const meta = part('.rw-routine-meta'), list = part('.rw-run-list'), more = part('[data-routine-more]');
  const retry = part('[data-routine-retry]'), empty = part('.rw-run-empty'), error = part('[data-routine-error]');
  part('h3').textContent = routine.name || record.label || 'Routine';
  for (const [label, value] of [['Status', routine.status], ['Next scheduled', routine.next && rwFormatTime(routine.next)], ['Program', routine.program],
    ['Target', routine.target && ({root: 'Global', 'each-project': 'Each project', project: 'This project'}[routine.target] || routine.target)],
    ['Scheduling', routine.unavailable_reason], ['About', routine.why]])
    if (value) meta.append(elt('dt', '', label), elt('dd', '', String(value)));
  meta.hidden = !meta.children.length;
  function runRow(run) {
    const row = elt('div', 'rw-run-row'), started = run.started_at || run.created_at || run.start;
    const time = elt('time', 'rw-run-time', rwFormatTime(started));
    if (started) time.dateTime = started;
    row.append(elt('span', `rw-run-state ${run.state === 'failed' ? 'bad' : ''}`,
      {queued: 'Queued', running: 'Running', succeeded: 'Succeeded', failed: 'Failed', cancelled: 'Cancelled'}[run.state] || run.state || 'Unknown'), time);
    if (run.trigger) row.append(elt('span', 'rw-run-trigger', run.trigger));
    const jobId = run.job_id || run.result_json?.job_id;
    if (jobId) {
      const button = elt('button', 'btn-sm rw-run-job', 'View job');
      button.type = 'button';
      button.setAttribute('aria-label', `View job ${jobId}`);
      button.onclick = () => void ctx.navigate(rwRecordFromItem({source: {type: 'job', id: jobId, project_id: routine.project_id ?? record.source.project_id ?? null,
        project_slug: record.project, project_name: record.project_name, label: 'Job'}}, {project: record.project}));
      row.append(button);
    }
    return row;
  }
  async function load(append) {
    if (disposed || loading) return;
    loading = true;
    const own = ++generation, outdated = () => disposed || own !== generation || !ctx.alive();
    if (!append) {
      cursor = null;
      list.replaceChildren();
      empty.hidden = false;
      empty.textContent = 'Loading runs…';
    }
    more.disabled = true;
    retry.hidden = error.hidden = true;
    try {
      const data = coreData(await post(`${base}/operations/schedules_history`, {...(!record.project && {scope: 'global'}), schedule_id: routineId,
        runs: true, limit: 25, ...(append && cursor && {cursor})}));
      if (outdated()) return;
      list.append(...(data.runs || []).map(runRow));
      cursor = data.next_cursor || null;
      more.hidden = !cursor;
      empty.textContent = 'No runs yet.';
      empty.hidden = !!list.children.length;
    } catch (failure) {
      if (outdated()) return;
      error.textContent = uiFailure(failure, {load: true});
      error.hidden = retry.hidden = false;
      more.hidden = empty.hidden = true;
    } finally {
      if (own === generation) { loading = false; more.disabled = false; more.textContent = 'More runs'; }
    }
  }
  more.onclick = () => {
    if (loading) return;
    more.textContent = 'Loading…';
    void load(true);
  };
  retry.onclick = () => { void load(); };
  void load();
  return {dirty: () => false, hasUnsaved: () => false, dispose() { disposed = true; generation++; host.replaceChildren(); }};
}
async function rwJobDashboard(host, record, ctx) {
  host.classList.add('record-panel');
  const path = record.project ? `/project/${encodeURIComponent(record.project)}` : '/root';
  const data = coreData(await post(`${path}/operations/jobs_get`, {job_id: record.source.id, ...(!record.project && {scope: 'global'})}));
  if (!ctx.alive()) return null;
  const {job} = data;
  if (!job) throw new Error('This job is no longer available.');
  const box = elt('section', 'rw-reader rw-job'), meta = elt('dl', 'rw-routine-meta');
  for (const [label, value] of [['Kind', job.kind], ['State', job.state], ['Updated', job.updated_at && rwFormatTime(job.updated_at)], ['Attempts', job.attempts]])
    if (value != null && value !== '') meta.append(elt('dt', '', label), elt('dd', '', String(value)));
  box.append(elt('h3', '', 'Job'), meta);
  if (job.error_json?.code) box.append(elt('p', 'ferr', `Error: ${job.error_json.code}`));
  if (data.details_available === false) box.append(elt('p', 'muted', 'Full output is only available to the initiating agent and the owner.'));
  host.append(box);
  return {dirty: () => false, hasUnsaved: () => false, dispose() { host.replaceChildren(); }};
}

async function rwReferenceDashboard(host, record, ctx, call) {
  host.classList.add('record-panel');
  const {type, id} = record.source, kind = record.resource_type;
  let item = {}, content = {}, revalidate = null;
  if (record.project_id) {
    const request = {project_id: record.project_id, item: {...record.source, project_id: record.source.project_id ?? null}};
    const data = record.project_item_prefetched || await rwProjectCall('project_item_get', request);
    if (!ctx.alive()) return null;
    item = data.item || {};
    content = data.record || {};
    const label = item.label || content.label;
    if (label && label !== record.label) {
      // title() compares with the current label, so it runs before the descriptor changes.
      ctx.title?.({label});
      record.label = label;
    }
    // false: the entry was dropped or its host is gone. A transient failure keeps the authorized reader.
    revalidate = async () => {
      try {
        const check = await rwProjectCall('project_item_get', request);
        if (!ctx.alive()) return false;
        if (!check.item) throw Object.assign(new Error('Unavailable'), {code: 'not_found'});
        return true;
      } catch (failure) {
        if (!ctx.alive()) return false;
        if (accessLost(failure) || sourceGone(failure)) { await ctx.unavailable?.(); return false; }
        return true;
      }
    };
  }
  if (type === 'reference' && !record.url && !record.opening_target?.url) {
    const focused = (await rwProjectCall('focus_get', {item_id: id})).item;
    if (!ctx.alive()) return null;
    const target = focused?.reference?.target || focused?.opening_target;
    if (target?.url) record.url = target.url;
    else if (focused?.reference?.title) record.summary = 'This Reference has no openable target.';
  }
  if (type === 'routine' && !record.project_id) {
    const {schedule} = await call('schedules_get', {schedule_id: id, ...(!record.project && {scope: 'global'})});
    if (!ctx.alive()) return null;
    if (!schedule?.routine) throw new Error('This routine is no longer available.');
    return rwRoutineReader(host, record, ctx, {...schedule.routine, next: schedule.routine.next_at});
  }
  const access = {alive: () => ctx.alive(), onUnavailable: () => { void ctx.unavailable?.(); }};
  const readerCtx = {...ctx, project: record.project || null, current: access.alive};
  if (!record.project_id && (['document', 'documents', 'material', 'topic', 'person', 'entity', 'context_entities'].includes(type)
    || ['documents', 'context_entities'].includes(kind))) {
    const reader = await recordOpenContext(readerCtx, {type: {documents: 'document', context_entities: 'entity'}[type] || type, id, label: record.label,
      resource_type: kind}, {host, ...access});
    return reader || {dirty: () => false, dispose() { host.replaceChildren(); }};
  }
  const box = (title, extra = '') => {
    const node = elt('section', `rw-reader${extra}`);
    node.append(elt('h3', '', title));
    host.append(node);
    return node;
  };
  const facts = pairs => pairs.filter(([, value]) => value != null && value !== '').map(([label, value]) => `${label}: ${value}`).join(' · ');
  const tableReader = () => rwTableBody(box(content.table?.title || item.label || record.label || 'Table', ' rw-table-reader'), record, ctx, call);
  const tableController = (body, onShow) => ({...rwForwardEdits(body), onShow, dispose() { body?.dispose?.(); host.replaceChildren(); }});
  const still = (members = {}) => ({dirty: () => false, hasUnsaved: () => false, ...members, dispose: members.dispose || (() => { host.replaceChildren(); })});
  if (content.action) {
    const reader = rwActionContent(host, content.action, call);
    return {dirty: () => false, onShow: revalidate, dispose() { reader?.dispose?.(); host.replaceChildren(); }};
  }
  const doc = content.document || content.note;
  if (doc) {
    const wrapper = box(doc.title || item.label || record.label || 'Document', ' rw-document'), mount = elt('div', 'rw-document-mount');
    wrapper.append(mount);
    // The reader starts from the authorized envelope; paging fields may sit on either level.
    const initial = content.document ? {document: doc, complete: content.complete, next_cursor: content.next_cursor} : {note: doc, complete: true};
    if (content.document && doc.next_cursor && content.next_cursor == null) initial.next_cursor = doc.next_cursor;
    if (content.document && doc.complete != null && content.complete == null) initial.complete = doc.complete;
    const reader = await recordOpenDocument(readerCtx, {id, type, label: record.label, resource_type: kind},
      {label: record.label, ...doc}, {host: mount, initial, ...access});
    return still({async onShow() { if (revalidate && !await revalidate()) return; await reader?.onShow?.(); },
      dispose() { reader?.dispose?.(); wrapper.remove(); host.replaceChildren(); }});
  }
  if (content.table) {
    const body = await tableReader();
    return tableController(body, async () => { if (await revalidate()) await body?.onShow?.(); });
  }
  const nested = content.asset || content.entity || content.person;
  if (nested) {
    const node = box(nested.label || nested.title || item.label || 'Context');
    const body = nested.body || nested.summary || nested.about || nested.text;
    const meta = facts([['Kind', nested.kind], ['Role', nested.role], ['Organisation', nested.org], ['Email', nested.email], ['Phone', nested.phone], ['Revision', nested.revision]]);
    if (body) node.append(elt('div', 'work-source', String(body)));
    if (meta) node.append(elt('p', 'muted', meta));
    if (/^https?:\/\//.test(nested.url || '')) {
      const link = elt('a', '', 'Open link');
      Object.assign(link, {href: nested.url, target: '_blank', rel: 'noopener noreferrer'});
      node.append(link);
    }
    if (!body && !meta) node.append(elt('p', 'muted', 'No further detail is recorded.'));
    return {dirty: () => false, onShow: revalidate, dispose() { host.replaceChildren(); }};
  }
  if (content.email || kind === 'email_conversations') {
    host.classList.add('record-panel');
    historicalEmailMount(host);
    return {dirty: () => false, dispose() { host.replaceChildren(); }};
  }
  const url = record.url || item.url || content.url || (record.opening_target?.type === 'url' ? record.opening_target.url : null);
  if (url) {
    const safe = rwSafeUrl(url);
    if (!safe) throw new Error('This reference URL is unavailable.');
    host.innerHTML = `<iframe class="agfocus-reference-frame" aria-label="${rwEsc(record.label || 'Reference')}" src="${rwEsc(safe)}" referrerpolicy="no-referrer" sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-downloads" allow="clipboard-read; clipboard-write; fullscreen"></iframe><p class="muted agfocus-reference-help">If this site prevents embedding, <a href="${rwEsc(safe)}" target="_blank" rel="noopener noreferrer">open it in a new tab</a>.</p>`;
    return still();
  }
  if ((kind || item.resource_type) === 'data_tables') {
    const body = await tableReader();
    return tableController(body, async () => { if (await revalidate?.()) await body?.onShow?.(); });
  }
  if (record.project_id) {
    if (content.reminder || content.routine) {
      const reader = content.reminder ? rwReminderReader(host, record, item, content.reminder)
        : rwRoutineReader(host, record, ctx, content.routine);
      if (revalidate) reader.onShow = revalidate;
      return reader;
    }
    const node = box(item.label || record.label || 'Record');
    const summary = content.summary || content.overview || content.body || item.summary || '';
    const meta = facts([['Scope', 'project_name'], ['State', 'state'], ['Type', 'task_type'], ['Kind', 'kind'], ['Revision', 'revision']]
      .map(([label, key]) => [label, content[key] ?? item[key]]));
    if (summary) node.append(elt('div', 'work-source', String(summary)));
    if (meta) node.append(elt('p', 'muted', meta));
    if (!summary && !meta) node.append(elt('p', 'muted', 'No preview available.'));
    return still({onShow: revalidate});
  }
  const node = elt('section', 'rw-reader');
  node.append(elt('p', 'work-source', record.summary || 'No preview available.'));
  host.append(node);
  return still();
}
function rwSafeUrl(value) {
  try {
    const url = value && !/\s/.test(value) ? new URL(value) : null;
    return url && ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password ? url.href : null;
  } catch (_) { return null; }
}

// A wrapper around a Table body reports and settles that body's own unsaved CRM edits.
function rwForwardEdits(controller) {
  const dirty = () => !!controller && rwDirty(controller);
  return {dirty, hasUnsaved: dirty,
    ...(typeof controller?.save === 'function' && {save: () => controller.save()}),
    ...(typeof controller?.discard === 'function' && {discard: () => controller.discard()})};
}

// A CRM is its own grid (tables-crm.js); any other table is read here, with server search, sort and Export CSV.
async function rwTableBody(host, record, ctx, call) {
  const id = record.source.id, project = record.project || null, scope = !record.project && {scope: 'global'};
  const fetchTable = async () => (await call('tables_get', {table_id: id, ...scope})).table;
  let table = await fetchTable();
  if (!ctx.alive()) return null;
  if (!table) throw new Error('This table is no longer available.');
  if (table.title) ctx.title?.({label: table.title});
  const projects = () => state.projects || [];
  const tableProjectId = Object.hasOwn(table, 'project_id') ? table.project_id : project ? projects().find(row => row.slug === project)?.id : null;
  // The scope a reference from this table points into; null when its slug and project_id disagree.
  const canonicalScope = ref => {
    const named = ref?.project_slug ? projects().find(row => row.slug === ref.project_slug) : null;
    const hasId = Object.hasOwn(ref || {}, 'project_id');
    const projectId = (hasId ? ref.project_id : named?.id ?? (ref?.project_slug || tableProjectId)) ?? null;
    if (projectId === null) return {project_id: null, project_slug: null};
    const row = projects().find(candidate => [candidate.id, candidate.project_id, candidate.slug].includes(projectId));
    if (hasId && named && row && named.id !== row.id) return null;
    return {project_id: projectId, project_slug: row?.slug || (projectId === tableProjectId ? project : null)};
  };
  const parentCrm = {type: 'table', id: table.id, project_id: tableProjectId, label: table.title || record.label || 'CRM'};
  const crmReady = typeof crmThreadMount === 'function' && typeof crmTableMount === 'function';
  if (crmReady && crmIsCrm(table)) {
    ctx.markCrmTable?.({...parentCrm});
    const crmHost = elt('div', 'crm-host');
    host.append(crmHost);
    const crm = crmTableMount(crmHost, {project, table, draftKey: JSON.stringify(['rw', project, table.id]), drafts: rwCrmDrafts,
      onOpenRecord: entry => {
        const ref = entry?.record_ref, where = ref?.id && !entry.unavailable && canonicalScope(ref);
        if (!where) return;
        const target = rwRecordFromItem({source: {type: 'task', id: ref.id, ...where, label: entry.record?.title,
          task_type: entry.record?.task_type, state: entry.record?.status}}, {can_thread: true});
        if (target) void ctx.navigate(target, {parentTable: {...parentCrm, entry_id: entry.id}});
      },
      isActive: () => ctx.alive() && host.isConnected, onUnavailable: () => { void ctx.unavailable?.(); }});
    return {dirty: () => crm.dirty(), hasUnsaved: () => crm.dirty(), save: () => crm.save(), discard: () => crm.discard(), onShow: () => crm.refresh(),
      dispose() { crm.dispose(); host.replaceChildren(); }};
  }
  const view = {query: '', order: '', descending: false};
  const filter = () => ({...(view.query && {query: view.query}), ...(view.order && {order_by: view.order, descending: view.descending})});
  const tools = elt('div', 'rw-table-tools');
  tools.innerHTML = searchField({placeholder: 'Search rows'});
  const search = tools.querySelector('input'), count = elt('span', 'rw-table-count'), csv = elt('button', 'btn-line btn-sm', 'Export CSV');
  const wrap = elt('div', 'rw-table-wrap'), grid = elt('table', 'rw-table'), head = elt('thead'), body = elt('tbody');
  const place = elt('div', 'rw-table-state'), more = elt('button', 'btn-line btn-sm', 'Load more'), teamHost = elt('section', 'rw-table-team');
  csv.type = more.type = 'button';
  more.hidden = true;
  count.setAttribute('role', 'status');
  tools.append(count, csv);
  wrap.tabIndex = 0;
  wrap.setAttribute('role', 'region');
  wrap.setAttribute('aria-label', table.title || 'Table');
  grid.append(head, body);
  wrap.append(grid);
  // A Project reader has already printed the title as its h3.
  if (![...host.children].some(child => child.tagName === 'H3')) host.append(elt('h4', '', table.title || record.label || 'Table'));
  if (table.description) host.append(elt('p', 'muted', table.description));
  host.append(tools, wrap, place, more, teamHost);
  const team = crmReady ? crmThreadMount(teamHost, {project, table, navigate: ref => {
    const where = canonicalScope(ref), target = where && rwRecordFromItem({source: {...ref, ...where}});
    return target ? ctx.navigate(target, {parentTable: crmIsCrm(table) ? parentCrm : null}) : null;
  }}) : null;
  let cursor = null, rows = [], generation = 0, disposed = false, loading = false, timer = null;
  const align = column => column.type === 'number' ? 'rw-number' : '';
  function paintHead() {
    const focused = head.contains(document.activeElement) ? document.activeElement.dataset.sort : null;
    const line = elt('tr');
    for (const column of table.columns || []) {
      const on = view.order === column.id, name = column.name || column.id, cell = elt('th', align(column));
      cell.scope = 'col';
      if (on) cell.setAttribute('aria-sort', view.descending ? 'descending' : 'ascending');
      // The server cannot order free-form values.
      if (column.type === 'json') cell.textContent = name;
      else {
        const sort = elt('button', 'rw-table-sort', name), arrow = elt('span', '', on ? view.descending ? '↓' : '↑' : '');
        sort.type = 'button';
        sort.dataset.sort = column.id;
        sort.title = `Sort by ${name}`;
        arrow.setAttribute('aria-hidden', 'true');
        sort.append(arrow);
        sort.onclick = () => { view.descending = on && !view.descending; view.order = column.id; paintHead(); void loadRows(); };
        cell.append(sort);
      }
      line.append(cell);
    }
    head.replaceChildren(line);
    if (focused) [...head.querySelectorAll('[data-sort]')].find(button => button.dataset.sort === focused)?.focus({preventScroll: true});
  }
  function rowOf(row) {
    const line = elt('tr');
    for (const column of table.columns || []) {
      const value = row.cells && Object.hasOwn(row.cells, column.id) ? row.cells[column.id] : null;
      line.append(elt('td', align(column), value == null ? '' : typeof value === 'object' ? JSON.stringify(value) : String(value)));
    }
    return line;
  }
  function paintCount() {
    const read = rows.length, shown = `${read} ${read === 1 ? 'row' : 'rows'}`;
    count.textContent = !cursor ? shown : view.query ? `${shown} shown, more match`
      : Number.isFinite(table.row_count) && table.row_count > read ? `${read} of ${table.row_count} rows` : `${shown} shown, more available`;
    more.hidden = !cursor;
    wrap.hidden = !read;
  }
  const readTable = async () => { table = await fetchTable() || table; };
  // One page; `fromTop` marks a restart because the table changed since its columns were read.
  async function readPage(after) {
    const args = {table_id: id, limit: 50, ...filter(), ...scope};
    let data = null;
    try { data = await call('tables_rows_list', {...args, ...(after && {cursor: after})}); }
    catch (failure) {
      // A cursor is good for one version of the table only.
      const {revision} = table;
      if (!after || failure.code !== 'validation_error') throw failure;
      await readTable();
      if (table.revision === revision) throw failure;
    }
    for (let again = 0; !data || data.table_revision != null && table.revision != null && data.table_revision !== table.revision; again++) {
      if (again === 3) throw new Error('This table is being changed right now.');
      await readTable();
      data = {...await call('tables_rows_list', args), fromTop: true};
    }
    return data;
  }
  // A newer search or sort supersedes a read in flight; a further page waits for the one before it.
  async function loadRows(append = false) {
    if (disposed || !ctx.alive() || append && loading) return;
    clearTimeout(timer);
    loading = true;
    const own = ++generation, current = () => !disposed && own === generation && ctx.alive();
    more.disabled = true;
    if (!rows.length) place.replaceChildren(stateBlock('loading', 'Loading rows…'));
    try {
      const data = await readPage(append ? cursor : null);
      if (!current()) return;
      const items = data.items || [], add = append && !data.fromTop;
      rows = add ? [...rows, ...items] : items;
      cursor = data.next_cursor || null;
      if (!add) {
        paintHead();
        body.replaceChildren();
        wrap.scrollTop = 0;
      }
      body.append(...items.map(rowOf));
      place.replaceChildren(...(rows.length ? [] : [stateBlock('empty', view.query ? `No row has “${view.query}”.` : 'This table has no rows yet.')]));
      paintCount();
    } catch (failure) {
      if (!current()) return;
      if (accessLost(failure) || sourceGone(failure)) { await ctx.unavailable?.(); return; }
      place.replaceChildren(stateBlock('failed', uiFailure(failure, {load: true}), {run: () => { void loadRows(append); }}));
    } finally {
      if (own === generation) { loading = false; more.disabled = false; }
    }
  }
  search.oninput = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      const query = search.value.trim();
      if (query === view.query) return;
      view.query = query;
      void loadRows();
    }, 300);
  };
  more.onclick = () => { void loadRows(true); };
  csv.onclick = () => { void dataExportCsv(project, table, csv, filter()); };
  paintHead();
  await loadRows();
  return {dirty: () => false, hasUnsaved: () => false,
    // Shown again, rows, search and place stay unless the table changed.
    async onShow() {
      const {revision} = table;
      try {
        await readTable();
        if (ctx.alive() && !disposed && table.revision !== revision) await loadRows();
      } catch (failure) {
        if (!disposed && ctx.alive() && (accessLost(failure) || sourceGone(failure))) await ctx.unavailable?.();
      }
    },
    dispose() { disposed = true; generation++; clearTimeout(timer); team?.dispose(); host.replaceChildren(); },
  };
}
async function rwTableDashboard(host, record, ctx, call) {
  host.classList.add('record-panel');
  const body = await rwTableBody(host, record, ctx, call);
  return body || {dirty: () => false, hasUnsaved: () => false, dispose() { host.replaceChildren(); }};
}

// A Project's Actions and Signoffs as timeline rows, closed ones included, at most 20 pages of each.
async function rwProjectTimelineRows(projectId) {
  const kinds = {action: 'Action', signoff: 'Signoff'};
  const read = async section => {
    const items = [];
    let cursor = null, pages = 0;
    do {
      const data = await rwProjectCall('project_items_list', {project_id: projectId, section, root_tasks_only: false,
        include_closed: true, include_archived: false, limit: 50, ...(cursor && {cursor})});
      items.push(...(data.items || []));
      cursor = data.next_cursor;
    } while (cursor && ++pages < 20);
    return items;
  };
  const lists = await Promise.all([read('actions'), read('signoffs')]);
  return lists.flat().filter(item => kinds[item.type]).map(item => ({
    id: `${item.type}:${item.id}`, at: item.updated_at || item.created_at || '', text: item.label || 'Untitled', kind: item.type,
    meta: [kinds[item.type] + (item.type === 'signoff' && item.state ? ` · ${item.state}` : '')], quotes: [], item,
  }));
}
async function rwProjectCall(operation, args = {}, options = {}) {
  return coreData(await post(`/root/operations/${operation}`, {scope: 'global', ...args, ...options}));
}
// The named inventory sections as one list, newest update first. refresh() rereads from the first page.
function rwProjectInventory(host, project, sections, {navigate, label = 'items'} = {}) {
  const projectId = project.id;
  const states = new Map(sections.map(section => [section, {items: [], cursor: null, loaded: false}]));
  let generation = 0, disposed = false, loading = false;
  host.innerHTML = '<div class="rw-project-list"></div><button type="button" class="btn-line btn-sm rw-project-more" data-project-more hidden>More</button><p class="muted rw-project-empty" hidden>Nothing here yet.</p><p class="ferr" role="alert" data-project-error hidden></p>';
  const list = host.querySelector('.rw-project-list'), more = host.querySelector('[data-project-more]');
  const empty = host.querySelector('.rw-project-empty'), errorBox = host.querySelector('[data-project-error]');
  const stamp = item => Date.parse(item.updated_at || item.created_at || '') || 0;
  function rowFor(item) {
    const row = elt('div', 'rw-project-row'), open = elt('button', 'rw-project-open'), icon = elt('span', 'rw-project-icon');
    const {association} = item;
    row.dataset.rwItemType = item.type;
    open.type = 'button';
    icon.innerHTML = rwTypeIcon({source: {type: item.type}, task_type: item.task_type, resource_type: item.resource_type});
    const scope = item.project_id == null ? 'Global' : item.project_id !== projectId ? item.project_name || item.project_slug || 'Other Project' : '';
    const tag = (name, text) => {
      const span = elt('span', name, text);
      span.hidden = !text;
      return span;
    };
    open.append(icon, elt('span', 'rw-project-label', item.label || 'Untitled'), tag('rw-project-scope', scope),
      tag('rw-project-state', item.state || (association?.owned ? 'Owned' : '')),
      tag('rw-project-assoc', association?.linked ? association.owned ? 'Owned · Linked' : 'Linked' : ''));
    open.setAttribute('aria-label', [item.label, scope, item.state].filter(Boolean).join(', '));
    open.onclick = () => {
      const target = rwRecordFromProjectItem(item, project);
      if (target) void navigate?.(target);
    };
    row.append(open);
    if (association?.linked && association.link_id) {
      const unlink = elt('button', 'btn-sm rw-project-unlink', 'Unlink');
      unlink.type = 'button';
      unlink.setAttribute('aria-label', `Unlink ${item.label || 'item'}`);
      // The key is kept after an unclear outcome, so a retry cannot unlink twice.
      let key = null, pending = false;
      unlink.onclick = async () => {
        if (pending) return;
        pending = unlink.disabled = true;
        key ||= newRequestId();
        try {
          await rwProjectCall('project_items_unlink', {project_id: projectId, link_id: association.link_id,
            expected_revision: association.link_revision}, {idempotency_key: key});
          if (!disposed) await load(false);
        } catch (failure) {
          unlink.disabled = false;
          if (['validation_error', 'forbidden', 'policy_denied', 'not_found', 'revision_conflict'].includes(failure.code)) key = null;
          if (!disposed) { errorBox.textContent = uiFailure(failure); errorBox.hidden = false; }
        } finally { pending = false; }
      };
      row.append(unlink);
    }
    return row;
  }
  function paint() {
    const all = [...states.values()];
    const items = all.flatMap(state => state.items).sort((a, b) => stamp(b) - stamp(a));
    list.replaceChildren(...items.map(rowFor));
    empty.hidden = !errorBox.hidden || !!items.length || !loading && !all.every(state => state.loaded);
    empty.textContent = loading && !items.length ? 'Loading…' : 'Nothing here yet.';
    more.hidden = !all.some(state => state.cursor);
    more.textContent = loading && items.length ? 'Loading more…' : 'More';
  }
  async function load(append = false) {
    const own = ++generation;
    loading = more.disabled = errorBox.hidden = true;
    errorBox.replaceChildren();
    paint();
    const targets = sections.filter(section => !append || states.get(section).cursor);
    try {
      const pages = await Promise.all(targets.map(section => rwProjectCall('project_items_list', {project_id: projectId, section,
        root_tasks_only: false, include_closed: false, include_archived: false, limit: 25, ...(append && {cursor: states.get(section).cursor})})));
      if (disposed || own !== generation) return;
      targets.forEach((section, index) => {
        const state = states.get(section), page = pages[index] || {};
        state.items = [...(append ? state.items : []), ...(page.items || [])];
        state.cursor = page.next_cursor || null;
        state.loaded = true;
      });
    } catch (failure) {
      if (disposed || own !== generation) return;
      // A denied read revokes the whole inventory; a transient failure keeps the authorized rows.
      const denied = accessLost(failure) || sourceGone(failure);
      for (const state of states.values()) Object.assign(state, denied && {items: [], cursor: null}, {loaded: true});
      const retry = elt('button', 'btn-line btn-sm', 'Try again');
      retry.type = 'button';
      retry.onclick = () => { if (!disposed) void load(append && !denied); };
      errorBox.replaceChildren(elt('span', '', denied ? `This project's ${label} are unavailable.` : `${uiFailure(failure, {load: true})} `), retry);
      errorBox.hidden = false;
    } finally {
      if (!disposed && own === generation) { loading = more.disabled = false; paint(); }
    }
  }
  more.onclick = () => load(true);
  paint();
  void load(false);
  return {
    refresh: () => load(false),
    dispose() { disposed = true; generation++; host.replaceChildren(); },
  };
}
function rwProjectHierarchy(shell, project, ctx) {
  const path = Array.isArray(project.path) ? project.path.slice(0, -1) : [];
  const where = shell.querySelector('.rw-project-parent'), box = shell.querySelector('.rw-project-subprojects');
  where.textContent = path.length ? `Subproject of ${path.map(item => item.name || item.slug).join(' › ')}` : '';
  where.hidden = !path.length;
  const children = Array.isArray(project.subprojects) ? project.subprojects : [];
  box.hidden = !children.length;
  box.querySelector('.rw-project-list').replaceChildren(...children.map(child => {
    const row = elt('div', 'rw-project-row'), open = elt('button', 'rw-project-open'), icon = elt('span', 'rw-project-icon');
    row.dataset.rwItemType = 'project';
    open.type = 'button';
    icon.innerHTML = rwTypeIcon({source: {type: 'project'}});
    open.append(icon, elt('span', 'rw-project-label', child.name || child.slug));
    open.setAttribute('aria-label', `Subproject ${child.name || child.slug}`);
    open.onclick = () => {
      const target = rwRecordFromItem({source: {type: 'project', id: child.id, project_id: child.id, project_slug: child.slug, label: child.name}}, {can_thread: true});
      if (target) void ctx.navigate(target);
    };
    row.append(open);
    return row;
  }));
}
async function rwProjectDashboard(host, record, ctx) {
  host.classList.add('record-panel', 'rw-project-panel');
  const projectId = record.source.id;
  const read = async () => (await rwProjectCall('project_record_get', {project_id: projectId})).project;
  const found = await read();
  if (!ctx.alive()) return null;
  if (!found) throw new Error('This Project is unavailable.');
  const project = Object.assign({id: projectId, name: record.label, summary: '', archived: false}, found, {id: projectId});
  // The Project row supplies the exact name, over any Focus display name.
  const rename = name => {
    if (!name || name === record.label) return;
    ctx.title?.({label: name});
    record.label = name;
  };
  rename(found.name);
  const shell = elt('div', 'rw-project');
  shell.innerHTML = '<section class="rw-project-head"><h3 class="rw-project-name"></h3><span class="rw-project-archived" hidden>Archived</span><p class="rw-project-parent muted small" hidden></p><p class="rw-project-summary muted"></p></section><section class="rw-project-subprojects" aria-label="Subprojects" hidden><p class="muted small">Subprojects</p><div class="rw-project-list"></div></section><div class="rw-project-body"></div>';
  host.append(shell);
  const paint = fresh => {
    rename(fresh.name);
    shell.querySelector('.rw-project-name').textContent = fresh.name || record.label || 'Project';
    shell.querySelector('.rw-project-summary').textContent = fresh.summary || '';
    shell.querySelector('.rw-project-archived').hidden = !fresh.archived;
    rwProjectHierarchy(shell, fresh, ctx);
  };
  paint(project);
  ctx.title?.(record);
  const inventory = rwProjectInventory(shell.querySelector('.rw-project-body'), project, ['documents', 'tables'],
    {navigate: target => ctx.navigate(target), label: 'documents and tables'});
  let disposed = false;
  return {dirty: () => false, hasUnsaved: () => false,
    async onShow() {
      if (disposed) return;
      try {
        const fresh = await read();
        if (disposed) return;
        if (!fresh) throw Object.assign(new Error('This Project is unavailable.'), {code: 'not_found'});
        paint(fresh);
        await inventory.refresh();
      } catch (failure) {
        if (disposed) return;
        if (accessLost(failure) || sourceGone(failure)) await ctx.unavailable?.();
        else void inventory.refresh();
      }
    },
    dispose() { disposed = true; inventory.dispose(); host.replaceChildren(); },
  };
}
