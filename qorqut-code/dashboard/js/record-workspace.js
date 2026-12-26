// The shared record workspace. A selected record shows exactly one
// full-width pane: its dashboard, private conversation, or task Activity. The header keeps
// Back (in-pane related navigation), the record title, the record-type, Chat and Activity tabs,
// and Close. Entries stay mounted in a bounded navigation stack so tab changes and Back
// preserve dashboard edits, drafts and scroll instead of rebuilding conversations.
const RW_MAX_STACK = 20;
// Unsaved CRM cell/stage edits made in a record workspace; keyed by Table scope so they survive tab switches.
const rwCrmDrafts = new Map();
const RW_CHAT_ICON = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 15a3 3 0 0 1-3 3H8l-4 3V6a3 3 0 0 1 3-3h10a3 3 0 0 1 3 3z"/><path d="M8 8h8M8 12h5"/></svg>';
// The existing Project icon (the Project management briefcase) also marks a Project record.
const RW_PROJECT_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="7" width="18" height="14" rx="2"/><path d="M8 7V5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M3 12a24 24 0 0 0 18 0M10 13h4"/></svg>';
const RW_LINK_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 14 14 10M8 16l-1 1a4 4 0 0 1-6-6l4-4a4 4 0 0 1 6 0M16 8l1-1a4 4 0 0 1 6 6l-4 4a4 4 0 0 1-6 0"/></svg>';
const RW_FILE_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 3H5v18h14V8zM14 3v5h5M8 13h8M8 17h8"/></svg>';
const RW_TABLE_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M9 4v16"/></svg>';
// The page that lists every table (js/tables.js tablesListMount), opened like a record so that Back returns to it.
const RW_TABLES_REF = {type: 'tables', id: 'all', project_id: null, label: 'Tables', can_thread: false};
// A record gets a Chat tab only when the private channel already supports that source type,
// or when the typed contract says this exact inventory target is an existing private source.
const RW_THREAD_TYPES = new Set(['task', 'signoff', 'project', 'reference', 'table']);
let rwPanelSequence = 0;

