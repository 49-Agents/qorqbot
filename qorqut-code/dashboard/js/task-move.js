// "Move to project" for a saved Task, Story or Customer. The source is the record's own project_id (null is Global) and
// the destination is always the owner's choice. Only the preview on screen is sent, with one idempotency key per
// attempt: a transport failure repeats that key, anything else needs a fresh preview.
// `nouns` are [count key, one, many]; only counts above zero are named.
function moveSentence(what, counts, nouns, destination) {
  const parts = [what];
  for (const [key, one, many] of nouns) {
    const count = counts?.[key];
    if (count > 0) parts.push(`${count} ${count === 1 ? one : many}`);
  }
  const last = parts.pop();
  return `Moves ${parts.length ? `${parts.join(', ')} and ${last}` : last} to ${destination}.`;
}
const moveHistorySentence = count => count > 0 ? `${count} ${count === 1 ? 'link stays' : 'links stay'} in the current project as history.` : '';
const TASK_MOVE_COUNTS = [['comments', 'comment', 'comments'], ['private_messages', 'private message', 'private messages'],
  ['project_links', 'project link', 'project links'], ['focus_cards', 'Focus card', 'Focus cards'], ['crm_entries', 'CRM entry', 'CRM entries'],
  ['extension_receipts', 'Outreach handoff receipt', 'Outreach handoff receipts']];
