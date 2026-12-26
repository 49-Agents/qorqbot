const RECORD_MOVE_ICON = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 9V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H20a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2v-1"/><path d="M2 13h10"/><path d="m9 16 3-3-3-3"/></svg>';
// Moves a whole 'table' or project 'note' ({id, title}); `onMoved(destination, result)` follows the server's confirmation.
// Same contract as the Task move: only the preview on screen is sent, with one idempotency key per attempt.
function recordMoveOpen({kind, record, sourceSlug, sourceProjectId, onMoved = null} = {}) {
  const versions = ['versions', 'earlier version', 'earlier versions'], links = ['project_links', 'project link', 'project links'];
  const spec = {
    table: {key: 'table_ids', counts: [['rows', 'row', 'rows'], ['uploads', 'uploaded file', 'uploaded files'], ['crm_entries', 'CRM entry', 'CRM entries'],
      versions, ['comments', 'comment', 'comments'], links]},
    note: {key: 'document_ids', counts: [versions, links]},
  }[kind];
  if (!spec || !record?.id || !sourceProjectId) {
    say('Only a project’s tables and notes can be moved.', {error: true});
    return null;
  }
  let alive = true, root = null, targets = null, destination = '', preview = null, generation = 0;
  let pending = false, attempt = null, failure = '', notice = '', dialog = null;
  const operation = `${kind}s_move_to_project`;
  const request = () => ({source_project_id: sourceProjectId, destination_project_id: destination, [spec.key]: [record.id]});
  const invalid = () => Object.assign(new Error('invalid'), {code: 'invalid_response'});
  const find = name => root.querySelector(`[data-move-${name}]`);

  function paint() {
    if (!root || !alive) return;
    find('source').textContent = `Move the ${kind} “${record.title || record.id}” to another project.`;
    const select = find('destination');
    select.disabled = pending || !targets?.length;
    if (targets && select.options.length !== targets.length + 1) {
      const label = project => typeof workspaceProjectLabel === 'function' ? workspaceProjectLabel(project) : project.name;
      select.replaceChildren(new Option(targets.length ? 'Choose a project' : 'No other project is available', ''),
        ...targets.map(project => new Option(label(project), project.id)));
      select.value = destination;
    }
    const box = find('preview'), line = (className, text) => box.append(elt('p', className, text));
    box.replaceChildren();
    if (notice) line('tmove-notice', notice);
    if (destination && !preview && !failure) line('muted', 'Reading what would move…');
    if (preview) {
      const {counts, visibility, blockers} = preview;
      line('tmove-route', moveSentence(`this ${kind}`, counts, spec.counts, preview.destination?.name));
      const history = moveHistorySentence(counts?.historical_relationships);
      if (history) line('tmove-detach', history);
      if (visibility?.summary) line('tmove-visibility', visibility.summary);
      if (blockers?.length) {
        const list = elt('ul', 'tmove-blockers');
        list.setAttribute('role', 'alert');
        list.append(...blockers.map(blocker => elt('li', '', blocker.message || blocker.code)));
        line('tmove-blocked', 'This move is blocked:');
        box.append(list);
      }
    }
    Object.assign(find('error'), {hidden: !failure, textContent: failure});
    const confirm = find('confirm');
    if (!confirm) return;
    confirm.disabled = pending || preview?.can_move !== true;
    confirm.textContent = pending ? 'Moving…' : 'Move';
  }
  async function loadTargets() {
    try {
      const data = await taskMoveCall('tasks_move_targets', {source_project_id: sourceProjectId}, sourceSlug);
      if (!alive) return;
      targets = (data.projects || []).filter(project => project?.id && project.name != null);
    } catch (error) {
      if (!alive) return;
      targets = [];
      failure = uiFailure(error, {load: true});
    }
    paint();
  }
  async function loadPreview() {
    const mine = ++generation, stale = () => !alive || mine !== generation;
    preview = attempt = null;
    failure = '';
    paint();
    if (!destination) return;
    try {
      const data = await taskMoveCall(`${operation}_preview`, request(), sourceSlug);
      if (stale()) return;
      if (!data.preview?.token) throw invalid();
      preview = data.preview;
    } catch (error) {
      if (stale()) return;
      failure = uiFailure(error, {load: true});
    }
    paint();
  }
  async function submit() {
    if (pending || preview?.can_move !== true) return;
    const {token} = preview;
    if (attempt?.token !== token) attempt = {key: newRequestId(), token};
    pending = true;
    failure = notice = '';
    paint();
    try {
      const data = await taskMoveCall(operation, {...request(), preview_token: token, idempotency_key: attempt.key}, sourceSlug);
      if (!data.destination?.id) throw invalid();
      pending = false;
      try { clearEtagCache(); storeInvalidateAll(); } catch (_) { /* caches only */ }
      const open = alive;
      dialog?.close?.();
      say(`Moved to ${data.destination.name}.`);
      if (open) onMoved?.(data.destination, data);
    } catch (error) {
      pending = false;
      if (!alive) return;
      if (taskMoveUncertain(error)) {
        failure = 'Couldn’t confirm the move. Try Move again to retry safely.';
        return paint();
      }
      attempt = null;
      if (error.code === 'revision_conflict') notice = `The ${kind} changed since the preview. Review the updated preview before moving.`;
      else notice = error.code === 'move_blocked' ? 'The move is blocked. Review the updated preview.' : uiFailure(error);
      await loadPreview();
    }
  }
  return dialog = modal({title: 'Move to project', width: 520, stack: true,
    body: `<div class="tmove"><p class="tmove-source" data-move-source></p>
<label class="tmove-field">Destination project<select data-move-destination aria-label="Destination project" disabled><option value="">Loading projects…</option></select></label>
<div class="tmove-preview" data-move-preview aria-live="polite"></div><p class="ferr" role="alert" data-move-error hidden></p></div>`,
    actions: [{label: 'Cancel', onClick: close => close()}, {label: 'Move', primary: true, onClick: () => void submit()}],
    onOpen: element => {
      root = element;
      const confirm = root.querySelectorAll('.mfoot button')[1];
      confirm.dataset.moveConfirm = '';
      confirm.disabled = true;
      find('destination').onchange = event => {
        destination = event.target.value;
        notice = '';
        void loadPreview();
      };
      paint();
      void loadTargets();
    },
    onClose: () => {
      alive = false;
      generation++;
      root = null;
    }});
}