// The Tasks tab of a Project record: the Work view (js/agent-work.js) limited to that project. Null when the view is not loaded.
function rwTasksProject(record) {
  if (record?.source?.type !== 'project' || record.scopeMissing || !record.project || typeof agentWorkMount !== 'function') return null;
  return {id: record.source.id, slug: record.project, name: record.project_name || record.label};
}
// The Automation tab of a Project record: the old Automation section, on its own tab.
function rwAutomationProject(record) {
  return record?.source?.type === 'project' && !record.scopeMissing ? {id: record.source.id} : null;
}
// The Folder tab of a Project is simply "Project"; other records keep "<Type> dashboard".
const rwDashboardLabel = record => ({project: 'Project', tables: 'Tables'})[record?.source?.type] || `${rwTypeLabel(record)} dashboard`;
function rwEsc(value) { return esc(value == null ? '' : value); }
// The scoped canonical identity: a bare id is never enough to tell two scopes apart.
function rwSourceKey(source) {
  if (!source) return '';
  return [source.type, source.project_id ?? 'global', source.id].join(':');
}
function rwRecordKey(record) { return rwSourceKey(record.source); }
// Existing dashboard controllers differ: Story has hasUnsaved(), Customer exposes dirty().
function rwDirty(dashboard) {
  if (!dashboard) return false;
  if (typeof dashboard.hasUnsaved === 'function') return !!dashboard.hasUnsaved();
  if (typeof dashboard.dirty === 'function') return !!dashboard.dirty();
  return false;
}
function rwTypeLabel(record) {
  const source = record.source || {};
  if (source.type === 'project') return 'Project';
  if (source.type === 'tables') return 'Tables';
  if (source.type === 'table') return 'Table';
  if (source.type === 'signoff') return 'Signoff';
  if (source.type === 'task') {
    const task = {task_type: record.task_type || source.task_type, record_type: record.record_type ?? source.record_type};
    return typeof taskTypeLabel === 'function' ? taskTypeLabel(task) : TASK_TYPE_LABELS[task.task_type] || 'Task';
  }
  if (source.type === 'email') return 'Email';
  if (source.type === 'reference') return 'Reference';
  if (source.type === 'action') return 'Action';
  if (source.type === 'job') return 'Job';
  if (source.type === 'material') return 'Material';
  if (source.type === 'person') return 'Person';
  if (source.type === 'topic') return 'Topic';
  return ({data_tables: 'Table', documents: 'Document', action_logs: 'Action', agent_profiles: 'Agent', context_entities: 'Reference',
    owner_reminders: 'Reminder', routines: 'Routine', routine_runs: 'Routine run', jobs: 'Job'}
    [record.resource_type] || 'Record');
}
function rwTypeIcon(record) {
  const source = record.source || {};
  if (source.type === 'project') return RW_PROJECT_ICON;
  if (source.type === 'signoff' || record.resource_type === 'signoffs') return T_VIEW_ICON.signoffs;
  const special = taskTypeIcon(record.task_type || source.task_type);
  if (special) return special;
  if (source.type === 'task') return T_VIEW_ICON.tasks;
  if (source.type === 'email') return `<span class="task-type-icon task-type-icon-email" role="img" aria-label="Email"></span>`;
  if (['table', 'tables'].includes(source.type) || record.resource_type === 'data_tables') return RW_TABLE_ICON;
  if (record.resource_type === 'documents') return RW_FILE_ICON;
  if (source.type === 'action' || record.resource_type === 'action_logs') return T_VIEW_ICON.activity;
  if (record.resource_type === 'owner_reminders') return T_VIEW_ICON.calendar;
  if (record.resource_type === 'routines') return (typeof RT_ICONS === 'object' && RT_ICONS.active) || T_VIEW_ICON.calendar;
  if (source.type === 'job' || record.resource_type === 'jobs') return (typeof RT_ICONS === 'object' && RT_ICONS.logs) || T_VIEW_ICON.calendar;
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
// One record descriptor built from a Focus card or a related reference. Nothing is fetched here.
function rwRecordFromItem(item, options = {}) {
  if (!item) return null;
  const binding = item.conversation || null;
  const source = item.resolved_source || item.source
    || (binding?.type === 'reference' ? {...binding, label: item.reference?.title || item.label, resource_type: 'focus_cards'} : null);
  if (!source || !source.type || !source.id) return null;
  // Explicit null is Global and must not fall through to a binding or parent context.
  const hasProjectId=Object.hasOwn(source,'project_id')
    || !!(item.source && Object.hasOwn(item.source,'project_id'))
    || !!(item.conversation && Object.hasOwn(item.conversation,'project_id'));
  const projectId = Object.hasOwn(source, 'project_id') ? source.project_id
    : item.source && Object.hasOwn(item.source, 'project_id') ? item.source.project_id
    : item.conversation && Object.hasOwn(item.conversation, 'project_id') ? item.conversation.project_id : null;
  // A link or reference can carry a project id without a slug. Resolve the slug from the loaded
  // project list instead of falling back to the context's or a fixed local slug.
  const knownSlug = projectId != null && typeof state !== 'undefined'
    ? (state.projects || []).find(b => b.id === projectId || b.project_id === projectId || b.slug === projectId)?.slug || null
    : null;
  const explicitSlug = projectId != null ? (source.project_slug || item.context_project_slug || null) : null;
  // A non-null project id without an accessible slug must be reported, never routed to /root.
  // A context slug is only a fallback for an item that has no explicit project id.
  const project = projectId == null ? (hasProjectId ? null : options.project || null) : (explicitSlug || knownSlug || null);
  const scopeMissing = projectId != null && !project;
  const taskType = source.task_type || item.task_type || '', recordType = source.record_type ?? item.record_type ?? null;
  const label = source.type === 'project'
    ? (source.label || source.project_name || 'Project')
    : (source.label || item.label || source.title || item.reference?.title || 'Record');
  // A Focus reference is an actual private source; an ordinary email or inventory reading is not.
  const threaded = source.type === 'reference' ? !!binding : RW_THREAD_TYPES.has(source.type) && source.type !== 'reference';
  return {
    source: {type: source.type, id: source.id, project_id: projectId},
    project, project_name: source.project_name || null, label, task_type: taskType, record_type: recordType, state: source.state || item.state || null,
    resource_type: source.resource_type || item.resource_type || null, summary: source.summary || item.summary || null,
    opening_target: item.opening_target || null, url: source.url || item.url || item.opening_target?.url || item.reference?.target?.url || null,
    can_thread: options.can_thread ?? threaded,
    revision: item.source_revision ?? source.revision ?? null,
    project_id: options.project_id || null,
    project_item: options.project_item || null,
    scopeMissing,
  };
}
// A Project inventory row names both its owning Project and the target's own scope.
function rwRecordFromProjectItem(item, project) {
  if (!item || !item.type || !item.id) return null;
  return rwRecordFromItem({
    source: {type: item.type, id: item.id, project_id: item.project_id ?? null, project_slug: item.project_slug,
      project_name: item.project_name, resource_type: item.resource_type, task_type: item.task_type, state: item.state,
      label: item.label, revision: item.revision},
    item, ...(item.can_thread === undefined ? {} : {can_thread: item.can_thread}),
  }, {project_id: project?.id ?? null,
    ...(item.can_thread === undefined ? {} : {can_thread: item.can_thread})});
}

// ---------------------------------------------------------------- confirm discard
// Only a genuinely destructive discard asks; tab switches and Back never do.
function rwConfirmDiscard(entry) {
  return new Promise(resolve => {
    let settled = false;
    const finish = value => { if (settled) return; settled = true; resolve(value); };
    // core.modal calls onClose synchronously while closing, so settle the intended result first.
    const actions = [{label: 'Keep editing', onClick: close => { finish(false); close(); }}];
    if (typeof entry?.dashboard?.save === 'function') actions.push({label: 'Save', primary: true, onClick: async (close, el) => {
      const error = el.querySelector('[role="alert"]');
      try {
        const saved = await entry.dashboard.save();
        if (saved === false) throw new Error('The dashboard could not save. Your edits are still here.');
        if (!entry.alive) { finish(false); close(); return; }
        finish(true); close();
      } catch (failure) {
        if (!entry.alive) { finish(false); close(); return; }
        // Keep the dashboard and its retry/conflict UI alive. Close the confirmation as a
        // canceled navigation, never as a successful save.
        if (entry.dashboard) {
          const dashboardError = entry.dashHost?.querySelector('[data-story-error], [data-customer-error], .ferr');
          if (dashboardError) { dashboardError.textContent = uiFailure(failure); dashboardError.hidden = false; }
        }
        if (error) { error.textContent = uiFailure(failure); error.hidden = false; }
        finish(false); close();
      }
    }});
    actions.push({label: 'Discard', onClick: close => { try { entry?.dashboard?.discard?.(); } catch (_) { /* dropped with the dashboard */ } finish(true); close(); }});
    modal({stack: true, width: 460, title: 'Unsaved changes', body: '<p>This record dashboard has unsaved changes.</p><p class="ferr" role="alert" hidden></p>',
      actions, onClose: () => finish(false)});
  });
}

// ---------------------------------------------------------------- controller
// host receives the workspace. options:
//   visible(): whether the workspace is on screen for unread acknowledgment
//   onClose(): hide the surrounding pane after the record was closed by the owner
//   onRead(source), onUnread(source)
function recordWorkspaceMount(host, options = {}) {
  if (!host) return null;
  host.classList.add('rw');
  host.replaceChildren();
  const recordsHost = elt('div', 'rw-records');
  host.append(recordsHost);
  let stack = [], disposed = false, pendingEviction = false;
  // The Chat area that shows record threads: this window's, or the parent's when Focus runs in its frame.
  const chatWindow = (() => { try { return window.parent !== window && typeof window.parent.globalChatPairedSource === 'function' ? window.parent : window; } catch (_) { return window; } })();
  chatWindow.addEventListener?.('global-chat-paired', onPairedThread);
  const api = {
    open, navigate, back, close, dispose, current, refresh, hasUnsaved, isOpen: () => stack.length > 0,
    entry, root: () => stack[0] || null, alive: () => !disposed, replace, invalidate, parentTable: () => {
      const item=entry();
      return item?.pairedParent || item?.crmTable || null;
    },
  };
  return api;

  // Leave decisions stay inside the Focus record and share one pending decision.
  function inlineChoice(item, message, choices) {
    if (item.leaveChoice) return item.leaveChoice.promise;
    let finish;
    const promise = new Promise(resolve => { finish = resolve; });
    const previousFocus = document.activeElement;
    const hostItem = item.recordEl.hidden ? entry() : item;
    const guarded = new Set([item.recordEl, hostItem?.recordEl].filter(Boolean));
    const inertStates = [];
    for (const recordEl of guarded) for (const child of recordEl.children) {
      inertStates.push([child, child.inert]); child.inert = true;
    }
    const panel = elt('section', 'rw-leave-choice');
    panel.setAttribute('role', 'group'); panel.setAttribute('aria-label', 'Unsaved work');
    panel.append(elt('p', '', message));
    const error = elt('p', 'ferr'); error.hidden = true; panel.append(error);
    const settle = value => {
      if (item.leaveChoice?.panel !== panel) return;
      item.leaveChoice = null; panel.remove();
      for (const [child, wasInert] of inertStates) child.inert = wasInert;
      if (previousFocus?.isConnected && !previousFocus.closest?.('[hidden], [inert]')) previousFocus.focus?.({preventScroll: true});
      finish(value);
    };
    item.leaveChoice = {promise, panel, settle};
    for (const choice of choices) {
      const button = elt('button', 'btn-line btn-sm', choice.label); button.type = 'button';
      button.onclick = async () => {
        if (panel.dataset.busy) return;
        panel.dataset.busy = 'yes'; panel.querySelectorAll('button').forEach(b => { b.disabled = true; });
        try { const result = await choice.run(); settle(result); }
        catch (failure) { error.textContent = uiFailure(failure); error.hidden = false; delete panel.dataset.busy; panel.querySelectorAll('button').forEach(b => { b.disabled = false; }); }
      };
      panel.append(button);
    }
    hostItem?.recordEl.append(panel); panel.querySelector('button')?.focus({preventScroll: true});
    return promise;
  }
  async function confirmRecordDiscard(item) {
    if (options.entry !== 'focus' || item.record.source.type !== 'task') return rwConfirmDiscard(item);
    const choices = [{label: 'Keep editing', run: () => false}];
    if (typeof item.dashboard?.save === 'function') choices.push({label: 'Save', run: async () => {
      if (await item.dashboard.save() === false) throw new Error('The dashboard could not save. Your edits are still here.');
      return true;
    }});
    choices.push({label: 'Discard', run: () => {
      if (typeof item.dashboard?.discard === 'function') item.dashboard.discard();
      else {
        item.dashboard?.dispose?.(); item.dashboard = null; item.dashboardLoaded = false;
        item.dashboardMounting = false; item.dashboardGeneration = (item.dashboardGeneration || 0) + 1;
        mountDashboard(item);
      }
      return true;
    }});
    return inlineChoice(item, 'This record dashboard has unsaved changes.', choices);
  }
  async function beforeLeave(item, {guardDirty = true} = {}) {
    if (!item?.alive) return false;
    if (!item.leaveGuard) {
      item.leaveGuard = (async () => {
        if (item.moveDialog && !await leaveMove(item)) return false;
        if (item.dashboard?.beforeLeave && await item.dashboard.beforeLeave() === false) return false;
        return !disposed && item.alive && entry() === item;
      })();
    }
    const guard = item.leaveGuard;
    let allowed;
    try { allowed = await guard; } finally { if (item.leaveGuard === guard) item.leaveGuard = null; }
    if (!allowed || disposed || !item.alive || entry() !== item) return false;
    if (guardDirty && rwDirty(item.dashboard) && !await confirmRecordDiscard(item)) return false;
    return !disposed && item.alive && entry() === item;
  }
  async function leaveMove(item) {
    const dialog = item.moveDialog;
    if (!dialog) return true;
    const status = dialog.status?.();
    if (!status?.pending && !status?.uncertain) { dialog.close(); return true; }
    const choices = [{label: 'Keep', run: () => false}];
    if (status.uncertain) choices.push({label: 'Retry move', run: () => { dialog.retry(); return false; }});
    choices.push({label: 'Leave', run: () => { item.leaveChoice?.settle(true); dialog.close(); return true; }});
    return inlineChoice(item, status.pending
      ? 'The move is still in progress. Leaving cannot undo a move that may succeed.'
      : 'The move outcome is unknown. Leaving cannot undo a move that may have succeeded.', choices);
  }
  function entry() { return stack[stack.length - 1] || null; }
  function current() { const item = entry(); return item && item.alive ? item.record : null; }
  // A Task or a Project has a timeline.
  function timelineItem(record) {
    const source = record?.source || {};
    if (record?.scopeMissing || typeof timelineJournalMount !== 'function') return null;
    if (source.type === 'task') return {type: 'task', id: source.id, project_id: source.project_id ?? null};
    if (source.type === 'project') return {type: 'project', id: source.id, project_id: source.id};
    return null;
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
    // A Project opens on its Folder tab; a Task on its timeline, or on its own page when that is empty (mountTimeline).
    if (record?.source?.type === 'project') return 'dashboard';
    if (timelineItem(record) && !taskTypeIcon(record.task_type || record.source?.task_type)) return 'timeline';
    return options.paired || !record.can_thread ? 'dashboard' : 'chat';
  }
  // The Project page's tab is a folder; every other record keeps its type icon.
  function tabTypeIcon(record) { return (record.source?.type === 'project' && T_VIEW_ICON.files) || rwTypeIcon(record); }
  function pairedNow() { try { return chatWindow.globalChatPairedSource?.() || null; } catch (_) { return null; } }
  function onPairedThread() { for (const item of stack) paintOpenThread(item); }
  function makeEntry(record) {
    const item = {
      record, alive: true, tab: defaultTab(record), dashboardLoaded: false, dashboard: null,
      // The tab is still the one it opened on by itself: nobody has asked for one.
      tabUnchosen: true,
      scroll: 0, recordEl: null, dashHost: null, chatHost: null, chat: null,
    };
    item.recordEl = elt('article', 'rw-record');
    item.recordEl.dataset.rwType = record.source.type;
    item.recordEl.innerHTML = `<header class="rw-head">
      <button type="button" class="rw-back" aria-label="Back" hidden>← Back</button>
      <span class="rw-context" hidden>CRM /</span><span class="rw-title" role="heading" aria-level="2"></span>
      <div class="rw-tabs" role="tablist" aria-label="Record views"></div>
      <button type="button" class="rw-open-thread" aria-pressed="false" hidden>${RW_CHAT_ICON}</button>
      <button type="button" class="rw-close" aria-label="Close record"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg><span class="rw-close-label">Close</span></button>
    </header><div class="rw-body"><div class="rw-pane rw-timeline" role="tabpanel" tabindex="0" hidden><section class="agent-timeline" aria-label="Timeline"></section></div><div class="rw-pane rw-dashboard" role="tabpanel" tabindex="0" hidden></div><div class="rw-pane rw-activity" role="tabpanel" tabindex="0" hidden></div><div class="rw-pane rw-tasks" role="tabpanel" tabindex="0" hidden></div><div class="rw-pane rw-automation" role="tabpanel" tabindex="0" hidden></div><div class="rw-pane rw-chat" role="tabpanel" tabindex="0" hidden><div class="agfocus-conversation rw-conversation"></div></div></div>`;
    item.dashHost = item.recordEl.querySelector('.rw-dashboard');
    item.chatHost = item.recordEl.querySelector('.rw-chat');
    item.activityHost = item.recordEl.querySelector('.rw-activity');
    item.timelineHost = item.recordEl.querySelector('.rw-timeline');
    item.tasksHost = item.recordEl.querySelector('.rw-tasks');
    item.automationHost = item.recordEl.querySelector('.rw-automation');
    item.conversationHost = item.recordEl.querySelector('.rw-conversation');
    item.panelId = 'rw-' + (++rwPanelSequence);
    item.dashHost.id = item.panelId + '-dashboard';
    item.chatHost.id = item.panelId + '-chat';
    item.activityHost.id = item.panelId + '-activity';
    item.timelineHost.id = item.panelId + '-timeline';
    item.tasksHost.id = item.panelId + '-tasks';
    item.automationHost.id = item.panelId + '-automation';
    item.tabs = item.recordEl.querySelector('.rw-tabs');
    item.tabs.innerHTML = tabsHtml(record, item);
    typeLabelLoad(item);
    // The record title is the canonical label; Project cards never use a Focus display-name override.
    titlePaint(item);
    item.back = item.recordEl.querySelector('.rw-back');
    item.back.onclick = () => { void back(); };
    // The last line of the record's own page, below everything on it.
    item.moveRow = elt('p', 'rw-move-row');
    const move = elt('button', 'btn-line btn-sm rw-move', 'Move to project…'); move.type = 'button';
    move.onclick = () => { void moveRecord(item); };
    // A record opened from a CRM can leave that CRM here; in a narrow pane its grid has no room for the ✕.
    item.crmRemove = elt('button', 'btn-line btn-sm'); item.crmRemove.type = 'button'; item.crmRemove.hidden = true;
    item.crmRemove.onclick = () => { void removeFromCrm(item); };
    item.moveRow.append(move, item.crmRemove);
    paintMove(item);
    item.openThreadButton = item.recordEl.querySelector('.rw-open-thread');
    paintOpenThread(item);
    item.openThreadButton.onclick = async () => {
      const button = item.openThreadButton;
      if (button.disabled) return;
      button.disabled = true;
      try {
        // Pressed: the Chat area shows this thread, and the button takes it back to the main chat.
        if (button.getAttribute('aria-pressed') === 'true') await options.onPairedSource?.(null, null);
        else await openOwnThread(item);
      }
      catch (error) { say(error.message || 'This thread is unavailable.', {at: button, error: true}); }
      finally { if (item.alive) button.disabled = false; }
    };
    item.recordEl.querySelector('.rw-close').onclick = () => { void close(); };
    bindTabs(item);
    for (const [name, pane] of [['timeline', item.timelineHost], ['dashboard', item.dashHost], ['tasks', item.tasksHost], ['automation', item.automationHost], ['chat', item.chatHost], ['activity', item.activityHost]]) pane.hidden = item.tab !== name;
    item.recordEl.dataset.tab = item.tab;
    return item;
  }
  function bindTabs(item) {
    item.tabs.querySelectorAll('[data-rw-tab]').forEach(tab => {
      tab.onclick = () => selectTab(item, tab.dataset.rwTab);
      tab.onkeydown = event => tabKey(item, event);
    });
  }
  function timelineTabHtml(item) {
    return `<button type="button" class="rw-tab" role="tab" data-rw-tab="timeline" id="${item.timelineHost.id}-tab" aria-controls="${item.timelineHost.id}" aria-label="Timeline" title="Timeline">${T_VIEW_ICON.timeline || ''}</button>`;
  }
  function tabsHtml(record, item) {
    const tabs = [];
    if (timelineItem(record)) tabs.push(timelineTabHtml(item));
    tabs.push(`<button type="button" class="rw-tab" role="tab" data-rw-tab="dashboard" id="${item.dashHost.id}-tab" aria-controls="${item.dashHost.id}" aria-label="${rwEsc(rwDashboardLabel(record))}" title="${rwEsc(rwDashboardLabel(record))}">${tabTypeIcon(record)}</button>`);
    if (rwTasksProject(record)) tabs.push(`<button type="button" class="rw-tab" role="tab" data-rw-tab="tasks" id="${item.tasksHost.id}-tab" aria-controls="${item.tasksHost.id}" aria-label="Tasks" title="Tasks">${agentFilesIcon('tasks')}</button>`);
    if (rwAutomationProject(record)) tabs.push(`<button type="button" class="rw-tab" role="tab" data-rw-tab="automation" id="${item.automationHost.id}-tab" aria-controls="${item.automationHost.id}" aria-label="Automation" title="Automation">${T_VIEW_ICON.routines || ''}</button>`);
    if (record.can_thread && !options.paired) tabs.push(`<button type="button" class="rw-tab" role="tab" data-rw-tab="chat" id="${item.chatHost.id}-tab" aria-controls="${item.chatHost.id}" aria-label="Chat" title="Chat">${RW_CHAT_ICON}</button>`);
    if (record.source.type === 'task') tabs.push(`<button type="button" class="rw-tab" role="tab" data-rw-tab="activity" id="${item.activityHost.id}-tab" aria-controls="${item.activityHost.id}" aria-label="Activity" title="Activity"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><path d="M3 12a9 9 0 1 0 2.7-6.4L3 8M3 3v5h5"/><path d="M12 7v5l3 2"/></svg></button>`);
    return tabs.join('');
  }
  function paintTabs(item) {
    item.tabs.querySelectorAll('[data-rw-tab]').forEach(tab => {
      const on = tab.dataset.rwTab === item.tab;
      tab.setAttribute('aria-selected', String(on));
      tab.tabIndex = on ? 0 : -1;
      tab.classList.toggle('rw-tab-on', on);
    });
    item.dashHost.setAttribute('role', 'tabpanel');
    item.chatHost.setAttribute('role', 'tabpanel');
    const dashTab = item.tabs.querySelector('[data-rw-tab="dashboard"]');
    if (dashTab) dashTab.setAttribute('aria-controls', item.dashHost.id);
  }
  // A Task conversion changes the dashboard's subtype while its source identity and Chat
  // stay put. Update only the existing type tab's icon/label; never rebuild the chat tab.
  function paintTypeTab(item) {
    const tab = item.tabs.querySelector('[data-rw-tab="dashboard"]');
    if (!tab) return;
    tab.setAttribute('aria-label', rwTypeLabel(item.record) + ' dashboard');
    tab.title = rwTypeLabel(item.record) + ' dashboard';
    tab.innerHTML = tabTypeIcon(item.record);
    paintMove(item);
    typeLabelLoad(item);
  }
  // The label of an extension's record type comes from a list that is read when a record needs it.
  function typeLabelLoad(item) {
    if (typeof taskRecordTypesFor === 'function') taskRecordTypesFor([item.record], () => { if (item.alive) paintTypeTab(item); }, () => takePart(item, 'record_types'));
  }
  // The page under the row redraws itself; the row goes back below it each time.
  function keepMoveRow(item) {
    if (item.record?.source?.type !== 'task') return;
    const place = () => { if (item.dashboardLoaded && item.dashHost.lastElementChild !== item.moveRow) item.dashHost.append(item.moveRow); };
    place();
    if (item.moveWatch) return;
    item.moveWatch = new MutationObserver(place);
    item.moveWatch.observe(item.dashHost, {childList: true});
  }
  // Move to project belongs to a saved ordinary Task, Story or Customer; its scope is the record's own canonical project_id.
  function paintMove(item) {
    const source = item.record?.source;
    const movable = !!source && source.type === 'task' && (item.record.task_type || source.task_type) !== 'email'
      && source.project_id !== undefined && !item.record.scopeMissing && !(source.project_id == null && item.record.project);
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
      item.pairedParent = {...crm, entry_id: null}; paintMove(item);
      say(`Removed from ${crm.label || 'the CRM'}.`);
      if (item.alive && entry() === item) await back();
    } catch (error) { say(`Not removed. ${uiFailure(error)}`, {at: button, error: true}); }
    finally { button.disabled = false; }
  }
  async function moveRecord(item) {
    if (disposed || !item.alive || item.moveDialog) return;
    if (item.dashboard?.beforeLeave && await item.dashboard.beforeLeave() === false) return;
    if (disposed || !item.alive || entry() !== item) return;
    if (rwDirty(item.dashboard)) {
      if (!await confirmRecordDiscard(item)) return;
      if (disposed || !item.alive || entry() !== item || item.moveDialog || rwDirty(item.dashboard)) return;
    }
    const record = item.record, source = record.source;
    let dialog = null, panel = null, body = null, previousFocus = null, dashboardScroll = 0;
    if (options.entry === 'focus') {
      previousFocus = document.activeElement; dashboardScroll = item.dashHost.scrollTop;
      body = item.recordEl.querySelector('.rw-body');
      panel = elt('section', 'rw-move-panel');
      body.hidden = true; body.inert = true;
      body.after(panel);
    }
    dialog = taskMoveOpen({
      hostedContent: panel,
      onRequestClose: () => { void leaveMove(item); },
      onClosed: () => {
        if (item.moveDialog === dialog || !dialog) item.moveDialog = null;
        if (panel) { panel.remove(); body.hidden = false; body.inert = false; item.dashHost.scrollTop = dashboardScroll; if (item.alive) previousFocus?.focus?.({preventScroll: true}); }
        item.leaveChoice?.settle(false);
      },
      task: {id: source.id, title: record.label, task_type: record.task_type},
      sourceProjectId: source.project_id ?? null, sourceSlug: record.project || null,
      onSourceLost: () => { if (item.alive) void rwRecordUnavailable(item); },
      onSourceMoved: error => showMoved(item, error), sourceName: source.project_id == null ? 'Global' : (record.project_name || ''),
      onMoved: reference => { void replaceWithReference(item, reference); },
      onMovedElsewhere: reference => { void replaceWithReference(item, reference); },
    });
    if (!dialog) { panel?.remove(); if (body) { body.hidden = false; body.inert = false; } return; }
    item.moveDialog = dialog;
    panel?.querySelector('select')?.focus({preventScroll: true});
  }
  // The moved Task keeps its id; its new scope is a new canonical record. Replace this entry in place so Back never
  // returns to the old-scope copy.
  function replaceWithReference(item, reference) {
    const target = rwRecordFromItem({source: {type: 'task', id: reference.id, project_id: reference.project_id, project_slug: reference.project_slug,
      project_name: reference.project_name, label: reference.label, task_type: reference.task_type}});
    return target ? replace(item, target, {tab: item.tab, confirmedMove: true}) : false;
  }
  async function replace(oldItem, record, {tab = null, confirmedMove = false} = {}) {
    if (disposed || !record) return false;
    if (!confirmedMove && oldItem === entry() && !await beforeLeave(oldItem)) return false;
    const index = stack.indexOf(oldItem);
    if (index < 0 || index !== stack.length - 1) return navigate(record, {tab});
    stack.pop();
    removeEntry(oldItem);
    return pushEntry(record, tab);
  }
  // A record_moved reply names the authorized canonical destination; the owner opens it from this notice.
  function showMoved(item, error) {
    if (!item?.alive) return;
    const where = taskMoveDestination(error);
    if (!where) return;
    item.recordEl.querySelector('.rw-moved')?.remove();
    const notice = elt('p', 'rw-moved ferr');
    notice.setAttribute('role', 'alert');
    notice.append(elt('span', '', `This record moved to ${where.destination.name || 'another project'}. `));
    const open = elt('button', 'btn-line btn-sm', 'Open in new project'); open.type = 'button';
    open.onclick = async () => {
      if (!await beforeLeave(item)) return;
      if (disposed || !item.alive) return;
      void replaceWithReference(item, {id: where.task.id, project_id: where.task.project_id ?? where.destination.id,
        project_slug: where.destination.slug ?? null, project_name: where.destination.name ?? null, label: item.record.label,
        task_type: item.record.task_type});
    };
    notice.append(open);
    item.recordEl.querySelector('.rw-head').after(notice);
  }
  function titlePaint(item) {
    const title = item.record.label || 'Record';
    const el = item.recordEl.querySelector('.rw-title');
    if (el.textContent !== title) el.textContent = title;
    el.removeAttribute('title');
    const context=item.recordEl.querySelector('.rw-context');
    context.hidden=!item.pairedParent;
    if(item.pairedParent)context.textContent=`${item.pairedParent.label || 'CRM'} /`;
    if(item.pairedParent)item.recordEl.dataset.navigationContext='crm-record';
    else delete item.recordEl.dataset.navigationContext;
    item.recordEl.setAttribute('aria-label', title);
  }
  function tabKey(item, event) {
    const tabs = [...item.tabs.querySelectorAll('[data-rw-tab]')];
    const index = tabs.indexOf(event.currentTarget);
    if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) {
      event.preventDefault();
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
      tabs[next].focus({preventScroll: true});
    } else if (['Enter', ' '].includes(event.key)) {
      event.preventDefault(); tabs[index].click();
    }
  }

  // -------------------------------------------------------------- stack
  async function open(record, {tab = null, root = true} = {}) {
    if (disposed || !record) return false;
    const key = rwRecordKey(record);
    let pairedReady = false;
    if (root && stack.length) {
      const last = entry();
      if (rwRecordKey(last.record) === key) {
        if (tab) selectTab(last, tab);
        return true;
      }
      // A different Focus selection starts a fresh Chat-first root path even when that
      // record already exists deeper in the old path. Its edits are guarded by discardAny().
      if (!await discardAny()) return false;
      if (disposed) return false;
      if (options.paired) {
        if (!(await pairedSelect(record, null))) return false;
        pairedReady = true;
      }
      clearEntries();
    } else if (!root) {
      const existing = stack.find(item => rwRecordKey(item.record) === key);
      if (existing) return finishExistingNavigation(existing, tab);
    }
    return pushEntry(record, tab, null, pairedReady);
  }
  async function navigate(record, {tab = null, parentTable = null} = {}) {
    if (disposed || !record) return false;
    const leaving = entry();
    const existing = stack.find(item => rwRecordKey(item.record) === rwRecordKey(record));
    if (leaving && rwRecordKey(leaving.record) !== rwRecordKey(record) && !await beforeLeave(leaving, {guardDirty: !!existing})) return false;
    if (existing) return finishExistingNavigation(existing, tab, leaving);
    return pushEntry(record, tab, parentTable);
  }
  // Returning to an earlier record pops only the finite slice above it. Collect that slice
  // once (never loop on an unchanged stack), guard it, then recheck the stack before removal.
  async function finishExistingNavigation(existing, tab = null, guardedItem = null) {
    const index = stack.indexOf(existing);
    if (index < 0) return false;
    const above = stack.slice(index + 1);
    if (above.length && !await confirmDiscardEntries(above, guardedItem)) return false;
    if (disposed || !existing.alive) return false;
    const now = stack.indexOf(existing);
    if (now < 0) return false;
    const currentAbove = stack.slice(now + 1);
    if (currentAbove.length !== above.length || currentAbove.some((item, i) => item !== above[i])) {
      reveal();
      return false;
    }
    if (options.paired && !(await pairedSelect(existing.record, existing.pairedParent))) { reveal(); return false; }
    for (const item of currentAbove) removeEntry(item);
    stack.splice(now + 1);
    if (tab) selectTab(existing, tab, {initial: true, restore: true});
    reveal();
    return true;
  }
  async function pushEntry(record, tab, parentTable = null, pairedReady = false) {
    if (disposed) return false;
    if (stack.length >= RW_MAX_STACK) {
      const oldest = stack[0];
      if (rwDirty(oldest.dashboard)) {
        // Do not silently evict a dirty dashboard. The confirmation is non-blocking so a
        // scroll/animation loop cannot be held hostage; a real Discard/Save completes the
        // requested navigation once the owner has chosen.
        if (pendingEviction) return false;
        pendingEviction = true;
        void confirmRecordDiscard(oldest).then(chosen => {
          pendingEviction = false;
          if (!chosen || disposed || !oldest.alive) return;
          if (stack[0] !== oldest) return;
          removeEntry(stack.shift());
          if (!disposed) void pushEntry(record, tab, parentTable, pairedReady);
        });
        reveal();
        return false;
      }
      if (disposed || !oldest.alive) return false;
      if (options.paired && !pairedReady) {
        if (!(await pairedSelect(record, parentTable))) return false;
        pairedReady = true;
      }
      removeEntry(stack.shift());
    }
    if (options.paired && !pairedReady && !(await pairedSelect(record, parentTable))) return false;
    // Leaving a dashboard for another record keeps the exact scroll it was hidden at.
    captureScroll(entry());
    const item = makeEntry(record);
    item.pairedParent = parentTable;
    paintMove(item); titlePaint(item);
    stack.push(item);
    recordsHost.append(item.recordEl);
    showEntry(item, {tab});
    paintBack();
    return true;
  }
  // Prompt only for entries that would actually be removed; cancellation keeps the stack intact.
  async function confirmDiscardEntries(items, guardedItem = null) {
    for (const item of items) {
      if (!item?.alive || item === guardedItem) continue;
      if (item === entry()) { if (!await beforeLeave(item)) { reveal(); return false; } continue; }
      if (!rwDirty(item.dashboard)) continue;
      if (!await confirmRecordDiscard(item)) { reveal(); return false; }
      if (disposed || !item.alive) return false;
    }
    return true;
  }
  function reveal() {
    if (disposed) return;
    stack.forEach((item, index) => { item.recordEl.hidden = index !== stack.length - 1; });
    const item = entry();
    if (!item) return;
    item.recordEl.hidden = false;
    paintTabs(item);
    paintBack();
    restoreScroll(item);
    if (item.tab === 'dashboard') { try { item.dashboard?.onShow?.(); } catch (_) { /* its own error state */ } }
    if (!options.paired) mountChat(item);
    if (item.tab === 'chat') { showChat(item); void item.chat?.refresh?.(); }
    if (item.tab === 'activity') mountActivity(item);
    if (item.tab === 'timeline') mountTimeline(item);
    if (item.tab === 'tasks') mountTasks(item);
    if (item.tab === 'automation') mountAutomation(item);
    syncChatVisibility();
  }
  function showEntry(item, {tab = null} = {}) {
    stack.forEach(other => { other.recordEl.hidden = other !== item; });
    paintTabs(item);
    paintBack();
    if (tab) { item.tab = tab; item.tabUnchosen = false; }
    else if (item.tab === 'chat' && (!item.record.can_thread || options.paired)) item.tab = defaultTab(item.record);
    selectTab(item, item.tab, {initial: true});
  }
  function paintBack() {
    const item = entry();
    if (!item) return;
    const prior = stack.length > 1 ? stack[stack.length - 2] : null;
    item.back.hidden = !prior;
    if (prior) {
      const label=item.pairedParent ? (item.pairedParent.label || 'CRM') : (prior.record.label || 'previous record');
      item.back.textContent=item.pairedParent ? `← Back to ${label}` : '← Back';
      item.back.setAttribute('aria-label', 'Back to ' + label);
    }
  }
  // The conversation a record's thread button acts on. A report has none of its own: its thread is the
  // Task it belongs to, known once the report has loaded (an older report without one has no thread).
  function threadRecord(item) {
    if (item.report) return item.reportThread;
    return item.record?.can_thread ? item.record : null;
  }
  // The thread button shows or hides this record's thread in the Chat area, and stays pressed while it is shown there.
  function paintOpenThread(item) {
    const button = item.openThreadButton;
    if (!button) return;
    const thread = threadRecord(item), shown = pairedNow();
    button.hidden = !(options.paired && options.independentChat && thread);
    const on = !!thread && !!shown && rwSourceKey(shown) === rwSourceKey(thread.source);
    const label = on ? 'Hide thread' : 'Show thread';
    button.setAttribute('aria-pressed', String(on)); button.setAttribute('aria-label', label); button.title = label;
  }
  function openOwnThread(item) {
    const thread = threadRecord(item);
    if (!thread) return false;
    return options.onPairedSource?.(thread, item.report ? null : item.pairedParent);
  }
  function setReportThread(item, task) {
    if (!item.alive) return;
    const thread = task?.id ? rwRecordFromItem({source: {type: 'task', id: task.id, project_id: task.project_id ?? null,
      label: task.title || task.label || null}}, {can_thread: true}) : null;
    const key = thread ? rwSourceKey(thread.source) : '';
    if (item.report && item.reportKey === key) return;
    item.report = true; item.reportKey = key; item.reportThread = thread;
    // The report's own Chat tab would be a second, separate conversation.
    item.tabs?.querySelector('[data-rw-tab="chat"]')?.remove();
    if (item.tab === 'chat') selectTab(item, 'dashboard');
    paintOpenThread(item);
    // Opening a report opens its Task's thread in the Chat area beside Focus.
    if (thread && options.paired && options.independentChat) void Promise.resolve(openOwnThread(item)).catch(() => {});
  }
  function removeEntry(item) {
    if (!item || !item.alive) return;
    item.alive = false;
    item.leaveChoice?.settle(false);
    try { item.moveDialog?.close(); } catch (_) { /* a dead dialog cannot keep the stack alive */ }
    item.moveDialog = null;
    item.moveWatch?.disconnect();
    try { item.dashboard?.dispose?.(); } catch (_) { /* a dead dashboard cannot keep the stack alive */ }
    item.dashboard = null;
    try { item.chat?.dispose?.(); } catch (_) { /* idem */ }
    item.chat = null;
    item.chatMounted = false;
    try { item.activity?.dispose(); } catch (_) { /* idem */ }
    item.activity = null;
    try { item.timeline?.dispose(); } catch (_) { /* idem */ }
    item.timeline = null;
    const focusedOutside = !item.recordEl.contains(document.activeElement);
    item.recordEl.remove();
    if (!focusedOutside) entry()?.tabs.querySelector('[data-rw-tab]')?.focus({preventScroll: true});
  }
  function clearEntries() {
    for (const item of stack.splice(0)) removeEntry(item);
  }
  function captureScroll(item) {
    if (!item?.recordEl || item.recordEl.hidden) return;
    if (!item.dashHost?.hidden) item.scroll = item.dashHost?.scrollTop || 0;
    if (!item.activityHost?.hidden) item.activityScroll = item.activityHost?.scrollTop || 0;
    if (!item.timelineHost?.hidden) item.timelineScroll = item.timelineHost?.scrollTop || 0;
    if (!item.tasksHost?.hidden) item.tasksScroll = item.tasksHost?.scrollTop || 0;
    if (!item.automationHost?.hidden) item.automationScroll = item.automationHost?.scrollTop || 0;
  }
  function restoreScroll(item) {
    if (!item?.dashHost) return;
    // A hidden/detached pane can lose its scroll position; restore the retained value when shown.
    item.dashHost.scrollTop = item.scroll || 0;
    if (!item.activityHost?.hidden) item.activityHost.scrollTop = item.activityScroll || 0;
    if (!item.timelineHost?.hidden) item.timelineHost.scrollTop = item.timelineScroll || 0;
    if (!item.tasksHost?.hidden) item.tasksHost.scrollTop = item.tasksScroll || 0;
    if (!item.automationHost?.hidden) item.automationHost.scrollTop = item.automationScroll || 0;
  }
  async function back() {
    if (disposed || stack.length < 2) return false;
    const leaving = entry();
    // Back restores the prior record; leaving a dashboard with unsaved edits still asks first.
    if (!await beforeLeave(leaving)) { reveal(); return false; }
    const prior = stack[stack.length - 2];
    if (options.paired && !(await pairedSelect(prior.record, prior.pairedParent))) { reveal(); return false; }
    captureScroll(leaving);
    collapseChat(leaving);
    stack.pop();
    removeEntry(leaving);
    if (disposed) return false;
    const item = entry();
    if (!item?.alive) return false;
    item.recordEl.hidden = false;
    restoreScroll(item);
    paintBack();
    paintTabs(item);
    selectTab(item, item.tab, {initial: true, restore: true});
    try { item.dashboard?.onShow?.(); } catch (_) { /* its own error state */ }
    if (item.tab === 'chat') void item.chat?.refresh?.();
    item.tabs.querySelector('[data-rw-tab]')?.focus({preventScroll: true});
    return true;
  }
  function hasUnsaved() {
    return stack.some(item => !item.alive ? false : rwDirty(item.dashboard));
  }
  async function discardAny() {
    // More than one dashboard on the Back path can be dirty; each gets its own explicit choice.
    const currentEntry = entry();
    if (currentEntry && !await beforeLeave(currentEntry)) return false;
    const handled = new Set();
    for (;;) {
      if (disposed) return false;
      const dirty = stack.find(item => !handled.has(item) && rwDirty(item.dashboard)) || null;
      if (!dirty) return true;
      handled.add(dirty);
      if (!await confirmRecordDiscard(dirty)) { reveal(); return false; }
      if (disposed || !dirty.alive) return false;
    }
  }
  async function pairedSelect(record, parentTable) {
    if (!options.paired || options.independentChat || typeof options.onPairedSource !== 'function') return true;
    return (await options.onPairedSource(record || null, parentTable || null)) !== false;
  }
  async function invalidate(record) {
    const target=record?.source ? rwRecordKey(record) : record?.type ? rwSourceKey(record) : String(record || '');
    const item=stack.find(candidate=>rwRecordKey(candidate.record)===target);
    if(!item)return false;
    await rwRecordUnavailable(item);
    return true;
  }
  function refresh() {
    const item = entry();
    if (item?.alive) {
      item.chat?.refresh?.();
      if (item.tab === 'activity') item.activity?.refresh();
      if (item.tab === 'timeline') mountTimeline(item);
      if (item.tab === 'tasks') item.tasks?.refresh();
      if (item.tab === 'automation') item.automation?.refresh();
    }
  }
  async function close() {
    if (disposed) return;
    if (!await discardAny()) return;
    if (disposed) return;
    if (options.paired && !(await pairedSelect(null, null))) return;
    dispose();
    options.onClose?.();
  }
  function dispose() {
    if (disposed) return;
    disposed = true;
    try { chatWindow.removeEventListener?.('global-chat-paired', onPairedThread); } catch (_) { /* the parent window is gone */ }
    clearEntries();
    host.replaceChildren();
    host.classList.remove('rw');
  }

  // -------------------------------------------------------------- tabs
  function selectTab(item, tab, {initial = false, restore = false} = {}) {
    if (!item?.alive) return;
    if (tab === 'activity' && item.record.source.type !== 'task') tab = 'dashboard';
    if (tab === 'timeline' && !timelineItem(item.record)) tab = 'dashboard';
    if (tab === 'tasks' && !rwTasksProject(item.record)) tab = 'dashboard';
    if (tab === 'automation' && !rwAutomationProject(item.record)) tab = 'dashboard';
    if (tab === 'chat' && (!item.record.can_thread || options.paired)) tab = defaultTab(item.record);
    // A hidden dashboard is at scrollTop 0; never let the return toggle overwrite its saved position.
    if (!restore) captureScroll(item);
    const previous = item.tab;
    item.tab = tab;
    if (!initial) item.tabUnchosen = false;
    item.recordEl.dataset.tab = tab;
    item.dashHost.hidden = tab !== 'dashboard';
    item.chatHost.hidden = tab !== 'chat';
    item.activityHost.hidden = tab !== 'activity';
    item.timelineHost.hidden = tab !== 'timeline';
    item.tasksHost.hidden = tab !== 'tasks';
    item.automationHost.hidden = tab !== 'automation';
    const dashTab = item.tabs.querySelector('[data-rw-tab="dashboard"]');
    if (dashTab) dashTab.setAttribute('aria-selected', String(tab === 'dashboard'));
    paintTabs(item);
    if (tab === 'dashboard') {
      if (!item.dashboardLoaded) mountDashboard(item);
      else if (!initial && item.dashboard?.onShow) { try { item.dashboard.onShow(); } catch (_) { /* keeps its own state */ } }
      restoreScroll(item);
    }
    if (tab === 'chat') {
      mountChat(item);
      showChat(item);
    } else if (previous === 'chat' || item.chat) collapseChat(item);
    if (tab === 'activity') { mountActivity(item); restoreScroll(item); }
    if (tab === 'timeline') { mountTimeline(item); restoreScroll(item); }
    if (tab === 'tasks') { mountTasks(item); restoreScroll(item); }
    if (tab === 'automation') { mountAutomation(item); restoreScroll(item); }
    syncChatVisibility();
  }
  function showChat(item) {
    item.chat?.expand?.();
    const input = item.conversationHost?.querySelector('.conversation-inline-compose textarea, .gchat-composer textarea');
    if (input && item.chatWasFocused) input.focus({preventScroll: true});
  }
  function collapseChat(item) {
    item.chat?.collapse?.();
  }

  // The Tasks pane of a Project: the Work view limited to this project. A row opens its Task through the reader's own navigation,
  // like a related record on a dashboard (Back returns to the Project).
  function mountTasks(item) {
    const project = item?.alive ? rwTasksProject(item.record) : null;
    if (!project) return;
    if (item.tasks) { item.tasks.refresh(); return; }
    item.tasks = agentWorkMount(null, {host: item.tasksHost, scope: project.slug, project,
      open: record => api.navigate(record)});
  }
  // The Automation pane of a Project: the Automation section of the Project inventory (routines, reminders and the like).
  function mountAutomation(item) {
    const project = item?.alive ? rwAutomationProject(item.record) : null;
    if (!project) return;
    if (item.automation) { void item.automation.refresh(); return; }
    item.automation = rwProjectInventory(item.automationHost, project, ['automation'], {navigate: record => api.navigate(record), label: 'automations'});
  }
  // The timeline pane: the item's journal (js/timeline-panel.js), read again each time the pane is shown.
  function mountTimeline(item) {
    const target = item?.alive ? timelineItem(item.record) : null;
    if (!target) return;
    item.timeline ||= timelineJournalMount(item.timelineHost.querySelector('.agent-timeline'), {
      read: async args => (!args.cursor && await takePart(item, 'timeline')) || coreData(await post('/root/operations/timeline_view', {scope: 'global', item: target, history: true, limit: 50, ...args})),
      // A Project's Actions and Signoffs join the journal as dated rows; a row opens like the old Project sections did.
      ...(target.type === 'project' ? {extra: () => rwProjectTimelineRows(target.id), open: row => { const record = row?.item && rwRecordFromProjectItem(row.item, {id: target.id}); if (record) void api.navigate(record); }} : {}),
    });
    // A Task that opened here by itself and has nothing on its timeline shows its own page instead, unless a tab was picked meanwhile.
    void Promise.resolve(item.timeline.refresh()).then(() => {
      const empty = item.timelineHost.querySelector('.agent-timeline-empty');
      if (item.alive && item.tabUnchosen && item.tab === 'timeline' && entry() === item && empty && !empty.hidden) selectTab(item, 'dashboard');
      item.tabUnchosen = false;
      if (target.type === 'task' && item.alive && item.tab === 'timeline' && item.timelineHost.querySelector('[data-entry-id]') && typeof uiSpeed !== 'undefined') uiSpeed.ready('task');
    });
  }

  function mountActivity(item) {
    if (!item?.alive || item.record.source.type !== 'task') return;
    if (item.activity) { void item.activity.refresh(); return; }
    const record = item.record;
    item.activity = taskActivityMount(item.activityHost, {id: record.source.id}, record.project || null, {
      revalidate: async () => {
        if (record.scopeMissing) throw Object.assign(new Error('Project unavailable'), {code: 'forbidden'});
        if (record.project_id) {
          const result = coreData(await post('/root/operations/project_item_get', {scope: 'global', project_id: record.project_id,
            item: {type: 'task', id: record.source.id, project_id: record.source.project_id ?? null}}));
          if (!result.item) throw Object.assign(new Error('Record unavailable'), {code: 'not_found'});
        }
      },
      openReference: ref => rwOpenChatReference(item, ref),
      onUnavailable: () => { void rwRecordUnavailable(item); },
      onMoved: error => showMoved(item, error),
    });
  }

  // -------------------------------------------------------------- dashboard mount
  function mountDashboard(item) {
    if (!item?.alive || item.dashboardLoaded || item.dashboardMounting) return;
    item.dashboardMounting = true;
    const attempt = (item.dashboardGeneration = (item.dashboardGeneration || 0) + 1);
    const host = item.dashHost;
    host.innerHTML = '<p class="muted rw-status" role="status">Loading…</p>';
    const alive = () => item.alive && attempt === item.dashboardGeneration && host.isConnected && item.dashHost === host;
    const workspace = api;
    const record = item.record;
    // A subtype adoption carries the exact canonical Task response into the replacement
    // dashboard; it must not depend on a second read that another writer could have changed.
    const prefetchedTask = item.prefetchedTask || null;
    item.prefetchedTask = null;
    const navigate = (target, navigationOptions = {}) => {
      if (!target) return;
      void workspace.navigate(target, navigationOptions);
    };
    const revalidateProject = async () => {
      if (!record.project_id) return true;
      try {
        const check = await coreData(await post('/root/operations/project_item_get', {scope: 'global', project_id: record.project_id,
          item: {type: record.source.type, id: record.source.id, project_id: record.source.project_id ?? null}}));
        if (!alive()) return false;
        if (!check.item) throw Object.assign(new Error('This record is no longer in this Project.'), {code: 'not_found'});
        return true;
      } catch (failure) {
        if (!alive()) return false;
        if (accessLost(failure) || sourceGone(failure)) { void rwRecordUnavailable(item); return false; }
        return true;
      }
    };
    const moved = failure => showMoved(item, failure);
    const changed = message => {
      if (!alive()) return;
      if (item.dashboard?.changed) { item.dashboard.changed(message); return; }
      let notice = item.dashHost.querySelector('.rw-changed');
      if (!notice) {
        notice = elt('p', 'rw-changed ferr'); notice.setAttribute('role', 'alert');
        item.dashHost.prepend(notice);
      }
      notice.textContent = message;
    };
    // The first canonical Task read is the subtype authority even when the opening descriptor
    // omitted or carried a stale task_type. Normalize the entry's header metadata in place;
    // the dashboard mount already uses the same fresh task, so never remount just to relabel.
    // `force`: the record type list or the record type changed, so the type tab's label is worked out again.
    const normalizeTaskType = (fresh, {force = false} = {}) => {
      if (!alive() || !fresh) return;
      const nextType = String(fresh.task_type || 'task'), nextRecord = fresh.record_type ?? null;
      const currentType = String(item.record.task_type || 'task');
      if (!force && nextType === currentType && String(item.record.source?.task_type || 'task') === nextType
        && (item.record.record_type ?? null) === nextRecord) return;
      item.record = {...item.record, task_type: nextType, record_type: nextRecord,
        revision: fresh.revision ?? item.record.revision,
        state: fresh.status ?? item.record.state,
        label: fresh.title || item.record.label};
      titlePaint(item);
      paintTypeTab(item);
    };
    // A successful canonical write/reload may change the Task subtype. Replace only this
    // dashboard in place, preserving the entry, source scope, Chat/draft, selected tab and
    // stack. The caller has already verified the canonical response and, for a dirty
    // entry, either refused adoption or explicitly forced a reload.
    const adoptTaskType = (fresh, {force = false} = {}) => {
      if (!alive() || !fresh) return false;
      const nextType = String(fresh.task_type || 'task');
      if (nextType === (item.record.task_type || 'task')) return false;
      if (nextType === 'email') return false; // historical email keeps its existing read-only route
      if (!force && rwDirty(item.dashboard)) {
        changed('This task changed type elsewhere. Save or discard your edits to reload.');
        return false;
      }
      const previousScroll = item.dashHost.scrollTop;
      const previousDashboard = item.dashboard;
      item.record = {...item.record, task_type: nextType, record_type: fresh.record_type ?? null,
        revision: fresh.revision ?? item.record.revision,
        state: fresh.status ?? item.record.state,
        label: fresh.title || item.record.label};
      item.dashboardLoaded = false;
      item.dashboardMounting = false;
      item.scroll = previousScroll;
      item.prefetchedTask = fresh;
      try { previousDashboard?.dispose?.(); } catch (_) { /* one replacement only */ }
      item.dashboard = null;
      item.dashHost.replaceChildren();
      titlePaint(item);
      paintTypeTab(item);
      mountDashboard(item);
      return true;
    };
    (async () => {
      try {
        const dashboard = await rwDashboardMount(host, record, {
          alive, navigate, workspace, entry: item, options,
          markCrmTable(table) { if (alive()) item.crmTable={type:'table',id:table.id,project_id:table.project_id ?? null,label:table.label || table.title || item.record.label || 'CRM'}; },
          unavailable: () => rwRecordUnavailable(item), revalidateProject,
          report: task => setReportThread(item, task), take: name => takePart(item, name),
          adoptTaskType, normalizeTaskType, changed, moved, prefetchedTask,
          // The Project's real name and the task's own source title can differ from the card label.
          title(next) {
            if (!alive() || !next) return;
            if (next.label && next.label !== item.record.label) {
              item.record.label = next.label;
              titlePaint(item);
            }
          },
        });
        if (!alive()) { try { dashboard?.dispose?.(); } catch (_) { /* late */ } return; }
        item.dashboard = dashboard || {};
        item.dashboardLoaded = true;
        if (item.record.source.type === 'task' && typeof uiSpeed !== 'undefined') uiSpeed.ready('task');
        keepMoveRow(item);
        if (item.scroll) host.scrollTop = item.scroll;
      } catch (failure) {
        if (!alive()) return;
        if (accessLost(failure) || sourceGone(failure)) {
          void rwRecordUnavailable(item);
          return;
        }
        if (failure?.code === 'record_moved' && taskMoveDestination(failure)) {
          host.replaceChildren();
          showMoved(item, failure);
          item.dashboardLoaded = false;
          return;
        }
        host.replaceChildren();
        host.append(stateBlock('failed', uiFailure(failure, {load: true}), {run: () => {
          if (!item.alive) return;
          host.replaceChildren(); item.dashboardLoaded = false; mountDashboard(item);
        }}));
        item.dashboardLoaded = false;
      } finally {
        if (attempt === item.dashboardGeneration) item.dashboardMounting = false;
      }
    })();
  }

  // -------------------------------------------------------------- chat mount
  function mountChat(item) {
    if (!item?.alive || !item.record.can_thread || item.chatMounted) return;
    item.chatMounted = true;
    const record = item.record;
    const source = {...record.source};
    const binding = {type: source.type, id: source.id, project: record.project || null, revision: record.revision || null};
    const privateSource = {type: source.type, id: source.id, ...(source.project_id != null ? {project_id: source.project_id} : {})};
    const host = item.conversationHost;
    item.chat = conversationMount(host, binding, {
      inlineComposer: true, related: true,
      // The related-work header may name the record already open here; it is a presentation field, not a read.
      sourceTitle: record.label,
      // Focus is a Global projection; the canonical source names the owning Project.
      privateGlobal: true, privateSource,
      isVisible: () => item.alive && item.tab === 'chat' && !item.chatHost.hidden && !document.hidden
        && options.visible?.() !== false && item.recordEl.isConnected && !item.recordEl.hidden,
      openReference: ref => rwOpenChatReference(item, ref),
      onRead: () => options.onRead?.(source),
      onUnread: () => options.onUnread?.(source),
      onSent: () => options.onSent?.(source),
      onUnavailable: () => {
        if (!item.alive) return;
        void rwRecordUnavailable(item);
      },
      onMoved: error => showMoved(item, error),
    });
    // A record thread has one composer: its own pane. No second Comment toggle is drawn.
    host.querySelector('.conversation-toggle')?.remove();
    host.addEventListener('focusin', () => { item.chatWasFocused = true; });
  }
  function syncChatVisibility() {
    const item = entry();
    if (!item) return;
    if (item.tab !== 'chat') collapseChat(item);
    else if (!item.chatHost.hidden) showChat(item);
  }
  async function rwRecordUnavailable(item) {
    // Authorization is entry-wide, not pane-wide. A denial reached through a hidden Chat or a
    // retained dashboard invalidates the whole retained entry: no stale text, no Back replay.
    if (!item?.alive) return;
    const index = stack.indexOf(item);
    if (index < 0) return;
    const wasTop = index === stack.length - 1;
    if (wasTop && options.paired) {
      const prior=stack[index-1] || null;
      await pairedSelect(prior?.record || null,prior?.pairedParent || null);
    }
    if (item.record) {
      item.record.project_item_prefetched = null;
      item.record.url = null;
      item.record.opening_target = null;
      item.record.summary = null;
    }
    stack.splice(index, 1);
    removeEntry(item);
    // Drop every cached source view so a stale detached body cannot be read or resurrected.
    try { item.dashHost?.replaceChildren(); } catch (_) {}
    try { item.conversationHost?.replaceChildren(); } catch (_) {}
    item.activityHost?.replaceChildren();
    item.timelineHost?.replaceChildren();
    try { item.tasks?.dispose(); } catch (_) { /* idem */ }
    item.tasks = null;
    item.tasksHost?.replaceChildren();
    try { item.automation?.dispose(); } catch (_) { /* idem */ }
    item.automation = null;
    item.automationHost?.replaceChildren();
    item.record = null;
    if (!stack.length) { dispose(); options.onClose?.(); return; }
    if (wasTop) reveal();
    else paintBack();
  }
  async function rwOpenChatReference(item, ref) {
    if (!ref) return;
    if (ref.resource_type === 'email_conversations' || ref.type === 'email') {
      const target = rwRecordFromItem({source: {type: 'email', id: ref.id, project_id: ref.project_id ?? null, project_slug: ref.project_slug, label: ref.label}}, {can_thread: false});
      if (target) void navigate(target);
      return;
    }
    // A typed chat reference may name a Focus Reference. Its Chat availability comes from
    // the authorized current Focus DTO (the conversation binding), not from the type name.
    let dto = null, canThread = ref.can_thread;
    if (ref.type === 'reference') {
      try {
        const data = await coreData(await post('/root/operations/focus_get', {scope: 'global', item_id: ref.id}));
        if (!item.alive) return;
        dto = data.item || null;
        if (dto) canThread = !!(dto.conversation && (dto.conversation.type || dto.conversation.id));
      } catch (failure) {
        if (!item.alive) return;
        if (accessLost(failure) || sourceGone(failure)) return false;
      }
    }
    const source = ref.type === 'reference' && dto
      ? {type: 'reference', id: ref.id, project_id: dto.conversation?.project_id ?? dto.source?.project_id ?? ref.project_id ?? null}
      : {type: ref.type, id: ref.id, project_id: ref.project_id ?? null, project_slug: ref.project_slug, project_name: ref.project_name, label: ref.label, state: ref.state, resource_type: ref.resource_type};
    const target = dto && ref.type === 'reference'
      ? rwRecordFromItem({...dto, source: dto.resolved_source || dto.source || source, conversation: dto.conversation}, {can_thread: canThread})
      : rwRecordFromItem({source}, {can_thread: canThread ?? (ref.type === 'task' || ref.type === 'signoff' || ref.type === 'project')});
    if (!target) return false;
    void navigate(target);
  }
}
// ---------------------------------------------------------------- dashboards
async function rwDashboardMount(host, record, ctx) {
  host.replaceChildren();
  host.classList.add('rw-dashboard-panel');
  if (record.scopeMissing)
    throw new Error('This record’s Project scope is unavailable.');
  // Every Project inventory entry is authorized through the same read model before any
  // dashboard-specific read. A row opened from a stale inventory page cannot bypass it.
  if (record.project_id && !record.project_item_prefetched) {
    const authorized = await coreData(await post('/root/operations/project_item_get', {scope: 'global', project_id: record.project_id,
      item: {type: record.source.type, id: record.source.id, project_id: record.source.project_id ?? null}}));
    if (!ctx.alive()) return null;
    if (!authorized.item) throw new Error('This record is no longer in this Project.');
    record.project_item_prefetched = authorized;
  }
  const source = record.source;
  const path = !record.project ? '/root' : `/project/${encodeURIComponent(record.project)}`;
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

// A Task's chronological activity (discussion, linked work, CRM membership developments and agent-recorded email or
// messages) sits below its editor. It loads only when opened; the editor, its drafts and the private Chat tab are untouched.
function rwWithActivity(host, record, ctx, controller) {
  if (!controller || typeof crmActivityMount !== 'function') return controller;
  const section = elt('details', 'rw-activity-section');
  section.append(elt('summary', '', 'Related history'));
  const body = elt('div', 'rw-activity-body');
  section.append(body);
  let activity = null;
  section.addEventListener('toggle', () => {
    if (section.open && !activity) activity = crmActivityMount(body, {project: record.project || null, task: {id: record.source.id},
      navigate: ref => { const target = rwRecordFromItem({source: ref}); return target ? ctx.navigate(target) : null; }});
  });
  host.append(section);
  // An editor that repaints its host must not drop the activity section.
  const observer = new MutationObserver(() => { if (!section.isConnected && host.isConnected) host.append(section); });
  observer.observe(host, {childList: true});
  return new Proxy(controller, {
    get(target, key) {
      if (key === 'dispose') return () => { observer.disconnect(); activity?.dispose(); target.dispose?.(); };
      if (key === 'hasUnsaved') return () => rwDirty(target) || !!activity?.dirty();
      const value = Reflect.get(target, key);
      return typeof value === 'function' ? value.bind(target) : value;
    },
  });
}
// ---------------------------------------------------------------- Task
async function rwTaskDashboard(host, record, ctx, call) {
  host.classList.add('record-panel');
  const data = ctx.prefetchedTask ? {task: ctx.prefetchedTask} : await ctx.take?.('task') || await call('tasks_get', {task_id: record.source.id});
  if (!ctx.alive()) return null;
  const task = data.task;
  if (!task) throw new Error('Task is no longer available.');
  // A related item may arrive with only its identifier; the authoritative Task title fills the header.
  if (task.title && (!record.label || record.label === 'Record' || record.label === record.source.id)) ctx.title?.({label: task.title});
  const type = task.task_type || 'task';
  let outcomes = null, page = null;
  // The incoming descriptor is presentation only; this authorized read supplies the subtype
  // used by both the body and the type tab before the dashboard finishes mounting.
  ctx.normalizeTaskType?.(task);
  // A retained Task dashboard rechecks its authoritative source on every reveal. A denial
  // invalidates the whole entry; a transient failure keeps the current content and edits.
  const revalidateTask = async () => {
    if (!(await ctx.revalidateProject?.() ?? true)) return false;
    try {
      const fresh = await call('tasks_get', {task_id: record.source.id});
      if (!ctx.alive()) return false;
      if (!fresh.task) throw Object.assign(new Error('Task is no longer available.'), {code: 'not_found'});
      const freshType = fresh.task.task_type || 'task';
      if (freshType !== type) {
        // An external subtype change is adopted only for a clean entry. A dirty editor keeps
        // its original type/base/revision and gets a visible changed-record notice; the owner
        // can save, discard, or explicitly Reload.
        if (rwDirty(ctx.entry?.dashboard)) {
          ctx.changed?.('This task changed type elsewhere. Save or discard your edits to reload.');
          return false;
        }
        if (await ctx.adoptTaskType?.(fresh.task)) return false;
        ctx.changed?.('This task changed type elsewhere. Reload to read the latest version.');
        return false;
      }
      outcomes?.sync(fresh.task);
      page?.refresh?.(fresh.task);
      return true;
    } catch (failure) {
      if (!ctx.alive()) return false;
      if (accessLost(failure) || sourceGone(failure)) { await ctx.unavailable?.(); return false; }
      if (failure?.code === 'record_moved') { ctx.moved?.(failure); return false; }
      return true;
    }
  };
  if (TASK_SPECIAL_TYPES.includes(type) && typeof RECORD_RENDERERS === 'object' && RECORD_RENDERERS[type]) {
    const local = {task, ...task};
    let controller = null;
    const dashboard = RECORD_RENDERERS[type](host, {
      task: local, project: record.project || null,
      current: () => ctx.alive() && host.isConnected,
      apply(fresh) { Object.assign(local, fresh); Object.assign(task, fresh); },
      // The record type is shown and edited here; the tab label follows it.
      typeEditor: true,
      typeShown: () => ctx.normalizeTaskType?.(local, {force: true}),
      openTask: link => { void ctx.navigate(rwRecordFromItem({source: {type: 'task', id: link.task_id, project_id: link.project_id ?? null, project_slug: link.project_slug, label: link.label || link.title}}, {project: link.project_slug})); },
      // Associated Signoffs/Actions open on the same stack; Back returns to this Story/record dashboard.
      openRelated: other => {
        // Explicit null means Global and is preserved; an omitted scope inherits the Task's scope.
        const project_id = Object.hasOwn(other, 'project_id') ? other.project_id : (record.source.project_id ?? null);
        const target = rwRecordFromItem({source: {type: other.type, id: other.id, project_id,
          project_slug: other.project_slug ?? null, project_name: other.project_name, label: other.label || other.title,
          resource_type: other.resource_type, revision: other.revision, state: other.state}});
        return target ? ctx.navigate(target) : null;
      },
      beforeNavigate: () => {},
      navigate: link => ctx.navigate(link),
    });
    controller = dashboard;
    if (typeof taskOutcomesMount === 'function') {
      const section = document.createElement('section'); section.setAttribute('aria-label', 'Required outcomes');
      host.append(section);
      outcomes = taskOutcomesMount(section, record.project || null, task);
    }
    const onShow = controller?.onShow;
    return {...controller,
      async onShow() { if (!await revalidateTask()) return; if (onShow) await onShow.call(controller); },
      dispose() { outcomes?.dispose(); controller?.dispose?.(); },
    };
  }
  const navigate = target => ctx.navigate(rwRecordFromItem({source: {
    type: target.type, id: target.id, project_id: target.project_id ?? null, project_slug: target.project_slug ?? null,
    project_name: target.project_name, label: target.label, resource_type: target.resource_type, state: target.state,
    task_type: target.task_type}}, {project: null}));
  const relatedMount = (relatedHost, fresh) => rwTaskRelatedMount(relatedHost, record, fresh, ctx);
  if (record.source.project_id == null && typeof globalTasksMount === 'function') {
    const token = globalTasksMount(host, {initialTaskId: task.id, initialTask: task, takeAssignees: () => ctx.take?.('assignees'), embedded: true, onNavigate: navigate,
      renderRelated: relatedMount,
      onCanonical: async (fresh, {reload = false, changes = null} = {}) => {
        const nextType = fresh.task_type || 'task';
        if (nextType === (record.task_type || type)) return false;
        const requested = changes?.task_type;
        if (!reload && requested !== nextType && token?.dirty?.()) {
          token.changed?.('This task changed type elsewhere. Save or discard your edits to reload.');
          return true;
        }
        if (await ctx.adoptTaskType?.(fresh, {force: reload || requested === nextType})) return true;
        token.changed?.('This task changed type elsewhere. Reload to read the latest version.');
        return true;
      }});
    page = token;
    return {dirty: () => !!token?.dirty?.(), hasUnsaved: () => !!token?.dirty?.(), onShow: revalidateTask,
      beforeLeave: () => token?.beforeLeave?.() ?? true,
      changed(message) { token?.changed?.(message); },
      dispose() { token?.dispose?.(); host.replaceChildren(); }};
  }
  // The page updates itself in place after a save, so one controller lives as long as the page does.
  let live = null;
  const adapter = {
    get el() { return live?.el || null; },
    dirty: () => !!live?.dirty?.(),
    hasUnsaved: () => !!live?.dirty?.(),
    close: () => live?.close?.(),
    onShow: revalidateTask,
    changed(message) { if (live?.changed) live.changed(message); else ctx.changed?.(message); },
    dispose() { live?.close?.(); host.replaceChildren(); },
  };
  const onCanonical = async (fresh, {reload = false, body = null} = {}) => {
    const nextType = fresh.task_type || 'task';
    if (nextType === (record.task_type || type)) return false;
    const requested = body?.set?.task_type || body?.changes?.task_type;
    // The owner's own successful type save is already canonical; adopt it even though the
    // old type editor still reports the just-saved change as dirty. Any other external type
    // change must not erase unresolved local fields.
    if (!reload && requested !== nextType && rwDirty(adapter)) {
      adapter.changed('This task changed type elsewhere. Save or discard your edits to reload.');
      return true;
    }
    if (await ctx.adoptTaskType?.(fresh, {force: reload || requested === nextType})) return true;
    adapter.changed('This task changed type elsewhere. Reload to read the latest version.');
    return true;
  };
  page = live = tDetail(task, {host, navigate, relatedMount, onMount: next => { page = live = next; }, onCanonical});
  return adapter;
}

// The Task dashboard and global-task editor share one direct related-record reader. It never opens
// the legacy Related-context modal: every row is the same in-pane workspace navigation.
function rwTaskRelatedMount(host, record, task, ctx) {
  let generation = 0;
  const path = !record.project ? '/root' : `/project/${encodeURIComponent(record.project)}`;
  const call = async (operation, args) => coreData(await post(`${path}/operations/${operation}`, args));
  async function load() {
    const own = ++generation;
    host.innerHTML = '<span class="muted">Loading related records…</span>';
    try {
      const data = await ctx.take?.('related') || await call('relationships_list', {item: {type: 'task', id: task.id}, direction: 'both', include_archived: false, limit: 50});
      if (own !== generation || !host.isConnected || !ctx.alive()) return;
      host.replaceChildren();
      const seen = new Set();
      for (const edge of data.items || []) {
        const other = edge.source?.type === 'task' && edge.source?.id === task.id ? edge.target_item : edge.source_item;
        if (!other || !other.id || other.type === 'agent') continue;
        const key = `${other.type}:${other.project_id ?? 'global'}:${other.id}`;
        if (seen.has(key)) continue;
        seen.add(key);
        const row = elt('div', 'rw-related-row');
        const open = elt('button', 'rw-related-open');
        open.type = 'button';
        open.innerHTML = `${rwTypeIcon({source: {type: other.type}, resource_type: other.resource_type, task_type: other.task_type})}<span>${esc(rwTypeLabel({source: {type: other.type}, resource_type: other.resource_type, task_type: other.task_type}))}</span> ${esc(other.label || other.title || other.id)}`;
        open.onclick = () => {
          const target = rwRecordFromItem({source: {type: other.type, id: other.id, project_id: other.project_id ?? null,
            project_slug: other.project_slug ?? null, project_name: other.project_name, label: other.label || other.title,
            resource_type: other.resource_type, revision: other.revision, state: other.state, task_type: other.task_type}},
            {project: null});
          if (target) void ctx.navigate(target);
        };
        row.append(open);
        host.append(row);
      }
      if (!host.children.length) host.innerHTML = '<p class="muted">No related records.</p>';
    } catch (error) {
      if (own !== generation || !host.isConnected) return;
      host.replaceChildren(stateBlock('failed', uiFailure(error, {load: true}), {run: () => { void load(); }}));
    }
  }
  void load();
  return {refresh: load, dispose() { generation++; }};
}

// ---------------------------------------------------------------- Signoff
function rwSignoffDashboard(host, record, ctx) {
  host.classList.add('record-panel', 'rw-signoff-panel', 'sg-focus');
  const slug = record.project || null;
  const view = sgCreateView({
    active: () => ctx.alive() && host.isConnected,
    body: () => host,
    focusLayout: true,
    workspace: () => slug || 'scope:global',
    global: record.source.project_id == null,
    category: record.category,
    item: () => ({id: record.source.id, projectId: record.source.project_id ?? null}),
    dropOnDenied: true,
    onUnavailable: () => { void ctx.unavailable?.(); },
    // A report's conversation is its Task's thread, not one of its own.
    onSelectedItem: s => { if (typeof sgIsAcknowledge === 'function' && sgIsAcknowledge(s)) ctx.report?.(s.report_task || null); },
  });
  queueMicrotask(() => { if (ctx.alive() && host.isConnected) view.paint(); });
  return {dirty: () => view.hasUnsaved(), hasUnsaved: () => view.hasUnsaved(), save: () => view.save(),
    onShow: async () => { if (!(await ctx.revalidateProject?.() ?? true)) return; await view.refresh(); },
    dispose() { view.dispose(); host.replaceChildren(); }};
}

// ---------------------------------------------------------------- Action
// One Action reader for Activity and the record pane. It reuses the existing row content
// (text, category, occurred time, attribution, details, refs) and the existing revision
// and discussion controller; this module does not define a second Action rendering.
function rwActionContent(host, action, call = null) {
  if (typeof acActionReader !== 'function') throw new Error('The Action reader is unavailable.');
  const op = call ? (name, body) => call(name, body) : null;
  return acActionReader(host, action, op ? {op} : {});
}
async function rwActionDashboard(host, record, ctx, call) {
  host.classList.add('record-panel');
  const data = await call('actions_get', {action_id: record.source.id});
  if (!ctx.alive()) return null;
  const action = data.action;
  if (!action) throw new Error('Action is no longer available.');
  let reader = rwActionContent(host, action, call);
  return {dirty: () => false, onShow: async () => {
    try {
      const next = await call('actions_get', {action_id: record.source.id});
      if (!ctx.alive()) return;
      if (!next.action) throw Object.assign(new Error('Action is no longer available.'), {code: 'not_found'});
      reader?.dispose?.();
      reader = rwActionContent(host, next.action, call);
    } catch (failure) {
      if (!ctx.alive()) return;
      if (accessLost(failure) || sourceGone(failure)) { await ctx.unavailable?.(); return; }
      // A transient failure keeps the last authorized read.
    }
  }, dispose() { reader?.dispose?.(); host.replaceChildren(); }};
}

// ---------------------------------------------------------------- reminder / routine / job readers
function rwFormatTime(value) {
  if (!value) return '—';
  if (typeof rtTime === 'function') return rtTime(value);
  try { return new Intl.DateTimeFormat('en-US', {weekday: 'short', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false}).format(new Date(value)); }
  catch (_) { return String(value); }
}
// The shared reminder detail (js/reminders.js): the same view and controls as the owner strip, read with schedules_get; the
// only controls are Later and Done (no edit, no cancel: the owner asks Ordubashy). A result without an id/revision stays
// read-only there; without that module this falls back to the plain text/time/state view.
function rwReminderReader(host, record, item, reminder) {
  const box = elt('section', 'rw-reader rw-reminder');
  box.append(elt('h3', '', 'Reminder'));
  host.append(box);
  if (typeof remindersDetailMount === 'function') {
    const view = remindersDetailMount(box, {text: item.label || record.label, ...reminder}, {project: record.project || null});
    return {dirty: () => false, hasUnsaved: () => false, onShow: () => view.refresh(), dispose() { view.dispose(); host.replaceChildren(); }};
  }
  box.append(elt('p', 'rw-reminder-text', reminder.text || item.label || record.label || 'Reminder'));
  const fields = [['Scheduled for', rwFormatTime(reminder.at)], ['State', reminder.state || '—']];
  if (reminder.revision != null) fields.push(['Revision', String(reminder.revision)]);
  box.append(elt('p', 'muted rw-reminder-meta', fields.map(([label, value]) => `${label}: ${value}`).join(' · ')));
  return {dirty: () => false, hasUnsaved: () => false, dispose() { host.replaceChildren(); }};
}
// A routine is the Project automation item; its runs are read from the existing scoped routine history,
// independently paged. A structured run job can be opened through jobs_get, never enumerated here.
function rwRoutineReader(host, record, ctx, routine) {
  let disposed = false, loading = false, cursor = null, generation = 0;
  const routineId = routine.id || record.source.id;
  const base = record.project ? `/project/${encodeURIComponent(record.project)}` : '/root';
  const scopeArgs = record.project ? {} : {scope: 'global'};
  const shell = elt('section', 'rw-reader rw-routine');
  shell.innerHTML = `<h3></h3><dl class="rw-routine-meta"></dl><div class="rw-routine-history"><h4>Run history</h4>
    <div class="rw-run-list"></div><p class="muted rw-run-empty">Loading runs…</p>
    <div class="rw-run-actions"><button type="button" class="btn-line btn-sm" data-routine-more hidden>More runs</button><button type="button" class="btn-line btn-sm" data-routine-retry hidden>Try again</button></div>
    <p class="ferr" role="alert" data-routine-error hidden></p></div>`;
  host.append(shell);
  shell.querySelector('h3').textContent = routine.name || record.label || 'Routine';
  const meta = shell.querySelector('.rw-routine-meta');
  const lines = [];
  if (routine.status) lines.push(['Status', routine.status]);
  if (routine.next) lines.push(['Next scheduled', rwFormatTime(routine.next)]);
  if (routine.program) lines.push(['Program', routine.program]);
  if (routine.target) lines.push(['Target', {root: 'Global', 'each-project': 'Each project', project: 'This project'}[routine.target] || routine.target]);
  if (routine.unavailable_reason) lines.push(['Scheduling', routine.unavailable_reason]);
  if (routine.why) lines.push(['About', routine.why]);
  for (const [label, value] of lines) {
    const dt = elt('dt', '', label); const dd = elt('dd', '', String(value));
    meta.append(dt, dd);
  }
  meta.hidden = !lines.length;
  const list = shell.querySelector('.rw-run-list'), more = shell.querySelector('[data-routine-more]');
  const retry = shell.querySelector('[data-routine-retry]');
  const empty = shell.querySelector('.rw-run-empty'), error = shell.querySelector('[data-routine-error]');
  const stateLabel = state => ({queued: 'Queued', running: 'Running', succeeded: 'Succeeded', failed: 'Failed', cancelled: 'Cancelled'}[state] || state || 'Unknown');
  function runRow(run) {
    const row = elt('div', 'rw-run-row');
    const state = elt('span', 'rw-run-state ' + (run.state === 'failed' ? 'bad' : ''), stateLabel(run.state));
    const time = elt('time', 'rw-run-time', rwFormatTime(run.started_at || run.created_at || run.start));
    if (run.started_at || run.created_at || run.start) time.dateTime = run.started_at || run.created_at || run.start;
    row.append(state, time);
    if (run.trigger) row.append(elt('span', 'rw-run-trigger', run.trigger));
    const jobId = run.job_id || run.result_json?.job_id;
    if (jobId) {
      const button = elt('button', 'btn-sm rw-run-job', 'View job');
      button.type = 'button';
      button.setAttribute('aria-label', 'View job ' + jobId);
      button.onclick = () => void ctx.navigate(rwRecordFromItem({source: {type: 'job', id: jobId, project_id: routine.project_id ?? record.source.project_id ?? null,
        project_slug: record.project, project_name: record.project_name, label: 'Job'}}, {project: record.project}));
      row.append(button);
    }
    return row;
  }
  async function load(append = false) {
    if (disposed || loading) return;
    loading = true; const own = ++generation;
    if (!append) { cursor = null; list.replaceChildren(); }
    more.disabled = true; retry.hidden = true; error.hidden = true;
    if (!append) { empty.hidden = false; empty.textContent = 'Loading runs…'; }
    try {
      const data = coreData(await post(`${base}/operations/schedules_history`, {...scopeArgs, schedule_id: routineId, runs: true, limit: 25,
        ...(append && cursor ? {cursor} : {})}));
      if (disposed || own !== generation || !ctx.alive()) return;
      for (const run of data.runs || []) list.append(runRow(run));
      cursor = data.next_cursor || null;
      more.hidden = !cursor;
      empty.textContent = 'No runs yet.';
      empty.hidden = !!list.children.length;
    } catch (failure) {
      if (disposed || own !== generation || !ctx.alive()) return;
      error.textContent = uiFailure(failure, {load: true});
      error.hidden = false;
      more.hidden = true;
      retry.hidden = false;
      empty.hidden = true;
    } finally {
      if (own !== generation) return;
      loading = false; more.disabled = false; more.textContent = 'More runs';
    }
  }
  more.onclick = () => {
    if (loading) return;
    more.textContent = 'Loading…';
    void load(true);
  };
  retry.onclick = () => { if (!loading) void load(false); };
  void load();
  return {dirty: () => false, hasUnsaved: () => false, dispose() { disposed = true; generation++; host.replaceChildren(); }};
}
// A job is reached only from a structured routine run; this is its canonical scoped read, not a jobs browser.
async function rwJobDashboard(host, record, ctx) {
  host.classList.add('record-panel');
  const path = record.project ? `/project/${encodeURIComponent(record.project)}` : '/root';
  const data = coreData(await post(`${path}/operations/jobs_get`, {job_id: record.source.id, ...(!record.project ? {scope: 'global'} : {})}));
  if (!ctx.alive()) return null;
  const job = data.job;
  if (!job) throw new Error('This job is no longer available.');
  const box = elt('section', 'rw-reader rw-job');
  box.append(elt('h3', '', 'Job'));
  const lines = [['Kind', job.kind], ['State', job.state], ['Updated', job.updated_at && rwFormatTime(job.updated_at)], ['Attempts', job.attempts]]
    .filter(([, value]) => value != null && value !== '');
  const meta = elt('dl', 'rw-routine-meta');
  for (const [label, value] of lines) meta.append(elt('dt', '', label), elt('dd', '', String(value)));
  box.append(meta);
  const code = job.error_json?.code;
  if (code) box.append(elt('p', 'ferr', 'Error: ' + code));
  if (data.details_available === false) box.append(elt('p', 'muted', 'Full output is only available to the initiating agent and the owner.'));
  host.append(box);
  return {dirty: () => false, hasUnsaved: () => false, dispose() { host.replaceChildren(); }};
}

// ---------------------------------------------------------------- reference / inventory readers
async function rwReferenceDashboard(host, record, ctx, call) {
  host.classList.add('record-panel');
  // A Project inventory record is authorized and read through project_item_get before any content is shown.
  let item = {}, content = {}, authorized = false;
  let revalidate = null;
  if (record.project_id) {
    const data = record.project_item_prefetched || await coreData(await post('/root/operations/project_item_get', {scope: 'global', project_id: record.project_id,
      item: {type: record.source.type, id: record.source.id, project_id: record.source.project_id ?? null}}));
    if (!ctx.alive()) return null;
    item = data.item || {}; content = data.record || {}; authorized = true;
    const nextLabel = item.label || content.label;
    if (nextLabel && nextLabel !== record.label) {
      // title() compares against the entry's current label; call it before mutating the descriptor.
      ctx.title?.({label: nextLabel});
      if (record.label !== nextLabel) record.label = nextLabel;
    }
    // true = the child/revealed reader may continue; false = this entry was invalidated or
    // its host is gone. A transient failure keeps the last authorized reader, so its nested
    // onShow still runs; an authorization denial removes the whole entry.
    revalidate = async () => {
      try {
        const check = await coreData(await post('/root/operations/project_item_get', {scope: 'global', project_id: record.project_id,
          item: {type: record.source.type, id: record.source.id, project_id: record.source.project_id ?? null}}));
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
  // A Focus Reference is resolved from the authorized Focus item when the cached DTO has no target.
  if (record.source.type === 'reference' && !record.url && !record.opening_target?.url) {
    const focused = await coreData(await post('/root/operations/focus_get', {scope: 'global', item_id: record.source.id}));
    if (!ctx.alive()) return null;
    const target = focused.item?.reference?.target || focused.item?.opening_target;
    if (target?.url) record.url = target.url;
    else if (focused.item?.reference?.title) record.summary = 'This Reference has no openable target.';
  }
  // A routine opened outside a Project's inventory (a row of the Work tab) is read in its own scope as the schedule it is.
  if (record.source.type === 'routine' && !record.project_id) {
    const {schedule} = await call('schedules_get', {schedule_id: record.source.id, ...(record.project ? {} : {scope: 'global'})});
    if (!ctx.alive()) return null;
    if (!schedule?.routine) throw new Error('This routine is no longer available.');
    return rwRoutineReader(host, record, ctx, {...schedule.routine, next: schedule.routine.next_at});
  }
  // Ordinary (non-Project) documents, Context entities and people use the same authorized readers,
  // mounted in this pane instead of a modal. Project inventory records were authorized above.
  if (!record.project_id && ['document', 'documents', 'material', 'topic', 'person', 'entity', 'context_entities'].includes(record.source.type)
    || !record.project_id && ['documents', 'context_entities'].includes(record.resource_type)) {
    const refCtx = {...ctx, project: record.project || null, current: () => ctx.alive()};
    const reader = await recordOpenContext(refCtx, {type: ['documents', 'context_entities'].includes(record.source.type) ? (record.source.type === 'documents' ? 'document' : 'entity') : record.source.type,
      id: record.source.id, label: record.label, resource_type: record.resource_type}, {host, alive: () => ctx.alive(), onUnavailable: () => { void ctx.unavailable?.(); }});
    return reader || {dirty: () => false, dispose() { host.replaceChildren(); }};
  }
  // Project inventory envelopes: these are the per-family records, never a flat preview blob.
  if (content.action) {
    const actionReader = rwActionContent(host, content.action, call);
    return {dirty: () => false, onShow: revalidate, dispose() { actionReader?.dispose?.(); host.replaceChildren(); }};
  }
  if (content.document || content.note) {
    const doc = content.document || content.note;
    // recordOpenDocument consumes the exact typed source, not the workspace descriptor,
    // and can start from the authorized top-level envelope already returned by
    // project_item_get. Its own complete/next_cursor, id, offset/hash and scope checks are
    // preserved; only the paged projection wrapper and heading live here.
    const sourceRef = {id: record.source.id, type: record.source.type, label: record.label,
      resource_type: record.resource_type};
    const wrapper = elt('section', 'rw-reader rw-document');
    wrapper.append(elt('h3', '', doc.title || item.label || record.label || 'Document'));
    const mount = elt('div', 'rw-document-mount');
    wrapper.append(mount);
    host.append(wrapper);
    const initial = content.document ? {document: doc, complete: content.complete, next_cursor: content.next_cursor}
      : {note: doc, complete: true};
    if (content.document && doc.next_cursor && content.next_cursor == null) initial.next_cursor = doc.next_cursor;
    if (content.document && doc.complete != null && content.complete == null) initial.complete = doc.complete;
    const reader = await recordOpenDocument({...ctx, project: record.project || null, current: () => ctx.alive()}, sourceRef,
      {label: record.label, ...doc}, {host: mount, alive: () => ctx.alive(), initial,
        onUnavailable: () => { void ctx.unavailable?.(); }});
    return {dirty: () => false, hasUnsaved: () => false,
      async onShow() { if (revalidate && !await revalidate()) return; await reader?.onShow?.(); },
      dispose() { reader?.dispose?.(); wrapper.remove(); host.replaceChildren(); }};
  }
  if (content.table) {
    const box = elt('section', 'rw-reader rw-table-reader');
    box.append(elt('h3', '', content.table.title || item.label || record.label || 'Table'));
    host.append(box);
    const controller = await rwTableBody(box, record, ctx, call);
    return {...rwForwardEdits(controller), onShow: async () => { if (!await revalidate()) return; await controller?.onShow?.(); },
      dispose() { controller?.dispose?.(); host.replaceChildren(); }};
  }
  if (content.asset || content.entity || content.person) {
    const nested = content.asset || content.entity || content.person;
    const box = elt('section', 'rw-reader');
    box.append(elt('h3', '', nested.label || nested.title || item.label || 'Context'));
    const body = nested.body || nested.summary || nested.about || nested.text;
    if (body) box.append(elt('div', 'work-source', String(body)));
    const lines = [];
    for (const [label, key] of [['Kind', 'kind'], ['Role', 'role'], ['Organisation', 'org'], ['Email', 'email'], ['Phone', 'phone'], ['Revision', 'revision']]) {
      const value = nested[key];
      if (value != null && value !== '') lines.push(`${label}: ${value}`);
    }
    if (lines.length) box.append(elt('p', 'muted', lines.join(' · ')));
    if (/^https?:\/\//.test(nested.url || '')) {
      const link = elt('a', '', 'Open link'); link.href = nested.url; link.target = '_blank'; link.rel = 'noopener noreferrer'; box.append(link);
    }
    if (!body && !lines.length) box.append(elt('p', 'muted', 'No further detail is recorded.'));
    host.append(box);
    return {dirty: () => false, onShow: revalidate, dispose() { host.replaceChildren(); }};
  }
  if (content.email || record.resource_type === 'email_conversations') {
    host.classList.add('record-panel');
    historicalEmailMount(host);
    return {dirty: () => false, dispose() { host.replaceChildren(); }};
  }
  const target = record.opening_target;
  const url = record.url || item.url || content.url || (target && target.type === 'url' ? target.url : null);
  if (url) {
    const safe = rwSafeUrl(url);
    if (!safe) throw new Error('This reference URL is unavailable.');
    host.innerHTML = `<iframe class="agfocus-reference-frame" aria-label="${rwEsc(record.label || 'Reference')}" src="${rwEsc(safe)}" referrerpolicy="no-referrer" sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-downloads" allow="clipboard-read; clipboard-write; fullscreen"></iframe><p class="muted agfocus-reference-help">If this site prevents embedding, <a href="${rwEsc(safe)}" target="_blank" rel="noopener noreferrer">open it in a new tab</a>.</p>`;
    return {dirty: () => false, hasUnsaved: () => false, dispose() { host.replaceChildren(); }};
  }
  if ((record.resource_type || item.resource_type) === 'data_tables') {
    const box = elt('section', 'rw-reader rw-table-reader');
    box.append(elt('h3', '', item.label || record.label || 'Table'));
    host.append(box);
    const controller = await rwTableBody(box, record, ctx, call);
    return {...rwForwardEdits(controller), onShow: async () => { if (await revalidate?.()) await controller?.onShow?.(); },
      dispose() { controller?.dispose?.(); host.replaceChildren(); }};
  }
  if (authorized) {
    if (content.reminder) { const reader = rwReminderReader(host, record, item, content.reminder); if (revalidate) reader.onShow = revalidate; return reader; }
    if (content.routine) { const reader = rwRoutineReader(host, record, ctx, content.routine); if (revalidate) reader.onShow = revalidate; return reader; }
    const box = elt('section', 'rw-reader');
    box.append(elt('h3', '', item.label || record.label || 'Record'));
    const summary = content.summary || content.overview || content.body || item.summary || '';
    if (summary) box.append(elt('div', 'work-source', String(summary)));
    const lines = [];
    for (const [label, key] of [['Scope', 'project_name'], ['State', 'state'], ['Type', 'task_type'], ['Kind', 'kind'], ['Revision', 'revision']]) {
      const value = content[key] ?? item[key];
      if (value != null && value !== '') lines.push(`${label}: ${value}`);
    }
    if (lines.length) box.append(elt('p', 'muted', lines.join(' · ')));
    if (!summary && !lines.length) box.append(elt('p', 'muted', 'No preview available.'));
    host.append(box);
    return {dirty: () => false, hasUnsaved: () => false, onShow: revalidate, dispose() { host.replaceChildren(); }};
  }
  const box = elt('section', 'rw-reader');
  box.append(elt('p', 'work-source', record.summary || 'No preview available.'));
  host.append(box);
  return {dirty: () => false, hasUnsaved: () => false, dispose() { host.replaceChildren(); }};
}
function rwSafeUrl(value) {
  try {
    if (!value || /\s/.test(value)) return null;
    const url = new URL(value);
    return ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password ? url.href : null;
  } catch (_) { return null; }
}

// A wrapper around a Table body must report and settle the body's own unsaved CRM edits, never hardcode "clean".
function rwForwardEdits(controller) {
  return {dirty: () => !!controller && rwDirty(controller), hasUnsaved: () => !!controller && rwDirty(controller),
    ...(typeof controller?.save === 'function' ? {save: () => controller.save()} : {}),
    ...(typeof controller?.discard === 'function' ? {discard: () => controller.discard()} : {})};
}

// A table in the pane: a CRM is its own grid (js/tables-crm.js); any other table is read here, with search, sort and Export CSV.
async function rwTableBody(host, record, ctx, call) {
  const id = record.source.id;
  const tableData = await call('tables_get', {table_id: id, ...(record.project ? {} : {scope: 'global'})});
  if (!ctx.alive()) return null;
  let table = tableData.table;
  if (!table) throw new Error('This table is no longer available.');
  if(table.title)ctx.title?.({label:table.title});
  const title = elt('h4', '', table.title || record.label || 'Table');
  const description = table.description ? elt('p', 'muted', table.description) : null;
  const project = record.project || null;
  const tableProjectId=Object.hasOwn(table,'project_id') ? table.project_id
    : (project ? (state.projects || []).find(candidate=>candidate.slug===project)?.id : null);
  const canonicalScope=ref=>{
    const named=ref?.project_slug ? (state.projects || []).find(candidate=>candidate.slug===ref.project_slug) : null;
    const hasId=Object.hasOwn(ref || {},'project_id');
    const projectId=hasId ? ref.project_id : named?.id ?? (ref?.project_slug ? ref.project_slug : tableProjectId);
    const projectRow=projectId == null ? null : (state.projects || []).find(candidate=>candidate.id===projectId
      || candidate.project_id===projectId || candidate.slug===projectId);
    const mismatch=hasId && projectId != null && named && projectRow && named.id!==projectRow.id;
    return {projectId:projectId ?? null,projectSlug:projectId == null ? null : (mismatch ? null : (projectRow?.slug || (projectId===tableProjectId ? project : null))),invalid:!!mismatch};
  };
  const parentCrm={type:'table',id:table.id,project_id:tableProjectId,label:table.title || record.label || 'CRM'};
  // The Table team thread is the shared discussion; the private Chat tab stays its own conversation.
  const teamHost = elt('section', 'rw-table-team');
  const teamNavigate = ref => {
    const scope=canonicalScope(ref);
    if(scope.invalid)return null;
    const target=rwRecordFromItem({source:{...ref,project_id:scope.projectId,project_slug:scope.projectSlug}});
    return target ? ctx.navigate(target,{parentTable:crmIsCrm(table)?parentCrm:null}) : null;
  };
  const crmReady = typeof crmThreadMount === 'function' && typeof crmTableMount === 'function';
  if (crmReady && crmIsCrm(table)) {
    ctx.markCrmTable?.({...parentCrm});
    const crmHost = elt('div', 'crm-host');
    host.append(crmHost);
    const mount = crmTableMount(crmHost, {project, table, draftKey: JSON.stringify(['rw', project, table.id]), drafts: rwCrmDrafts,
      onOpenRecord: entry => {
        const ref=entry?.record_ref;
        if(!ref?.id || entry.unavailable)return;
        const scope=canonicalScope(ref);
        if(scope.invalid)return;
        const target=rwRecordFromItem({source:{type:'task',id:ref.id,project_id:scope.projectId,project_slug:scope.projectSlug,
          label:entry.record?.title,task_type:entry.record?.task_type,state:entry.record?.status}}, {can_thread:true});
        if(target)void ctx.navigate(target,{parentTable:{...parentCrm,entry_id:entry.id}});
      },
      isActive: () => ctx.alive() && host.isConnected, onUnavailable: () => { void ctx.unavailable?.(); }});
    return {dirty: () => mount.dirty(), hasUnsaved: () => mount.dirty(), save: () => mount.save(), discard: () => mount.discard(), onShow: () => mount.refresh(),
      dispose() { mount.dispose(); host.replaceChildren(); }};
  }
  // Search and sort are the server's, over every row; the grid shows the pages read so far.
  const view = {query: '', order: '', descending: false};
  const filter = () => ({...(view.query ? {query: view.query} : {}), ...(view.order ? {order_by: view.order, descending: view.descending} : {})});
  const tools = elt('div', 'rw-table-tools');
  tools.innerHTML = searchField({placeholder: 'Search rows'});
  const search = tools.querySelector('input');
  const count = elt('span', 'rw-table-count'); count.setAttribute('role', 'status');
  const csv = elt('button', 'btn-line btn-sm', 'Export CSV'); csv.type = 'button';
  tools.append(count, csv);
  const wrap = elt('div', 'rw-table-wrap'); wrap.tabIndex = 0; wrap.setAttribute('role', 'region'); wrap.setAttribute('aria-label', table.title || 'Table');
  const grid = elt('table', 'rw-table'), head = elt('thead'), body = elt('tbody');
  grid.append(head, body); wrap.append(grid);
  const place = elt('div', 'rw-table-state');
  const more = elt('button', 'btn-line btn-sm', 'Load more'); more.type = 'button'; more.hidden = true;
  // The Project reader already prints the table title as its h3; do not repeat it.
  const alreadyTitled = [...host.children].some(child => child.tagName === 'H3');
  host.append(...(alreadyTitled ? [] : [title]), ...(description ? [description] : []), tools, wrap, place, more, teamHost);
  const team = crmReady ? crmThreadMount(teamHost, {project, table, navigate: teamNavigate}) : {dispose() {}};
  let cursor = null, rows = [], generation = 0, disposed = false, loading = false, timer = null;
  const value = raw => raw == null ? '' : typeof raw === 'object' ? JSON.stringify(raw) : String(raw);
  const paintHead = () => {
    const focused = head.contains(document.activeElement) ? document.activeElement.dataset.sort : null;
    const line = elt('tr');
    for (const column of table.columns || []) {
      const on = view.order === column.id, th = elt('th', column.type === 'number' ? 'rw-number' : ''); th.scope = 'col';
      if (on) th.setAttribute('aria-sort', view.descending ? 'descending' : 'ascending');
      // The server cannot order free-form values.
      if (column.type === 'json') th.textContent = column.name || column.id;
      else {
        const sort = elt('button', 'rw-table-sort', column.name || column.id); sort.type = 'button'; sort.dataset.sort = column.id;
        sort.title = `Sort by ${column.name || column.id}`;
        const arrow = elt('span', '', on ? (view.descending ? '↓' : '↑') : ''); arrow.setAttribute('aria-hidden', 'true');
        sort.append(arrow);
        sort.onclick = () => { view.descending = on && !view.descending; view.order = column.id; paintHead(); void loadRows(); };
        th.append(sort);
      }
      line.append(th);
    }
    head.replaceChildren(line);
    if (focused) [...head.querySelectorAll('[data-sort]')].find(button => button.dataset.sort === focused)?.focus({preventScroll: true});
  };
  const rowOf = row => {
    const tr = elt('tr');
    for (const column of table.columns || [])
      tr.append(elt('td', column.type === 'number' ? 'rw-number' : '', value(row.cells && Object.hasOwn(row.cells, column.id) ? row.cells[column.id] : null)));
    return tr;
  };
  const paintCount = () => {
    const shown = `${rows.length} ${rows.length === 1 ? 'row' : 'rows'}`;
    count.textContent = !cursor ? shown : view.query ? `${shown} shown, more match`
      : Number.isFinite(table.row_count) && table.row_count > rows.length ? `${rows.length} of ${table.row_count} rows` : `${shown} shown, more available`;
    more.hidden = !cursor;
    wrap.hidden = !rows.length;
  };
  const readTable = async () => { const fresh = (await call('tables_get', {table_id: id, ...(record.project ? {} : {scope: 'global'})})).table; if (fresh) table = fresh; };
  // One page. A table that changed since its columns were read is read again first, from the top.
  const readPage = async after => {
    const args = {table_id: id, limit: 50, ...filter(), ...(record.project ? {} : {scope: 'global'})};
    let data = null;
    try { data = await call('tables_rows_list', {...args, ...(after ? {cursor: after} : {})}); }
    catch (failure) {
      // A page mark is good for one version of the table only.
      const revision = table.revision;
      if (!after || failure.code !== 'validation_error') throw failure;
      await readTable();
      if (table.revision === revision) throw failure;
    }
    for (let again = 0; !data || (data.table_revision != null && table.revision != null && data.table_revision !== table.revision); again++) {
      if (again === 3) throw new Error('This table is being changed right now.');
      await readTable();
      data = {...await call('tables_rows_list', args), fromTop: true};
    }
    return data;
  };
  // A newer search or sort takes over from one still being read; another page waits for the one before it.
  const loadRows = async (append = false) => {
    if (disposed || !ctx.alive() || (append && loading)) return;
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
      if (!add) { paintHead(); body.replaceChildren(); wrap.scrollTop = 0; }
      body.append(...items.map(rowOf));
      place.replaceChildren(...(rows.length ? [] : [stateBlock('empty', view.query ? `No row has “${view.query}”.` : 'This table has no rows yet.')]));
      paintCount();
    } catch (failure) {
      if (!current()) return;
      if (accessLost(failure) || sourceGone(failure)) { await ctx.unavailable?.(); return; }
      // The rows already read stay on screen.
      place.replaceChildren(stateBlock('failed', uiFailure(failure, {load: true}), {run: () => { void loadRows(append); }}));
    } finally {
      if (own === generation) { loading = false; more.disabled = false; }
    }
  };
  search.oninput = () => {
    clearTimeout(timer);
    timer = setTimeout(() => { const query = search.value.trim(); if (query !== view.query) { view.query = query; void loadRows(); } }, 300);
  };
  more.onclick = () => { void loadRows(true); };
  csv.onclick = () => { void dataExportCsv(project, table, csv, filter()); };
  paintHead();
  await loadRows();
  return {dirty: () => false, hasUnsaved: () => false,
    // Shown again: the rows stay as they are, with the search and the place in them, unless the table changed.
    async onShow() {
      const revision = table.revision;
      try {
        await readTable();
        if (!ctx.alive() || disposed) return;
        if (table.revision !== revision) await loadRows();
      } catch (failure) {
        if (!disposed && ctx.alive() && (accessLost(failure) || sourceGone(failure))) await ctx.unavailable?.();
      }
    }, dispose() { disposed = true; generation++; clearTimeout(timer); team.dispose(); host.replaceChildren(); }};
}
async function rwTableDashboard(host, record, ctx, call) {
  host.classList.add('record-panel');
  const body = await rwTableBody(host, record, ctx, call);
  return body || {dirty: () => false, hasUnsaved: () => false, dispose() { host.replaceChildren(); }};
}

// ---------------------------------------------------------------- Project
// The Actions and Signoffs of a Project as timeline rows (read through project_items_list, every page, closed ones included).
async function rwProjectTimelineRows(projectId) {
  const kinds = {action: 'Action', signoff: 'Signoff'};
  const read = async section => {
    const items = [];
    let cursor = null;
    for (let page = 0; page < 20; page++) {
      const data = await rwProjectCall('project_items_list', {project_id: projectId, section, root_tasks_only: false,
        include_closed: true, include_archived: false, limit: 50, ...(cursor ? {cursor} : {})});
      items.push(...(data.items || []));
      cursor = data.next_cursor;
      if (!cursor) break;
    }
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
// A Project's inventory list: the named sections read through project_items_list and shown as ONE list, newest update first.
// The Folder tab merges Documents and Tables; the Automation tab shows the Automation section. A row opens its record through
// ``navigate``; a linked row keeps its Unlink button. ``refresh`` re-reads from the first page (a read, never an optimistic edit).
function rwProjectInventory(host, project, sections, {navigate, label = 'items'} = {}) {
  const projectId = project.id;
  const states = new Map(sections.map(section => [section, {items: [], cursor: null, loaded: false}]));
  let generation = 0, disposed = false, loading = false;
  host.innerHTML = `<div class="rw-project-list"></div><button type="button" class="btn-line btn-sm rw-project-more" data-project-more hidden>More</button><p class="muted rw-project-empty" hidden>Nothing here yet.</p><p class="ferr" role="alert" data-project-error hidden></p>`;
  const list = host.querySelector('.rw-project-list'), more = host.querySelector('[data-project-more]');
  const empty = host.querySelector('.rw-project-empty'), errorBox = host.querySelector('[data-project-error]');
  const stamp = item => { const at = Date.parse(item.updated_at || item.created_at || ''); return Number.isFinite(at) ? at : 0; };
  function rowFor(item) {
    const row = elt('div', 'rw-project-row');
    row.dataset.rwItemType = item.type;
    const open = elt('button', 'rw-project-open');
    open.type = 'button';
    const icon = elt('span', 'rw-project-icon');
    icon.innerHTML = rwTypeIcon({source: {type: item.type}, task_type: item.task_type, resource_type: item.resource_type});
    const name = elt('span', 'rw-project-label', item.label || 'Untitled');
    const scope = item.project_id == null ? 'Global' : item.project_id !== projectId ? (item.project_name || item.project_slug || 'Other Project') : '';
    const scopeEl = elt('span', 'rw-project-scope', scope);
    scopeEl.hidden = !scope;
    const status = item.state || (item.association?.owned ? 'Owned' : '');
    const stateEl = elt('span', 'rw-project-state', status);
    stateEl.hidden = !status;
    const assoc = elt('span', 'rw-project-assoc', item.association?.linked ? (item.association.owned ? 'Owned · Linked' : 'Linked') : '');
    assoc.hidden = !item.association?.linked;
    open.append(icon, name, scopeEl, stateEl, assoc);
    open.setAttribute('aria-label', [item.label, scope, item.state].filter(Boolean).join(', '));
    open.onclick = () => {
      const target = rwRecordFromProjectItem(item, project);
      if (target) void navigate?.(target);
    };
    row.append(open);
    if (item.association?.linked && item.association?.link_id) {
      const unlink = elt('button', 'btn-sm rw-project-unlink', 'Unlink');
      unlink.type = 'button';
      unlink.setAttribute('aria-label', 'Unlink ' + (item.label || 'item'));
      let key = null, pending = false;
      unlink.onclick = async () => {
        if (pending) return;
        pending = true; key ||= newRequestId(); unlink.disabled = true;
        try {
          await rwProjectCall('project_items_unlink', {project_id: projectId, link_id: item.association.link_id,
            expected_revision: item.association.link_revision}, {idempotency_key: key});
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
    const items = all.flatMap(state => state.items).map((item, order) => ({item, order}))
      .sort((a, b) => stamp(b.item) - stamp(a.item) || a.order - b.order).map(entry => entry.item);
    list.replaceChildren(...items.map(rowFor));
    empty.hidden = !errorBox.hidden || !!items.length || (!loading && !all.every(state => state.loaded));
    empty.textContent = loading && !items.length ? 'Loading…' : 'Nothing here yet.';
    more.hidden = !all.some(state => state.cursor);
    more.textContent = loading && items.length ? 'Loading more…' : 'More';
  }
  async function load(append = false) {
    const own = ++generation;
    loading = true; more.disabled = true; errorBox.hidden = true; errorBox.replaceChildren();
    paint();
    const targets = sections.filter(section => !append || states.get(section).cursor);
    try {
      const pages = await Promise.all(targets.map(section => rwProjectCall('project_items_list', {project_id: projectId, section,
        root_tasks_only: false, include_closed: false, include_archived: false, limit: 25,
        ...(append ? {cursor: states.get(section).cursor} : {})})));
      if (disposed || own !== generation) return;
      targets.forEach((section, index) => {
        const state = states.get(section), page = pages[index] || {};
        state.items = append ? [...state.items, ...(page.items || [])] : (page.items || []);
        state.cursor = page.next_cursor || null; state.loaded = true;
      });
    } catch (failure) {
      if (disposed || own !== generation) return;
      // A denied read revokes the whole inventory; a transient failure keeps the rows already authorized, with a Retry.
      const denied = accessLost(failure) || sourceGone(failure);
      for (const state of states.values()) { if (denied) Object.assign(state, {items: [], cursor: null}); state.loaded = true; }
      errorBox.replaceChildren(elt('span', '', denied ? `This project's ${label} are unavailable.` : uiFailure(failure, {load: true}) + ' '));
      const retry = elt('button', 'btn-line btn-sm', 'Try again'); retry.type = 'button';
      retry.onclick = () => { if (!disposed) void load(append && !denied); };
      errorBox.append(retry);
      errorBox.hidden = false;
    } finally {
      if (!disposed && own === generation) { loading = false; more.disabled = false; paint(); }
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
// A Project's place among Projects: the path above it and its own subprojects, each opening its Project.
function rwProjectHierarchy(shell, project, ctx) {
  const path = Array.isArray(project.path) ? project.path.slice(0, -1) : [];
  const where = shell.querySelector('.rw-project-parent');
  where.textContent = path.length ? 'Subproject of ' + path.map(item => item.name || item.slug).join(' › ') : '';
  where.hidden = !path.length;
  const box = shell.querySelector('.rw-project-subprojects'), list = box.querySelector('.rw-project-list');
  const children = Array.isArray(project.subprojects) ? project.subprojects : [];
  list.replaceChildren(...children.map(child => {
    const row = elt('div', 'rw-project-row');
    row.dataset.rwItemType = 'project';
    const open = elt('button', 'rw-project-open');
    open.type = 'button';
    const icon = elt('span', 'rw-project-icon');
    icon.innerHTML = rwTypeIcon({source: {type: 'project'}});
    open.append(icon, elt('span', 'rw-project-label', child.name || child.slug));
    open.setAttribute('aria-label', 'Subproject ' + (child.name || child.slug));
    open.onclick = () => {
      const target = rwRecordFromItem({source: {type: 'project', id: child.id, project_id: child.id, project_slug: child.slug, label: child.name}}, {can_thread: true});
      if (target) void ctx.navigate(target);
    };
    row.append(open);
    return row;
  }));
  box.hidden = !children.length;
}
async function rwProjectDashboard(host, record, ctx) {
  host.classList.add('record-panel', 'rw-project-panel');
  const projectId = record.source.id;
  const project = {id: projectId, name: record.label, summary: '', archived: false};
  const data = await rwProjectCall('project_record_get', {project_id: projectId});
  if (!ctx.alive()) return null;
  if (!data.project) throw new Error('This Project is unavailable.');
  Object.assign(project, data.project);
  // The real Project row supplies the exact name; a Focus display-name override never renames it.
  // Pass the authoritative name as a separate descriptor so the workspace sees the old/new difference.
  if (project.name && project.name !== record.label) {
    ctx.title?.({label: project.name});
    if (record.label !== project.name) record.label = project.name;
  }
  // The Folder tab: the title and description, then Documents and Tables as one list.
  const shell = elt('div', 'rw-project');
  shell.innerHTML = `<section class="rw-project-head"><h3 class="rw-project-name"></h3><span class="rw-project-archived" hidden>Archived</span><p class="rw-project-parent muted small" hidden></p><p class="rw-project-summary muted"></p></section><section class="rw-project-subprojects" aria-label="Subprojects" hidden><p class="muted small">Subprojects</p><div class="rw-project-list"></div></section><div class="rw-project-body"></div>`;
  host.append(shell);
  shell.querySelector('.rw-project-name').textContent = project.name || record.label || 'Project';
  shell.querySelector('.rw-project-summary').textContent = project.summary || '';
  shell.querySelector('.rw-project-archived').hidden = !project.archived;
  rwProjectHierarchy(shell, project, ctx);
  Object.assign(project, {id: projectId});
  ctx.title?.(record);
  const inventory = rwProjectInventory(shell.querySelector('.rw-project-body'), project, ['documents', 'tables'],
    {navigate: target => ctx.navigate(target), label: 'documents and tables'});
  let disposed = false;
  async function revalidate() {
    if (disposed) return;
    try {
      const fresh = await rwProjectCall('project_record_get', {project_id: projectId});
      if (disposed) return;
      if (!fresh.project) throw Object.assign(new Error('This Project is unavailable.'), {code: 'not_found'});
      if (fresh.project.name && fresh.project.name !== record.label) {
        ctx.title?.({label: fresh.project.name});
        if (record.label !== fresh.project.name) record.label = fresh.project.name;
      }
      shell.querySelector('.rw-project-name').textContent = fresh.project.name || record.label || 'Project';
      shell.querySelector('.rw-project-summary').textContent = fresh.project.summary || '';
      shell.querySelector('.rw-project-archived').hidden = !fresh.project.archived;
      rwProjectHierarchy(shell, fresh.project, ctx);
      await inventory.refresh();
    } catch (failure) {
      if (disposed) return;
      if (accessLost(failure) || sourceGone(failure)) { await ctx.unavailable?.(); return; }
      void inventory.refresh();
    }
  }
  return {
    dirty: () => false, hasUnsaved: () => false, onShow: revalidate,
    dispose() { disposed = true; inventory.dispose(); host.replaceChildren(); },
  };
}
