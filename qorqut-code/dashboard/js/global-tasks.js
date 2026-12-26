// Global Tasks: the page of one inside an open record (`embedded`), the create form, and an agent's list of assigned
// ones. Same typed operations and revision checks as project Tasks. Returns the mount's controller.
function globalTasksMount(host, options = {}) {
  const {agentId = null, compact = false, initialTaskId = null, initialTask = null, takeAssignees = null, initialCreate = false, initialParentId = null, session = null,
    onCreated = null, embedded = false, onNavigate = null, renderRelated = null, onCanonical = null} = options;
  if (!host) return;
  host._globalTasks?.dispose?.();
  const token = host._globalTasks = {};
  const current = () => host.isConnected && host._globalTasks === token && !token.disposed;
  const find = selector => host.querySelector(selector);
  const all = selector => [...host.querySelectorAll(selector)];
  const routed = () => embedded && typeof onNavigate === 'function';
  const childDirty = () => !!child?.controller?.dirty();
  const rowOf = id => rows.find(item => String(item.id) === String(id));
  let assignees, rows = [], cursor = null, selected = null, parts = null, leavePrompt = null, child = null;
  let search = '', snoozeFilter = 'active', includeClosed = false, ownerFilter = 'all', rowsQuery = null;
  let busy = false, confirming = false, attempt = null;

  // The controllers the open editor mounted go together, once.
  function disposeEditor() {
    const mounted = parts;
    parts = null;
    token.related?.dispose?.();
    token.related = null;
    mounted?.typeEditor?.dispose();
    mounted?.outcomes?.dispose();
  }
  const unsubscribe = () => {
    token.stateUnsubscribe?.();
    token.stateUnsubscribe = null;
  };
  token.dispose = () => {
    token.disposed = true;
    leavePrompt?.finish(false);
    child?.dispose();
    disposeEditor();
    unsubscribe();
  };
  token.dirty = childDirty;
  token.beforeLeave = async () => child ? child.close() : true;
  token.changed = text => {
    if (!current()) return;
    message(text);
    const reload = find('[data-reload]');
    if (reload) reload.hidden = false;
  };
  const message = text => {
    const line = current() && find('[data-global-task-status]');
    if (line) line.textContent = text;
  };
  const goTask = (id, label, task = null) => {
    if (routed()) {
      return onNavigate({type: 'task', id, project_id: task?.project_id ?? null, project_slug: task?.project_slug ?? null, label: label || task?.title || id});
    }
    return taskOpenReference({id, project_id: null, label: label || task?.title, task_type: task?.task_type});
  };
  // The root route is Global context, so no scope field is sent.
  const invoke = async (name, args = {}) => {
    const result = await post(`/root/operations/${name}`, args);
    if (result?.status === 'signoff_required') throw Object.assign(new Error('Waiting for approval.'), {code: 'signoff_required'});
    return coreData(result);
  };
  const button = (classes, text, attributes = '') => `<button type="button" class="${classes}" ${attributes}>${text}</button>`;
  const choices = (values, picked, label) => values.map(v => `<option value="${v}" ${picked === v ? 'selected' : ''}>${label(v)}</option>`).join('');
  const failedBlock = (error, run) => find('.global-task-content').replaceChildren(stateBlock('failed', uiFailure(error, {load: true}), {run}));

  // An `editor` has its status line beside its own Save button.
  function shell(content, editor = false) {
    disposeEditor();
    token.dirty = childDirty;
    host.innerHTML = `<section class="global-task-space" aria-label="Global tasks">
${editor ? '' : `<p class="global-task-heading">${agentId ? 'Assigned tasks' : 'Global tasks'}</p>`}
<div class="global-task-content">${content}</div>${editor ? '' : '<p data-global-task-status role="status"></p>'}</section>`;
  }
  // Someone the assignee list no longer offers is named by the Task itself.
  const personOf = (id, task) => assignees.find(a => a.id === id) || (task?.assignees || []).find(person => person.id === id) || null;
  const personName = person => person?.display_name || person?.name || 'Unavailable person';
  const avatar = (id, task, prefix) => {
    const known = personOf(id, task);
    const actor = id === task.created_by ? known || {name: task.created_by_name, kind: task.created_by_kind} : known;
    const kind = actor?.kind === 'agent' ? 'agent' : actor?.kind === 'human' ? 'founder' : 'unknown';
    return identityAvatar(kind, personName(actor), globalAgentProfile(id) || actor || {}, prefix + personName(actor), true);
  };
  function rowHtml(task) {
    const ids = task.assignee_ids;
    const assigned = ids.slice(0, 2).map(id => avatar(id, task, 'Assigned to ')).join('');
    const extra = ids.length > 2 ? `<span class="task-assignee-more">+${ids.length - 2}</span>` : '';
    return taskRowLayout(task, {
      attributes: `data-task="${esc(task.id)}" tabindex="0" role="button" aria-label="${esc(task.title)}"`,
      leading: taskProjectLabel('Global', true),
      assigner: `<span class="task-assigner-column">${avatar(task.created_by, task, 'Created by ')}</span>`,
      trailing: `${tDue(task) || '<span class="tdl"></span>'}<span class="task-assignee-column">${assigned}${extra}</span><span class="task-chips" aria-hidden="true"></span>`,
      closed: tClosed(task),
    });
  }
  function list() {
    if (!current()) return;
    selected = null;
    const visible = rows.filter(task => includeClosed || taskStateSnapshot(null, task.id).pending != null || !tClosed(task));
    const capital = v => v[0].toUpperCase() + v.slice(1);
    const owners = [['mine', 'Mine'], ['agents', 'Agents'], ['all', 'All']].map(([v, label]) => `<button type="button" data-owner-filter="${v}" aria-pressed="${ownerFilter === v}">${label}</button>`);
    const tools = agentId ? '' : `<div class="seg global-task-filters" role="group" aria-label="Assigned to">${owners.join('')}</div>${button('btn-main btn-sm', 'New task', 'data-new')}`;
    const refresh = button(agentId ? 'agent-refresh' : 'btn-line btn-sm', agentId ? aicon('refresh-cw', 'currentColor', 14) : 'Refresh', 'data-refresh aria-label="Refresh tasks"');
    const searching = compact ? '' : `<form data-search><label>Search Global tasks<input name="search" type="search" maxlength="500" value="${esc(search)}"></label>
<label>Task visibility<select name="snooze_filter">${choices(['active', 'snoozed', 'all'], snoozeFilter, capital)}</select></label>
<label><input type="checkbox" name="closed" ${includeClosed ? 'checked' : ''}>Include closed and archived</label><button class="btn-line btn-sm">Search</button></form>`;
    const empty = rowsQuery === null ? '' : '<p>No Global tasks found.</p>';
    shell(`<div class="global-task-tools">${tools}${refresh}</div>
${searching}
<div class="personal-task-list">${visible.length ? visible.map(rowHtml).join('') : empty}</div>
${cursor ? button('btn-line btn-sm', 'Load more', 'data-more') : ''}`);
    find('[data-new]')?.addEventListener('click', () => window.taskOpenGlobalCreate());
    for (const filter of all('[data-owner-filter]')) filter.onclick = () => {
      ownerFilter = filter.dataset.ownerFilter;
      load();
    };
    find('[data-refresh]').onclick = () => load();
    find('[data-search]')?.addEventListener('submit', event => {
      event.preventDefault();
      const {elements} = event.currentTarget;
      search = elements.search.value.trim();
      includeClosed = elements.closed.checked;
      load();
    });
    find('[name="snooze_filter"]')?.addEventListener('change', event => {
      snoozeFilter = event.target.value;
      load();
    });
    for (const row of all('[data-task]')) {
      const task = rowOf(row.dataset.task), ball = row.querySelector('.ball');
      const open = () => goTask(row.dataset.task, task?.title, task);
      taskStateBind(ball, null, task);
      if (ball) ball.onclick = event => {
        event.stopPropagation();
        changeState(row.dataset.task);
      };
      row.onclick = event => {
        event.stopPropagation();
        open();
      };
      row.onkeydown = event => {
        if (event.target !== row || !['Enter', ' '].includes(event.key)) return;
        event.preventDefault();
        open();
      };
    }
    find('[data-more]')?.addEventListener('click', () => load(true));
  }
  async function changeState(id) {
    const task = rows.find(t => t.id === id);
    if (!task) return;
    const status = tNext(task.status);
    if (!status || !T_STATES.includes(status) || status === task.status) return;
    const snapshot = await taskStateSet(null, task, status);
    if (current() && snapshot?.error) message(uiFailure(snapshot.error));
  }
  const controls = disabled => { for (const el of all('input,select,button')) el.disabled = disabled; };
  async function load(more = false) {
    if (busy) return;
    busy = true;
    message('Loading…');
    const query = JSON.stringify([search, snoozeFilter, includeClosed, ownerFilter, agentId]);
    const previous = rowsQuery === query ? rows.map(task => ({...task})) : [];
    controls(true);
    try {
      const assignee = agentId || (ownerFilter === 'mine' ? assignees.find(a => a.is_owner)?.id : null);
      if (ownerFilter === 'mine' && !assignee) throw new Error('Your task identity is unavailable. Refresh to retry.');
      const agents = new Set(assignees.filter(a => a.kind === 'agent').map(a => a.id));
      let next = more ? cursor : null, data;
      // Pages the Agents filter empties are skipped.
      do {
        data = await invoke('tasks_list', {search, snooze_filter: snoozeFilter, include_closed: includeClosed, include_archived: includeClosed,
          ...(assignee ? {assignee_id: assignee} : {}), ...(next ? {cursor: next} : {}), limit: 50});
        if (!current()) return;
        if (!agentId && ownerFilter === 'agents') data.tasks = data.tasks.filter(t => t.assignee_ids.some(id => agents.has(id)));
        next = data.next_cursor;
      } while (!data.tasks.length && next);
      const found = data.tasks.map(task => taskStateObserve(null, task));
      // Keep a task that was reopened locally while a read that omits it was in flight.
      if (!more) for (const prior of previous) {
        if (found.some(task => task.id === prior.id)) continue;
        const {task, pending} = taskStateSnapshot(null, prior.id);
        if (task && (pending != null || task.revision > prior.revision || task.status !== prior.status)) found.push({...prior, ...task});
      }
      rowsQuery = query;
      rows = more ? [...rows, ...found] : found;
      cursor = data.next_cursor;
      list();
      if (typeof uiSpeed !== 'undefined') uiSpeed.ready('tasks');
    } catch (error) { message(uiFailure(error, {load: true})); }
    finally {
      busy = false;
      if (current()) controls(false);
    }
  }
  async function open(id, {adoptType = false} = {}) {
    if (busy) return;
    busy = true;
    if (selected) message('Loading task…');
    try {
      const [data, people] = await Promise.all([invoke('tasks_get', {task_id: id}), invoke('assignees_list')]);
      if (!current()) return;
      assignees = people.assignees;
      // A reload of a Task whose type changed goes to the workspace's renderer for that type.
      const retyped = adoptType && onCanonical && selected && data.task && (data.task.task_type || 'task') !== (selected.task_type || 'task');
      if (retyped && await onCanonical(data.task, {reload: true, changes: null})) return;
      edit(data.task);
    } catch (error) {
      if (!current()) return;
      if (selected) message(uiFailure(error, {load: true}));
      else failedBlock(error, () => open(id));
    } finally { busy = false; }
  }
  // "Add child task" stacks a create form over the editor, with its own session.
  function addChild(task) {
    if (child || !current()) return;
    const content = host.firstElementChild, {scrollTop} = host, editor = parts, childHost = document.createElement('div');
    const cleanups = [];
    let beforeLeave = () => true, dead = false;
    const covered = on => { content.hidden = content.inert = on; };
    covered(true);
    host.append(childHost);
    const dispose = () => {
      if (dead) return;
      dead = true;
      for (const cleanup of cleanups.splice(0)) cleanup();
      childHost.remove();
      covered(false);
      host.scrollTop = scrollTop;
      child = null;
    };
    const adapter = {
      isCurrent: () => !dead && current(),
      setBeforeLeave(fn) { beforeLeave = fn; },
      onDispose(fn) { cleanups.push(fn); },
      async close() {
        if (dead || !await beforeLeave()) return false;
        dispose();
        return true;
      },
    };
    const stillOpen = () => current() && selected === task && parts === editor;
    child = {close: () => adapter.close(), dispose, controller: null};
    child.controller = globalTasksMount(childHost, {initialCreate: true, initialParentId: task.id, session: adapter,
      onCreated: async () => {
        try {
          const data = await invoke('tasks_get', {task_id: task.id});
          if (!stillOpen()) return;
          if (!data?.task) throw new Error('Invalid task response');
          task.children = data.task.children || [];
          task.children_has_more = data.task.children_has_more;
          paintFamily(task);
        } catch (_) {
          if (stillOpen()) message('Child created. Refresh the task to update related work.');
        }
      }});
  }
  function paintFamily(task) {
    const family = find('[data-task-family]');
    if (!family || !task) return;
    const kin = [...(task.parent ? [['Parent', task.parent]] : []), ...(task.children || []).map(item => ['Child', item])];
    const chips = kin.map(([role, other]) => {
      const mark = taskShowsState(other) ? `${esc(T_LABEL[other.status] || other.status)} · ` : taskTypeIcon(other.task_type);
      return button('chip task-link-chip', `${esc(role)}: ${mark}${esc(tChipLabel(other.title))}${customerStateChip(other)}`, `data-open-task="${esc(other.id)}"`);
    });
    family.innerHTML = chips.join(' ') || '<p class="muted">No parent or child tasks.</p>';
    if (task.children_has_more) family.innerHTML += ' <span class="muted">and more</span>';
    for (const chip of family.querySelectorAll('[data-open-task]')) chip.onclick = () => goTask(chip.dataset.openTask, chip.title, task);
  }
  function edit(task) {
    if (!current()) return;
    selected = task;
    const known = task || {};
    const assigned = task?.assignee_ids || [agentId || assignees.find(a => a.is_owner)?.id].filter(Boolean);
    const gone = assigned.filter(id => !assignees.some(a => a.id === id)).map(id => ({...personOf(id, task), id, gone: true}));
    const boxes = [...assignees, ...gone].map(a => `<label><input type="checkbox" name="assignee" value="${esc(a.id)}" ${assigned.includes(a.id) ? 'checked' : ''}>${esc(personName(a))}${a.gone ? ' <small class="muted">no longer available</small>' : ''}</label>`);
    const head = embedded ? '' : `<div class="global-task-editor-heading">${button('btn-sm', '← Back', 'data-back')}<h3>New Global task</h3></div>`;
    const archived = task ? `<label><input name="archived" type="checkbox" ${task.archived ? 'checked' : ''}>Archived</label>` : '';
    const email = task?.email_conversation_id ? button('btn-line btn-sm', 'Historical email reference', 'data-task-read-email') : '';
    const sections = task ? `<section data-task-outcomes aria-label="Required outcomes" hidden></section>
<section aria-label="Related work"><h4>Linked tasks</h4><div class="task-cross-links"></div><h4>Related work</h4>${email}${button('btn-line btn-sm', 'Add child task', 'data-add-child')}<div class="global-task-related"></div><div data-task-family></div></section>` : '';
    shell(`${head}
<form data-editor><label class="global-task-wide">Title<input name="title" required maxlength="1000" value="${esc(task?.title || '')}"></label>
${taskTypeFields(known)}
<label data-task-status-field>Status<select name="status" aria-label="Status">${choices(T_STATES, task?.status || 'open', name => T_LABEL[name])}</select></label>
<label>Due date<input name="due" type="date" value="${esc(task?.due || '')}"></label>
<fieldset><legend>Assignees</legend>${boxes.join('')}</fieldset>
<div class="global-task-wide">${taskSnoozePicker(known)}</div>
<div class="global-task-wide" data-task-tags></div>
${archived}
<div class="global-task-wide global-task-save"><button class="btn-main" data-save>${task ? 'Save task' : 'Create task'}</button><p data-global-task-status role="status"></p>
${button('btn-line btn-sm', 'Send it again', 'data-retry hidden')}${button('btn-line btn-sm', 'Discard my edits and load the latest', 'data-reload hidden')}</div></form>
${sections}`, true);
    find('[data-back]')?.addEventListener('click', () => { void session?.close(); });
    const typeEditor = taskTypeMount(host, null, known);
    find('[data-task-read-email]')?.addEventListener('click', () => taskEmailOpen(task, null));
    find('[data-add-child]')?.addEventListener('click', () => addChild(task));
    const form = find('[data-editor]'), {elements} = form;
    // What the generic controls and the server last agreed on; only a difference from it is a user edit.
    const valuesFrom = value => ({title: value.title || '', due: value.due || null, assignee_ids: [...(value.assignee_ids || [])].sort(),
      archived: !!value.archived, status: value.status || 'open'});
    const checked = () => all('[name="assignee"]:checked').map(box => box.value);
    const baseline = valuesFrom(task || {assignee_ids: assigned});
    const outcomes = task && typeof taskOutcomesMount === 'function' ? taskOutcomesMount(find('[data-task-outcomes]'), null, task) : null;
    parts = {typeEditor, outcomes};
    if (task && typeof taskLinksMount === 'function') {
      taskLinksMount(find('.task-cross-links'), null, task, {open: link => routed()
        ? onNavigate({type: 'task', id: link.id || link.task_id, project_id: link.project_id ?? null, project_slug: link.project_slug ?? null,
          label: link.label || link.title || link.id || link.task_id})
        : taskLinkOpen(link)});
    }
    if (task && embedded && typeof renderRelated === 'function') {
      token.related?.dispose?.();
      token.related = renderRelated(find('.global-task-related'), task) || null;
    } else if (task) workRelatedChips(find('.global-task-related'), null, 'tasks', task.id);
    paintFamily(task);
    taskSnoozeWire(host);
    const tagPicker = tagPickerMount(find('[data-task-tags]'), {project: null, labels: task?.tags || [], label: 'Tags'});
    const tagsChanged = () => JSON.stringify(tagNormalize(tagPicker.labels() || [])) !== JSON.stringify(tagNormalize(task?.tags || []));
    const blankType = task ? null : JSON.stringify(typeEditor.values());
    token.dirty = () => {
      try {
        if (childDirty()) return true;
        if (task ? typeEditor?.dirty?.() : JSON.stringify(typeEditor.values()) !== blankType) return true;
        const now = valuesFrom({title: elements.title?.value, due: elements.due?.value, assignee_ids: checked(),
          archived: elements.archived?.checked, status: elements.status?.value});
        return JSON.stringify(now) !== JSON.stringify(baseline) || taskSnoozeChange(host, known) !== undefined || !!tagPicker && tagsChanged();
      } catch (_) { return true; }
    };
    // Only what the user changed here; panel-owned fields and a stale Archived flag are never resent.
    function changesFor(title) {
      const values = typeEditor.values(), snooze = taskSnoozeChange(host, known);
      const snoozed = snooze === undefined ? {} : {snoozed_until: snooze};
      const due = elements.due.value || null;
      if (!task) {
        const changes = {title, due, assignee_ids: checked(), tags: tagPicker.labels(), ...values,
          ...(initialParentId != null ? {parent_id: initialParentId} : {})};
        if (taskShowsState(changes)) changes.status = elements.status.value;
        return Object.assign(changes, snoozed);
      }
      const now = {title, due, assignee_ids: checked().sort(), archived: elements.archived.checked};
      const changes = {};
      for (const [key, value] of Object.entries(now)) if (JSON.stringify(value) !== JSON.stringify(baseline[key])) changes[key] = value;
      if (tagsChanged()) changes.tags = tagPicker.labels();
      Object.assign(changes, taskTypeChanges(task, values));
      const status = elements.status.value;
      if (taskShowsState({task_type: values.task_type}) && status !== baseline.status) changes.status = status;
      return Object.assign(changes, snoozed);
    }
    form.onsubmit = async event => {
      event.preventDefault();
      if (busy || attempt || confirming) return;
      const title = elements.title.value.trim();
      if (!title) return message('A title is required.');
      let changes;
      try { changes = changesFor(title); }
      catch (error) { return message(error.message); }
      if (task && !Object.keys(changes).length) return message('There are no changes to save.');
      // Leaving Customer clears its details, so that is confirmed first.
      confirming = true;
      const confirmed = await typeEditor.confirmConversion();
      confirming = false;
      if (!confirmed || !current()) return;
      // A retry repeats the same key and gets the same Task back.
      const args = task ? {task_id: task.id, changes, expected_revision: task.revision} : changes;
      attempt = {name: task ? 'tasks_update' : 'tasks_create', args: {...args, idempotency_key: newRequestId()}};
      save();
    };
    find('[data-retry]').onclick = save;
    find('[data-reload]').onclick = () => {
      attempt = null;
      if (selected) open(selected.id, {adoptType: true});
      else edit(null);
    };
  }
  // Redraws the editor without moving the view.
  function redraw(task, text) {
    const {scrollTop} = host;
    edit(task);
    host.scrollTop = scrollTop;
    if (text) message(text);
  }
  async function save() {
    if (busy || !attempt) return;
    busy = true;
    message('Saving…');
    const disable = disabled => { for (const el of all('input,select,textarea,button')) el.disabled = disabled; };
    disable(true);
    try {
      const data = await invoke(attempt.name, attempt.args);
      if (initialCreate && attempt.name === 'tasks_create') {
        const id = data?.task?.id;
        if (typeof id !== 'string' || !id.trim()) throw Object.assign(new Error('The create response was invalid.'), {code: 'invalid_response'});
      }
      const {changes} = attempt.args;
      attempt = null;
      if (!current()) return;
      const fresh = taskStateObserve(null, data.task);
      if (initialCreate && !selected && session) {
        void refreshTasks();
        busy = false;
        token.dirty = () => false;
        await session.close();
        if (onCreated) void Promise.resolve().then(() => onCreated(fresh)).catch(() => {});
        return;
      }
      // The workspace owns a change of type: a handled result has replaced this editor, or kept it on purpose.
      if (onCanonical && await onCanonical(fresh, {reload: false, changes})) return;
      redraw(fresh, 'Saved.');
    } catch (error) {
      if (!current()) return;
      const {code, httpStatus} = error;
      if (code === 'signoff_required') {
        // The change is with the owner now; the form goes back to the Task so it cannot be sent twice.
        attempt = null;
        busy = false;
        if (selected) return redraw(selected, 'Waiting for approval. This task changes once your edit is approved.');
        token.dirty = () => false;
        say('Waiting for approval. The task is created once it is approved.', {at: host});
        await session?.close();
        return;
      }
      const conflict = code === 'revision_conflict';
      const create = initialCreate && attempt?.name === 'tasks_create';
      const uncertain = ['request_timeout', 'invalid_response'].includes(code) || [408, 429].includes(httpStatus);
      const refused = create
        ? !uncertain && (['validation_error', 'forbidden', 'policy_denied', 'invalid_principal', 'not_found', 'revision_conflict'].includes(code)
          || [400, 401, 403, 404, 409, 422].includes(httpStatus))
        : !conflict && httpStatus >= 400 && httpStatus < 500;
      if (refused) {
        attempt = null;
        disable(false);
        message(uiFailure(error));
        return;
      }
      const stale = conflict && !create;
      message(stale ? 'This task was changed elsewhere after you opened it, so nothing was saved.' : 'Could not confirm that this was saved. Sending it again is safe.');
      const next = find(stale ? '[data-reload]' : '[data-retry]');
      next.hidden = next.disabled = false;
    } finally { busy = false; }
  }
  // A created-from-Focus form guards its own leaving.
  if (initialCreate && session) {
    session.onDispose(() => token.dispose());
    session.setBeforeLeave(() => {
      if (busy || confirming) {
        message('Please wait for the current save to finish.');
        return false;
      }
      if (!attempt && !token.dirty()) return true;
      if (leavePrompt) return leavePrompt.promise;
      const box = elt('div', 'global-task-leave'), content = host.firstElementChild, focused = document.activeElement;
      const keep = elt('button', 'btn-line btn-sm', 'Keep editing'), discard = elt('button', 'btn-main btn-sm', 'Discard changes');
      box.setAttribute('role', 'group');
      box.setAttribute('aria-label', 'Discard Global task');
      keep.type = discard.type = 'button';
      box.append(elt('p', '', attempt ? 'This create request may have succeeded. Discarding it cannot undo the request, and you will lose the ability to retry it.'
        : 'Discard your unsaved changes?'), keep, discard);
      if (content) content.inert = true;
      host.append(box);
      let resolve;
      const promise = new Promise(done => { resolve = done; });
      const finish = accepted => {
        if (!leavePrompt) return;
        leavePrompt = null;
        box.remove();
        if (content) content.inert = false;
        if (accepted) attempt = null;
        else if (focused?.isConnected && content?.contains(focused)) focused.focus();
        resolve(accepted);
      };
      leavePrompt = {promise, finish};
      keep.onclick = () => finish(false);
      discard.onclick = () => finish(true);
      keep.focus();
      return promise;
    });
  }
  token.stateUnsubscribe = taskStateSubscribe((scope, id, snapshot) => {
    if (!current()) return unsubscribe();
    if (scope !== null) return;
    const task = rowOf(id);
    if (!task || !snapshot?.task) return;
    Object.assign(task, snapshot.task);
    // The editor owns its draft; only a list reacts, as a status can change what it shows.
    if (find('[data-editor]')) return;
    const closed = tClosed(task);
    const row = all('[data-task]').find(el => String(el.dataset.task) === String(id));
    if (row && closed && !includeClosed && snapshot.pending == null) row.remove();
    else if (row) taskStateBind(row.querySelector('.ball'), null, task);
    else if (!closed || includeClosed) list();
  });
  shell('<p class="muted">Loading…</p>', !!initialTaskId);
  // The record reader brings the Task it has just read (`initialTask`) and may have the people too. A Task's form shows nothing
  // of the agent directory, so it does not wait for it.
  const profiles = loadGlobalAgentProfiles().catch(() => []);
  Promise.all([Promise.resolve(takeAssignees?.()).then(ready => ready || invoke('assignees_list')), initialTask ? null : profiles]).then(([people]) => {
    if (!current()) return;
    assignees = people.assignees;
    if (initialCreate) edit(null);
    else if (initialTask) edit(initialTask);
    else if (initialTaskId) open(initialTaskId);
    else {
      list();
      load();
    }
  }).catch(error => {
    if (current()) failedBlock(error, () => globalTasksMount(host, {...options, initialTask: null, takeAssignees: null}));
  });
  // A newer copy replaces a form nobody has changed; a changed one keeps its text and its Save says so.
  token.refresh = fresh => {
    if (!current() || busy || attempt || confirming || !selected || fresh?.id !== selected.id || !(fresh.revision > selected.revision) || token.dirty()) return;
    redraw(taskStateObserve(null, fresh));
  };
  return token;
}
window.taskOpenGlobalCreate = function () {
  if (typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane) return window.parent.taskOpenGlobalCreate();
  if (!window.focusExpansion?.open) {
    say('Focus is not available here.', {error: true});
    return null;
  }
  return window.focusExpansion.open({title: 'New Global task', mount(host, session) {
    globalTasksMount(host, {initialCreate: true, session});
  }});
};
