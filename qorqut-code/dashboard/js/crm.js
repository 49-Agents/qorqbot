// Shared CRM pieces (a CRM Table's rows are memberships of Task records). All record text is untrusted.
const CRM_PAGE = 50;
// [Task field a column may project read-only, label, column type]
const CRM_RECORD_FIELDS = [
  ['title', 'Title', 'text'], ['task_type', 'Task type', 'text'], ['status', 'Task state', 'text'], ['overview', 'Overview', 'text'],
  ['customer_kind', 'Customer kind', 'text'], ['customer_state', 'Customer state label', 'text'],
  ['customer_profile.company', 'Company', 'text'], ['customer_profile.contact_name', 'Contact name', 'text'],
  ['customer_profile.email', 'Email', 'text'], ['customer_profile.phone', 'Phone', 'text'],
  ['customer_profile.website', 'Website', 'text'], ['customer_profile.notes', 'Profile notes', 'text'], ['tags', 'Tags', 'json'],
];
const CRM_DEFAULT_COLUMNS = [
  {id: 'record_name', name: 'Name', type: 'text', record_field: 'title'},
  {id: 'roles', name: 'Roles', type: 'json', record_field: 'tags'},
  {id: 'email', name: 'Email', type: 'text', record_field: 'customer_profile.email'},
];
const crmPath = (project, op) => project == null ? `/root/operations/${op}` : `/project/${encodeURIComponent(project)}/operations/${op}`;
async function crmCall(project, op, args = {}) {
  const result = await post(crmPath(project, op), project == null ? {scope: 'global', ...args} : args);
  if (result?.status === 'signoff_required')
    throw Object.assign(new Error('Waiting for approval. Nothing has changed yet, and what you typed is still here.'), {code: 'signoff_required'});
  return coreData(result);
}
const crmConflict = error => /conflict|stale|revision|precondition/i.test(String(error?.code || ''));
const crmIsCrm = table => table?.table_kind === 'crm';
const crmValue = value => value == null ? '' : Array.isArray(value) ? value.join(', ') : typeof value === 'object' ? JSON.stringify(value) : String(value);
const crmStageName = (table, id) => id == null ? '' : (table?.crm_config?.stages || []).find(stage => stage.id === id)?.name || id;
const crmActor = actor => !actor ? '' : typeof actor === 'string' ? actor : actor.display_name || actor.name || actor.id || '';
const crmDate = value => { try { return value ? sjDateTime(value) : ''; } catch (_) { return String(value || ''); } };
const crmButton = (label, className = 'btn-line btn-sm', text = label) => {
  const button = elt('button', className, text);
  button.type = 'button';
  button.setAttribute('aria-label', label);
  return button;
};

function crmRecordRef(entry) {
  const ref = entry?.record_ref;
  return ref?.id ? {type: 'task', id: ref.id, project_id: ref.project_id ?? null} : null;
}
function crmRecordDescriptor(ref, entry) {
  const record = entry?.record;
  return rwRecordFromItem({source: {type: 'task', id: ref.id, project_id: ref.project_id ?? null, label: record?.title,
    task_type: record?.task_type, record_type: record?.record_type ?? null, state: record?.status}}, {can_thread: true});
}
function crmOpenRecord(entry, {onClosed = null} = {}) {
  const ref = crmRecordRef(entry), record = ref && !entry.unavailable ? crmRecordDescriptor(ref, entry) : null;
  if (!record || record.scopeMissing) { say('This record is unavailable.', {error: true}); return null; }
  let workspace = null;
  const dialog = modal({title: esc(record.label || 'Record'), width: 1040, body: '<div class="crm-record-host"></div>', stack: true,
    beforeClose: async () => { await workspace?.close(); return !workspace; },   // the workspace guards unsaved work
    isDirty: () => !!workspace?.hasUnsaved?.(),
    onClose: () => { workspace?.dispose?.(); try { onClosed?.(); } catch (_) {} },
    onOpen: el => {
      const host = el.querySelector('.crm-record-host');
      workspace = recordWorkspaceMount(host, {entry: 'threads', visible: () => host.isConnected, onClose: () => dialog.close()});
      void workspace.open(record, {root: true, tab: 'dashboard'}).then(opened => { if (opened === false) say('This record is unavailable.', {at: host, error: true}); });
    }});
  return dialog;
}
const crmConfirmRemove = () => taskConfirm({title: 'Remove from this CRM?', confirmLabel: 'Remove from CRM',
  message: 'This removes the entry from this table only. The record, its history and its other tables are unchanged.'});