const TASK_MOVE_LISTED = 50;
const taskMoveCall = async (operation, args, slug = null) => {
  const base = slug == null ? '/root' : `/project/${encodeURIComponent(slug)}`;
  return coreData(await post(`${base}/operations/${operation}`, args));
};
// Without a server code (or with a 5xx) the write may have committed.
const taskMoveUncertain = error => !error?.code || ['invalid_response', 'request_timeout'].includes(error.code) || error.httpStatus >= 500;
// Where a `record_moved` error says the record is now, or null when that is incomplete.
function taskMoveDestination(error) {
  const {destination, task} = error?.details || {};
  if (error?.code !== 'record_moved' || !destination?.id || !task?.id || task.type !== 'task') return null;
  return {destination, task: {type: 'task', id: task.id, project_id: task.project_id ?? null}};
}
// Status caches are keyed by project slug (null is Global).
const taskMoveSlug = projectId => projectId == null ? null : (state.projects || []).find(b => b.id === projectId || b.project_id === projectId)?.slug;
function taskMoveInvalidate(ids, sourceProjectId, target) {
  for (const step of [
    () => clearEtagCache(),
    () => {
      for (const slug of [taskMoveSlug(sourceProjectId), target?.slug ?? taskMoveSlug(target?.id)]) if (slug !== undefined) taskStateForget(slug, ids);
    },
    () => {
      if (typeof tGen === 'number') tGen++;
      void refreshTasks?.();
    },
    () => storeInvalidateAll(),
    () => { if (typeof _agpad !== 'undefined' && _agpad && typeof agfocusRefresh === 'function') void agfocusRefresh(_agpad); },
  ]) {
    try { step(); } catch (_) { /* each surface has its own error state */ }
  }
  document.dispatchEvent(new CustomEvent('qorqut-task-moved', {detail: {ids: [...ids], destination: target}}));
}
// `sourceProjectId` undefined refuses. `onMoved(reference, result)` runs only while the dialog is open; cache
// invalidation always runs. `hostedContent` shows the move inside a caller's element instead of a modal.
function taskMoveOpen({task, sourceProjectId, sourceName = '', onMoved = null, sourceSlug = null, onSourceLost = null, onSourceMoved = null, onMovedElsewhere = null, onClosed = null, hostedContent = null, onRequestClose = null} = {}) {
  if (!task?.id || sourceProjectId === undefined) {
    say('This record’s project is unavailable.', {error: true});
    return null;
  }
  const id = String(task.id);
  let alive = true, root = null, closeDialog = null, targets = null, targetsFailed = false, destination = '';
  let preview = null, generation = 0, loading = false, notice = '', failure = '', pending = false, attempt = null, moved = null;
  const find = name => root?.querySelector(`[data-move-${name}]`);
  const invalid = () => Object.assign(new Error('invalid'), {code: 'invalid_response'});
  const text = value => String(value ?? '');
  const note = (box, className, content) => box.append(elt('p', className, content));
  const button = (label, onclick) => Object.assign(elt('button', 'btn-line btn-sm', label), {type: 'button', onclick});
  const body = `<div class="tmove">
<p class="tmove-source" data-move-source></p>
<label class="tmove-field">Destination project<select data-move-destination aria-label="Destination project" disabled><option value="">Loading projects…</option></select></label>
<div class="tmove-preview" data-move-preview aria-live="polite"></div>
<p class="ferr" role="alert" data-move-error hidden></p></div>`;

  const referenceTo = (taskId, projectId, target) => ({type: 'task', id: taskId, project_id: projectId ?? target.id, project_slug: target.slug ?? null,
    project_name: target.name ?? null, label: task.title, task_type: task.task_type});

  function paint() {
    if (!root || !alive) return;
    const from = preview?.source?.name || sourceName || (sourceProjectId == null ? 'Global' : 'its current project');
    find('source').textContent = `Move “${text(task.title || task.id)}” from ${from}.`;
    const select = find('destination');
    select.disabled = pending || (!!hostedContent && !!attempt) || !targets?.length;
    if (targets && select.dataset.ready !== 'yes') {
      const label = project => typeof workspaceProjectLabel === 'function' ? workspaceProjectLabel(project) : project.name;
      select.replaceChildren(new Option(targets.length ? 'Choose a project…' : 'No other active projects', ''));
      for (const project of targets) select.append(new Option(label(project), project.id));
      select.dataset.ready = 'yes';
    }
    select.value = destination;
    const box = find('preview');
    box.replaceChildren();
    if (targetsFailed) {
      note(box, 'muted', 'Projects could not be loaded.');
      box.append(button('Try again', () => void loadTargets()));
    } else if (!destination) {
      note(box, 'muted', targets && !targets.length ? 'There is no other active project to move this record to.' : 'Choose a destination to see exactly what moves.');
    } else if (loading) note(box, 'muted', 'Loading preview…');
    else if (preview) paintPreview(box);
    const error = find('error');
    error.textContent = [notice, failure].filter(Boolean).join(' ');
    error.hidden = !error.textContent;
    if (moved && onMovedElsewhere) {
      const where = moved;
      error.append(' ', button('Open the record in its new project', () => {
        const reference = referenceTo(where.task.id, where.task.project_id, where.destination);
        closeDialog?.();
        onMovedElsewhere(reference);
      }));
    }
    const confirm = find('confirm');
    confirm.disabled = !(!loading && preview?.can_move === true && !preview.blockers?.length && !pending && !moved);
    confirm.textContent = pending ? 'Moving…' : 'Move';
    find('cancel').textContent = pending ? 'Close' : 'Cancel';
    if (pending) note(box, 'muted tmove-pending', hostedContent ? 'The move is in progress.' : 'Closing this dialog does not cancel the move; it stays in progress.');
    root.querySelector('.tmove').setAttribute('aria-busy', String(pending || loading));
  }
  function paintPreview(box) {
    const {counts, roots} = preview, blockers = preview.blockers || [], rows = preview.tasks || [];
    const name = text(preview.destination?.name);
    const titles = new Map(rows.map(row => [row.id, row.title]));
    const kind = (TASK_TYPE_LABELS[task.task_type || 'task'] || 'Task').toLowerCase();
    note(box, 'tmove-route', moveSentence(`this ${kind}`, {...counts, below: (counts?.tasks || 1) - 1},
      [['below', 'task below it', 'tasks below it'], ...TASK_MOVE_COUNTS], name));
    const linking = counts?.linking_tasks;
    const kept = [
      (roots || []).some(row => row.previous_parent_id != null) ? 'It leaves its parent, which stays where it is.' : '',
      linking > 0 ? `${linking} linked ${linking === 1 ? 'task keeps its link' : 'tasks keep their links'}.` : '',
      moveHistorySentence(counts?.historical_relationships),
    ].filter(Boolean).join(' ');
    if (kept) note(box, 'tmove-detach', kept);
    if (rows.length > 1 || rows.some(row => row.archived)) {
      const list = elt('ul', 'tmove-tasks');
      list.setAttribute('aria-label', 'Records that move');
      for (const row of rows.slice(0, TASK_MOVE_LISTED)) list.append(elt('li', row.archived ? 'tmove-archived' : '', `${text(row.title || row.id)}${row.archived ? ' (archived)' : ''}`));
      box.append(list);
    }
    if (rows.length > TASK_MOVE_LISTED) note(box, 'muted', `and ${rows.length - TASK_MOVE_LISTED} more`);
    note(box, 'tmove-visibility', `From then on ${name} decides who can see it. Private messages stay private.`);
    if (!blockers.length) return;
    const list = document.createElement('ul');
    list.className = 'tmove-blockers';
    list.setAttribute('role', 'alert');
    for (const blocker of blockers) {
      const title = blocker.task_id && titles.get(blocker.task_id);
      list.append(elt('li', '', `${text(blocker.message || blocker.code)}${title ? ` (${title})` : ''}`));
    }
    box.append(elt('p', 'tmove-blocked', 'This move is blocked:'), list);
  }
  // Handles the two errors that change what the dialog is about.
  function redirected(error) {
    if (accessLost(error)) {
      // A denial discloses nothing. It may concern only the destination, so the source is read again.
      preview = null;
      loading = false;
      targets = [];
      destination = '';
      failure = 'You no longer have access to move this record.';
      if (find('destination')) find('destination').dataset.ready = '';
      paint();
      void taskMoveCall('tasks_get', {task_id: id}, sourceSlug).catch(denial => {
        if (!alive) return;
        if (accessLost(denial) || sourceGone(denial)) onSourceLost?.();
        else if (denial.code === 'record_moved') onSourceMoved?.(denial);
      });
      return true;
    }
    if (error.code !== 'record_moved') return false;
    const where = taskMoveDestination(error);
    preview = null;
    loading = false;
    if (where) moved = where;
    failure = where ? `This record has moved to ${text(where.destination.name || 'another project')}.` : 'This record has moved.';
    paint();
    return true;
  }
  async function loadTargets() {
    targetsFailed = false;
    failure = '';
    paint();
    try {
      const data = await taskMoveCall('tasks_move_targets', {source_project_id: sourceProjectId});
      if (!alive) return;
      if (!Array.isArray(data.projects)) throw invalid();
      targets = data.projects.filter(project => project?.id && project.name != null);
    } catch (error) {
      if (!alive || redirected(error)) return;
      targets = null;
      targetsFailed = true;
      failure = error.code === 'result_too_large' ? 'There are too many projects to list.' : uiFailure(error, {load: true});
    }
    paint();
  }
  async function loadPreview(keepNotice = false) {
    const mine = ++generation, stale = () => !alive || mine !== generation;
    preview = attempt = null;
    failure = '';
    if (!keepNotice) notice = '';
    loading = !!destination;
    paint();
    if (!destination) return;
    try {
      const data = await taskMoveCall('tasks_move_to_project_preview', {source_project_id: sourceProjectId, destination_project_id: destination, task_ids: [id]});
      if (stale()) return;
      if (!data.preview?.token) throw invalid();
      preview = data.preview;
    } catch (error) {
      if (stale() || redirected(error)) return;
      failure = uiFailure(error, {load: true});
    }
    loading = false;
    paint();
  }
  async function submit() {
    if (pending || preview?.can_move !== true || preview.blockers?.length) return;
    const {token} = preview;
    if (attempt?.token !== token || attempt.destination !== destination) attempt = {key: newRequestId(), token, destination};
    const request = {source_project_id: sourceProjectId, destination_project_id: destination, task_ids: [id],
      preview_token: token, idempotency_key: attempt.key};
    pending = true;
    failure = notice = '';
    paint();
    try {
      const data = await taskMoveCall('tasks_move_to_project', request);
      const own = (data.moved || []).find(row => String(row.id) === id);
      if (!data.destination?.id || !own) throw invalid();
      pending = false;
      taskMoveInvalidate(data.moved.map(row => row.id), sourceProjectId, data.destination);
      const reference = referenceTo(id, own.project_id, data.destination);
      const open = alive;
      closeDialog?.();
      if (open) onMoved?.(reference, data);
    } catch (error) {
      pending = false;
      if (!alive) return;
      if (taskMoveUncertain(error)) {
        failure = 'Couldn’t confirm the move. Try Move again to retry safely.';
        return paint();
      }
      attempt = null;
      if (redirected(error)) return;
      // The chosen destination stays, the old preview never does.
      if (error.code === 'revision_conflict') notice = 'The record changed since the preview. Review the updated preview before moving.';
      else notice = error.code === 'move_blocked' ? 'The move is blocked. Review the updated preview.' : uiFailure(error);
      void loadPreview(true);
    }
  }
  function setup(element) {
    root = element;
    const foot = root.querySelectorAll('.mfoot button');
    foot[0].dataset.moveCancel = foot[1].dataset.moveConfirm = '';
    foot[1].disabled = true;
    const select = find('destination');
    select.onchange = () => {
      destination = select.value;
      moved = null;
      void loadPreview();
    };
    paint();
    void loadTargets();
  }
  function cleanup() {
    if (!alive) return;
    alive = false;
    generation++;
    root = null;
    onClosed?.();
  }
  if (!hostedContent) {
    const dialog = modal({title: 'Move to project', width: 560, stack: true, body,
      actions: [{label: 'Cancel', onClick: close => close()}, {label: 'Move', primary: true, onClick: () => void submit()}],
      onOpen: setup, onClose: cleanup});
    closeDialog = dialog.close;
    return {close: dialog.close, el: dialog.el};
  }
  hostedContent.innerHTML = `<h3>Move to project</h3>${body}<div class="mfoot"><button type="button">Cancel</button><button type="button" class="btn-main">Move</button></div>`;
  closeDialog = () => {
    cleanup();
    hostedContent.replaceChildren();
  };
  const foot = hostedContent.querySelectorAll('.mfoot button');
  foot[0].onclick = () => onRequestClose ? onRequestClose() : closeDialog();
  foot[1].onclick = () => void submit();
  setup(hostedContent);
  return {close: closeDialog, el: hostedContent, status: () => ({pending, uncertain: !!attempt && !pending}), retry: () => void submit()};
}