const _crmThreadDrafts = new Map();
function crmThreadMount(host, {project, table, navigate = null}) {
  const key = JSON.stringify(['table-team', project ?? null, table.id]);
  host.replaceChildren();
  host.classList.add('crm-thread');
  const muted = (tag, className, text) => elt(tag, `muted ${className}`.trim(), text);
  const head = elt('div', 'crm-thread-head'), follow = crmButton('Follow this table', 'btn-line btn-sm crm-follow', 'Follow');
  head.append(elt('h4', '', 'Team discussion'), follow);
  const status = muted('p', 'crm-thread-status');
  status.setAttribute('role', 'status');
  const list = elt('ol', 'crm-thread-list');
  list.setAttribute('aria-label', 'Team discussion messages');
  const older = crmButton('Older messages');
  older.hidden = true;
  const form = elt('form', 'crm-thread-compose'), field = elt('textarea', 'inp'), send = elt('button', 'btn-main btn-sm', 'Send to team');
  field.rows = 3;
  field.maxLength = 20000;
  field.setAttribute('aria-label', 'Team message');
  field.placeholder = 'Message the team about this table';
  send.type = 'submit';
  const error = elt('p', 'ferr');
  error.setAttribute('role', 'alert');
  error.hidden = true;
  const note = muted('p', '', 'Visible to everyone who can read this table. Your private conversation with Ordubashy is separate.');
  const ownerNote = muted('p', 'crm-thread-owner', 'You can read this discussion here but cannot post to it. The Chat tab is your private conversation with Ordubashy; nothing you write there is posted or forwarded to the team.');
  ownerNote.hidden = true;
  form.append(field, send);
  host.append(head, status, older, list, form, ownerNote, error, note);
  field.value = _crmThreadDrafts.get(key)?.text || '';
  let messages = [], cursor = null, following = null, alive = true, generation = 0, loading = false, attempt = null, sending = false, unavailable = false;
  const showError = text => { error.textContent = text; error.hidden = false; };
  const lost = failure => accessLost(failure) || sourceGone(failure);
  const stageName = id => crmStageName(table, id) || 'unset';
  function item(message) {
    const system = message.kind === 'system';
    const node = elt('li', `crm-thread-message${system ? ' crm-thread-system' : ''}`);
    node.dataset.messageId = message.id;
    const who = system ? 'System' : crmActor(message.author) || message.author_name || message.author_id || 'Someone';
    const body = elt('p', 'crm-thread-body');
    body.innerHTML = renderSafeLinks(message.body || '');
    node.append(elt('strong', '', who), elt('time', 'muted', ' ' + crmDate(message.created_at)), body);
    const change = message.change || message.change_json;
    if (change?.kind !== 'crm_membership') return node;
    const {record, stage, changed_fields: fields} = change;
    const changed = Array.isArray(fields) && fields.length ? ' · ' + fields.map(id => table.columns?.find(column => column.id === id)?.name || id).join(', ') : '';
    const moved = stage ? ` · stage ${stageName(stage.from)} → ${stageName(stage.to)}` : '';
    node.append(muted('p', 'crm-thread-change', `Entry ${change.operation || 'changed'}${changed}${moved}`));
    if (record?.id && navigate && !change.unavailable) {
      const open = crmButton('Open record ' + (change.record_label || record.id), 'btn-line btn-sm', 'Open record');
      open.onclick = () => navigate({type: 'task', id: record.id, project_id: record.project_id ?? null});
      node.append(open);
    }
    return node;
  }
  function paint() {
    list.replaceChildren(...messages.map(item));
    if (!messages.length) list.append(elt('li', 'muted', loading ? 'Loading discussion…' : 'No discussion yet.'));
    older.hidden = !cursor;
    // The installation owner reads here but writes privately; assumed until the session is known.
    const owner = state.session ? state.session.is_owner === true : true;
    form.hidden = owner || unavailable;
    ownerNote.hidden = !owner || unavailable;
    note.hidden = unavailable;
    follow.textContent = following ? 'Following' : 'Follow';
    follow.setAttribute('aria-pressed', String(!!following));
    follow.hidden = following == null;
  }
  async function load(more = false) {
    if (!alive || loading) return;
    loading = true;
    const own = ++generation;
    if (!more) status.textContent = 'Loading discussion…';
    unavailable = false;
    try {
      const data = await crmCall(project, 'tables_thread_get', {table_id: table.id, limit: 20, ...(more && cursor ? {cursor} : {})});
      if (!alive || own !== generation) return;
      const found = data.messages || [];
      messages = [...new Map((more ? [...found, ...messages] : found).map(m => [m.id, m])).values()]
        .sort((a, b) => String(a.created_at).localeCompare(String(b.created_at)));
      cursor = data.next_cursor ?? data.cursor ?? null;
      following = data.following ?? data.follow?.following ?? data.follow_state?.following ?? following;
      status.textContent = '';
      error.hidden = true;
      loading = false;
      paint();
    } catch (failure) {
      if (!alive || own !== generation) return;
      loading = false;
      if (lost(failure)) return revoke();
      status.textContent = uiFailure(failure, {load: true}) + ' ';
      const retry = crmButton('Retry loading discussion', 'btn-line btn-sm', 'Try again');
      retry.onclick = () => load(more);
      status.append(retry);
    }
  }
  function revoke() {
    unavailable = true; messages = []; cursor = following = attempt = null;
    _crmThreadDrafts.delete(key);
    field.value = '';
    error.hidden = true;
    paint();
    status.textContent = 'This discussion is unavailable.';
  }
  if (typeof loadSession === 'function' && !state.session) void loadSession().then(() => { if (alive) paint(); }).catch(() => {});
  field.oninput = () => { if (field.value) _crmThreadDrafts.set(key, {text: field.value}); else _crmThreadDrafts.delete(key); attempt = null; };
  form.onsubmit = async event => {
    event.preventDefault();
    const text = field.value.trim(), sent = field.value;
    if (!text || sending) return;
    if (attempt?.text !== text) attempt = {text, key: newRequestId()};
    sending = send.disabled = field.readOnly = true;
    error.hidden = true;
    try {
      await crmCall(project, 'tables_comment', {table_id: table.id, text, idempotency_key: attempt.key});
      attempt = null;
      if (_crmThreadDrafts.get(key)?.text === sent) _crmThreadDrafts.delete(key);
      if (alive && field.value === sent) field.value = '';
      if (alive) await load();
    } catch (failure) {
      if (failure.code === 'channel_required') {
        attempt = null;
        if (alive) showError('This account cannot post to the team discussion. Your text is kept here; nothing was posted or moved to your private conversation.');
      } else if (lost(failure)) { if (alive) revoke(); }
      else {
        if (alive) showError(uiFailure(failure));
        if (crmConflict(failure) || failure.code === 'validation_error') attempt = null;
      }
    } finally { sending = send.disabled = field.readOnly = false; }
  };
  older.onclick = () => load(true);
  follow.onclick = async () => {
    const next = !following;
    follow.disabled = true;
    try {
      await crmCall(project, 'tables_follow', {table_id: table.id, following: next, idempotency_key: newRequestId()});
      following = next;
      error.hidden = true;
      if (alive) paint();
    } catch (failure) { if (alive) showError(uiFailure(failure)); }
    finally { follow.disabled = false; }
  };
  paint();
  void load();
  return {dispose() { alive = false; generation++; host.replaceChildren(); }};
}

const CRM_KIND_LABEL = {email: 'Recorded email', message: 'Recorded message', development: 'Recorded development'};
function crmActivityLabel(item) {
  if (item.origin === 'recorded') return CRM_KIND_LABEL[item.kind] || 'Recorded note';
  if (item.origin === 'crm_membership') return 'CRM membership';
  const bySource = {signoff: 'Signoff', action: 'Action', task: 'Linked task', table: 'Table', document: 'Document', material: 'Document'};
  return bySource[item.source?.type] || (item.origin === 'linked' ? 'Linked record' : 'Discussion');
}
function crmActivityItem(item, navigate) {
  const source = item.source || {}, recorded = item.origin === 'recorded', actor = crmActor(item.actor);
  const node = elt('li', `crm-activity-item crm-origin-${/^[a-z_]+$/.test(item.origin || '') ? item.origin : 'own'}`);
  node.dataset.activityId = item.id;
  const top = elt('div', 'crm-activity-head');
  top.append(elt('strong', '', crmActivityLabel(item)), elt('time', 'muted', ' ' + crmDate(item.occurred_at)));
  if (actor) top.append(elt('span', 'muted', ' · ' + actor));
  node.append(top, elt('p', 'crm-activity-summary', item.summary || ''));
  if (item.body) {
    const body = elt('details', 'crm-activity-body');
    body.append(elt('summary', '', 'Show text'), elt('pre', '', item.body));
    node.append(body);
  }
  if (recorded) node.append(elt('p', 'muted crm-activity-meta',
    `Recorded${item.recorded_at ? ' ' + crmDate(item.recorded_at) : ''}${actor ? ' by ' + actor : ''}. This is an agent's note of the ${item.kind || 'message'}; it was not sent from here and is not provider-verified.`));
  const href = source.url ? safeLinkUrl(source.url) : null;
  if (source.label || href) {
    const line = elt('p', 'muted crm-activity-source');
    line.append('Source: ');
    if (href) {
      const link = elt('a', 'safe-link', source.label || href);
      link.href = href; link.target = '_blank'; link.rel = 'noopener noreferrer';
      line.append(link);
    } else line.append(source.label);
    node.append(line);
  } else if (source.type) node.append(elt('p', 'muted crm-activity-source', 'Source: ' + source.type));
  if (navigate && source.id && ['task', 'signoff', 'action', 'table'].includes(source.type) && !recorded) {
    const open = crmButton('Open ' + (source.label || source.type), 'btn-line btn-sm', 'Open source');
    open.onclick = () => navigate({type: source.type, id: source.id, project_id: source.project_id ?? null, label: source.label});
    node.append(open);
  }
  return node;
}
function crmActivityMount(host, {project, task, navigate = null}) {
  host.replaceChildren();
  host.classList.add('crm-activity');
  const head = elt('div', 'crm-activity-top'), refresh = crmButton('Refresh activity', 'btn-line btn-sm', 'Refresh');
  head.append(elt('h4', '', 'Activity'), refresh);
  const status = elt('p', 'muted crm-activity-status');
  status.setAttribute('role', 'status');
  const list = elt('ol', 'crm-activity-list');
  list.setAttribute('aria-label', 'Record activity');
  const older = crmButton('Older activity');
  older.hidden = true;
  const form = crmRecordForm(project, task, () => load());
  host.append(head, status, list, older, form.el);
  let items = [], cursor = null, alive = true, generation = 0, loading = false;
  function paint() {
    list.replaceChildren(...items.map(entry => crmActivityItem(entry, navigate)));
    status.textContent = items.length ? '' : loading ? 'Loading activity…' : 'No activity yet.';
    older.hidden = !cursor;
  }
  async function load(more = false) {
    if (!alive || loading) return;
    loading = true;
    const own = ++generation;
    if (!more) status.textContent = 'Loading activity…';
    try {
      const data = await crmCall(project, 'crm_activity_list', {task_id: task.id, include_linked: true, limit: CRM_PAGE, ...(more && cursor ? {cursor} : {})});
      if (!alive || own !== generation) return;
      const merged = new Map((more ? items : []).map(entry => [entry.id, entry]));
      for (const entry of data.items || []) if (!merged.has(entry.id)) merged.set(entry.id, entry);
      items = [...merged.values()];
      cursor = data.next_cursor || null;
      loading = form.el.hidden = false;
      paint();
    } catch (failure) {
      if (!alive || own !== generation) return;
      loading = false;
      if (accessLost(failure) || sourceGone(failure)) {
        items = []; cursor = null;
        form.reset();
        form.el.hidden = true;
        paint();
        status.textContent = 'Activity for this record is unavailable.';
        return;
      }
      status.textContent = uiFailure(failure, {load: true}) + ' ';
      const retry = crmButton('Retry loading activity', 'btn-line btn-sm', 'Try again');
      retry.onclick = () => load(more);
      status.append(retry);
    }
  }
  refresh.onclick = () => { cursor = null; void load(); };
  older.onclick = () => load(true);
  void load();
  return {refresh: () => load(), dispose() { alive = false; generation++; form.dispose(); host.replaceChildren(); }, dirty: () => form.dirty()};
}
function crmRecordForm(project, task, onRecorded) {
  const details = elt('details', 'crm-record-form'), form = elt('form');
  const choice = (label, name, options) => `<label>${label}<select name="${name}" class="inp">${options.split(' ').map(option =>
    `<option value="${option.toLowerCase()}">${option}</option>`).join('')}</select></label>`;
  const optional = (label, name, max = 500, hint = 'optional') =>
    `<label>${label} <span class="muted">(${hint})</span><input class="inp" name="${name}" maxlength="${max}" autocomplete="off"></label>`;
  form.innerHTML = [
    '<p class="muted">Records what an agent or you saw, with its source. It does not send mail, connect a mailbox or verify a provider.</p>',
    choice('Kind', 'kind', 'Email Message Development'),
    '<label>Summary<input class="inp" name="summary" maxlength="500" required autocomplete="off"></label>',
    '<label>Text<textarea class="inp" name="body" rows="4" maxlength="20000" required aria-required="true"></textarea></label>',
    '<label>When it happened<input class="inp" name="occurred_at" type="datetime-local" required></label>',
    choice('Source', 'source_kind', 'Email Message External Manual'),
    optional('Provider', 'provider'),
    optional('Thread reference', 'thread_id'),
    optional('Message reference', 'message_id'),
    optional('Source link', 'url', 4000, 'optional, http or https'),
    optional('Source title', 'title'),
    optional('Event key', 'event_key', 300, 'optional; stops duplicate imports'),
    '<button type="submit" class="btn-main btn-sm">Record</button><p class="ferr" role="alert" hidden></p><p class="muted" role="status" hidden></p>',
  ].join('\n    ');
  details.append(elt('summary', '', 'Record an email or message'), form);
  const error = form.querySelector('.ferr'), done = form.querySelector('[role=status]');
  let attempt = null, busy = false;
  const value = name => form.elements[name].value.trim();
  const showError = text => { error.textContent = text; error.hidden = false; };
  const lock = on => form.querySelectorAll('button,input,select,textarea').forEach(node => { node.disabled = on; });
  form.onsubmit = async event => {
    event.preventDefault();
    if (busy) return;
    error.hidden = done.hidden = true;
    const url = value('url'), body = form.elements.body.value;
    if (url && !safeLinkUrl(url)) return showError('Use an http or https source link without a username or password.');
    if (!body.trim()) { showError('Enter the text of the message you are recording.'); return form.elements.body.focus(); }
    const when = new Date(form.elements.occurred_at.value);
    if (!Number.isFinite(when.getTime())) return showError('Enter when it happened.');
    const source = {kind: value('source_kind')};
    for (const name of ['provider', 'thread_id', 'message_id', 'title']) if (value(name)) source[name] = value(name);
    if (url) source.url = url;
    const args = {task_id: task.id, kind: value('kind'), summary: value('summary'), body, occurred_at: when.toISOString(), source};
    const binding = JSON.stringify([args, value('event_key')]);
    if (attempt?.binding !== binding) attempt = {binding, key: newRequestId(), event_key: value('event_key') || 'ui:' + newRequestId()};
    busy = true;
    lock(true);
    try {
      const data = await crmCall(project, 'crm_activity_record', {...args, event_key: attempt.event_key, idempotency_key: attempt.key});
      done.textContent = data.duplicate ? 'Already recorded.' : 'Recorded.';
      done.hidden = false;
      attempt = null;
      form.reset();
      onRecorded?.();
    } catch (failure) {
      const conflict = crmConflict(failure), denied = accessLost(failure);
      showError(conflict ? 'This event key was already recorded with different content. Change the key or restore the earlier content. Your text is kept.'
        : failure.code === 'channel_required' ? 'This account cannot record on this Task from here. Your text is kept.'
        : failure.code === 'validation_error' ? 'The server refused this entry. Check the required fields; your text is kept.'
        : denied ? 'You cannot record on this record. Your text is kept.' : uiFailure(failure));
      if (['validation_error', 'channel_required'].includes(failure.code) || conflict || denied) attempt = null;
    } finally { busy = false; lock(false); }
  };
  return {
    el: details,
    dispose() {},
    reset() { form.reset(); error.hidden = done.hidden = true; attempt = null; },
    dirty: () => [...form.querySelectorAll('input:not([type=hidden]),textarea')].some(node => node.value.trim()),
  };
}
