// A record-list tab an installed extension declares in its manifest (docs/EXTENSION-CONTRACT.md section 6): one pane
// view named by the extension, its lists of the extension's own record types across every project, drawn by Qorqbot.
// The extension ships no dashboard code; the server answers the lists in ``workspace_types`` and the records through the
// existing ``tasks_records_list`` read.
const RECORD_LISTS_POLL_MS = typeof AGPAD_POLL_MS === 'number' ? AGPAD_POLL_MS : 12000;
// The icons an extension may name. ``list`` reuses the dashboard's own List glyph.
const RECORD_LIST_SVG = body => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${body}</svg>`;
const RECORD_LIST_ICONS = {
  pencil: RECORD_LIST_SVG('<path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z"/><path d="m15 5 4 4"/>'),
  newspaper: RECORD_LIST_SVG('<path d="M4 4h13v16H4z"/><path d="M17 8h3v10a2 2 0 0 1-2 2H6"/><path d="M7 8h7M7 12h7M7 16h4"/>'),
  list: RECORD_LIST_SVG('<path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/>'),
  image: RECORD_LIST_SVG('<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="1.6"/><path d="m4 18 5-5 4 4 3-3 4 4"/>'),
  video: RECORD_LIST_SVG('<rect x="3" y="5" width="13" height="14" rx="2"/><path d="m16 10 5-3v10l-5-3z"/>'),
};
function recordListIcon(name) {
  if (name === 'list' && typeof aicon === 'function' && typeof AICONS === 'object' && AICONS.list) return aicon('list', 'currentColor', 24);
  return RECORD_LIST_ICONS[name] || RECORD_LIST_ICONS.list;
}

// The Focus row's own reading of its launchers: "Pieces of content and Posts".
function recordListsGroupLabel(lists) {
  const labels = lists.map(list => list.label);
  return labels.join(', ').replace(/, ([^,]+)$/, ' and $1');
}

function recordListsType(p) {
  return typeof workspaceType === 'function' ? workspaceType(p.view) : null;
}

// The mounted state object, while it is still the pane's own: a late answer for another view paints nothing.
function recordListsMounted(p, s) {
  return !!s && !s.dead && p.recordLists === s && p.view === s.key;
}

// A poll reads only while the pane is the one on screen (the tick runs for every mounted renderer).
function recordListsLive(p, s) {
  if (!recordListsMounted(p, s)) return false;
  return typeof agpadActive === 'function' ? agpadActive(p) : true;
}

// A record whose parent in this project's group is a Story is nested under it; every other record is a top-level row.
function recordListsGroup(group) {
  const section = document.createElement('section');
  section.className = 'record-lists-group';
  const heading = document.createElement('h3');
  heading.textContent = group?.name || 'Global';
  section.append(heading);
  const list = document.createElement('div');
  list.className = 'record-child-list';
  const records = (Array.isArray(group?.records) ? group.records : [])
    .filter(record => record && typeof record === 'object' && record.id != null);
  const byId = new Map(records.map(record => [String(record.id), record]));
  const tops = [], children = new Map();
  for (const record of records) {
    const parent = record.parent_id == null ? null : byId.get(String(record.parent_id));
    if (parent && parent !== record && parent.task_type === 'story') {
      if (!children.has(String(parent.id))) children.set(String(parent.id), []);
      children.get(String(parent.id)).push(record);
    } else tops.push(record);
  }
  const drawn = new Set();
  const draw = (record, depth) => {
    if (drawn.has(String(record.id))) return;
    drawn.add(String(record.id));
    list.append(recordListsRow(record, group, depth));
    for (const child of children.get(String(record.id)) || []) draw(child, depth + 1);
  };
  for (const record of tops) draw(record, 0);
  // A record whose parent is missing from the list, or a parent cycle, still gets its own top-level row.
  for (const record of records) draw(record, 0);
  section.append(list);
  return section;
}

function recordListsRow(record, group, depth) {
  const project = group?.project_id ?? null;
  const ctx = {task: {project_id: project}, project: recordListsSlug(project),
    openTask: reference => recordListsOpen(reference)};
  const row = recordChildRow(ctx, record, depth, {expandable: false, expanded: false});
  const head = row.querySelector?.('.record-child-head');
  if (!head) return row;
  const fields = record.fields && typeof record.fields === 'object' && !Array.isArray(record.fields) ? record.fields : {};
  // Each value goes by its record type's own field label; the id stands in while the type is not known.
  const declared = taskRecordType(record)?.fields || [];
  const label = name => declared.find(field => field.id === name)?.label || name;
  const text = Object.entries(fields).filter(([, value]) => ['string', 'number', 'boolean'].includes(typeof value) && !taskContextRef(value))
    .map(([name, value]) => `${label(name)}: ${String(value)}`).join(' · ');
  if (text) {
    const values = document.createElement('span');
    values.className = 'record-lists-fields muted';
    values.textContent = text;
    head.append(values);
  }
  const file = fields.file;
  if (typeof file === 'string' && file.trim()) head.append(recordListsFileButton(file));
  for (const [name, value] of Object.entries(fields)) if (taskContextRef(value)) head.append(recordListsContextButton(value, label(name)));
  return row;
}

// A field that names a Context object opens it in the Context view, not the record.
function recordListsContextButton(ref, label) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'quiet record-lists-context';
  button.textContent = 'Open in Context';
  button.title = label;
  button.setAttribute('aria-label', `Open in Context: ${label}`);
  button.onclick = event => { event.stopPropagation(); routeTo(globalContextObjectRoute(ref)); };
  button.onkeydown = event => event.stopPropagation();
  return button;
}

// A record's ``file`` field is a path the owner's existing file reader opens in a Focus expansion.
function recordListsFileButton(path) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'quiet record-lists-file';
  button.textContent = 'Open file';
  button.setAttribute('aria-label', `Open file ${path}`);
  button.onclick = event => {
    event.stopPropagation();
    if (typeof agentFilePreviewOpen !== 'function') return;
    Promise.resolve(agentFilePreviewOpen({href: path, title: String(path).split('/').filter(Boolean).pop() || 'File'}))
      .catch(() => toast('Could not open the file preview.'));
  };
  button.onkeydown = event => event.stopPropagation();
  return button;
}

function recordListsSlug(project) {
  if (project == null || typeof state === 'undefined' || !Array.isArray(state.projects)) return null;
  const found = state.projects.find(item => (item.id ?? item.project_id) === project);
  return found?.slug || null;
}

// Every record id shown in a list answer, for the signoff queue's filter.
function recordListsIds(groups) {
  const ids = new Set();
  for (const group of Array.isArray(groups) ? groups : []) {
    for (const record of Array.isArray(group?.records) ? group.records : []) {
      if (record && record.id != null) ids.add(String(record.id));
    }
  }
  return ids;
}

// The signoffs this tab's queue shows: pending ones opened from a record in one of its lists, the selected list or not.
function recordListsSignoffMatches(signoff, ids) {
  if (!signoff || signoff.state !== 'pending' || !Array.isArray(signoff.sources) || !ids) return false;
  return signoff.sources.some(source => source && source.type === 'task' && ids.has(String(source.id)));
}

// A row opens the way a Task link opens in the pane: the shared record reference opened by the Focus views.
function recordListsOpen(reference) {
  if (typeof taskOpenReference !== 'function') return Promise.resolve(false);
  return taskOpenReference({id: reference.task_id, project_id: reference.project_id ?? null,
    project_slug: reference.project_slug ?? null, label: reference.title || null,
    task_type: reference.task_type || null});
}

function recordListsMount(p) {
  if (p.recordLists) recordListsDispose(p);
  const body = $('#agpad-body', p.el) || p.el;
  const type = recordListsType(p);
  const lists = (Array.isArray(type?.lists) ? type.lists : [])
    .filter(list => list && typeof list.id === 'string' && typeof list.label === 'string')
    .map(list => ({id: list.id, label: list.label, icon: typeof list.icon === 'string' ? list.icon : 'list',
      record_types: (Array.isArray(list.record_types) ? list.record_types : []).filter(item => typeof item === 'string')}))
    .filter(list => list.record_types.length);
  if (!body) return;
  if (!lists.length) {
    if (typeof workspaceUnsupportedMount === 'function') workspaceUnsupportedMount(p, type);
    return;
  }
  const s = p.recordLists = {key: p.view, lists, selected: lists[0].id, closed: false, groups: null, error: '',
    pending: false, again: false, next: 0, generation: 0, signature: null, dead: false, nodes: {},
    // The record ids of every list (not only the selected one), for the signoff queue's filter below.
    ids: new Set(), listIds: new Map(), idsPending: false, idsToken: 0, disposeSignoffs: null};
  // The Focus tab's top row: one launcher per list, a quiet divider, then the attention queue's place.
  const shell = document.createElement('div');
  shell.className = 'agfocus record-lists';
  const row = document.createElement('section');
  row.className = 'attention-queue agfocus-queues';
  row.setAttribute('aria-label', 'Record lists');
  const stack = document.createElement('div');
  stack.className = 'attention-stack agfocus-surfaces';
  const fixed = document.createElement('div');
  fixed.className = 'agfocus-fixed';
  fixed.setAttribute('role', 'group');
  fixed.setAttribute('aria-label', recordListsGroupLabel(lists));
  const buttons = new Map();
  for (const list of lists) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'attention-chip agfocus-surface-chip';
    button.dataset.recordList = list.id;
    button.title = list.label;
    button.setAttribute('aria-label', list.label);
    button.setAttribute('aria-pressed', String(list.id === s.selected));
    const icon = document.createElement('span');
    icon.className = 'record-lists-chip-icon';
    icon.setAttribute('aria-hidden', 'true');
    icon.innerHTML = recordListIcon(list.icon);
    const label = document.createElement('span');
    label.className = 'attention-label';
    label.textContent = list.label;
    button.append(icon, label);
    button.onclick = () => recordListsSelect(p, s, list.id);
    buttons.set(list.id, button);
    fixed.append(button);
  }
  const divider = document.createElement('span');
  divider.className = 'agfocus-divider';
  divider.setAttribute('aria-hidden', 'true');
  // The Focus row's own signoff queue, filtered to this tab's records; it stays hidden while none match (and the
  // divider hides itself with it).
  const queue = document.createElement('div');
  queue.className = 'focus-signoff-queue';
  queue.setAttribute('role', 'group');
  queue.setAttribute('aria-label', 'Attention queue');
  queue.hidden = true;
  stack.append(fixed, divider, queue);
  row.append(stack);

  const panel = document.createElement('div');
  panel.className = 'record-lists-panel';
  const toolbar = document.createElement('div');
  toolbar.className = 'record-lists-toolbar';
  const toggle = document.createElement('label');
  toggle.className = 'record-lists-closed';
  const checkbox = document.createElement('input');
  checkbox.type = 'checkbox';
  checkbox.checked = false;
  checkbox.setAttribute('data-record-lists-closed', '');
  const toggleText = document.createElement('span');
  toggleText.textContent = 'Show closed';
  toggle.append(checkbox, toggleText);
  checkbox.onchange = () => recordListsShowClosed(p, s, checkbox.checked);
  toolbar.append(toggle);
  const status = document.createElement('p');
  status.className = 'muted record-lists-status';
  status.setAttribute('role', 'status');
  status.textContent = 'Loading…';
  const error = document.createElement('p');
  error.className = 'ferr record-lists-error';
  error.setAttribute('role', 'alert');
  error.hidden = true;
  const empty = document.createElement('p');
  empty.className = 'muted record-lists-empty';
  empty.textContent = 'Nothing here yet.';
  empty.hidden = true;
  const groups = document.createElement('div');
  groups.className = 'record-lists-groups';
  panel.append(toolbar, status, error, empty, groups);
  shell.append(row, panel);
  body.replaceChildren(shell);
  s.nodes = {shell, panel, buttons, checkbox, status, error, empty, groups, queue};
  if (typeof attentionQueue !== 'undefined' && typeof attentionQueue.mountSignoffs === 'function') {
    s.disposeSignoffs = attentionQueue.mountSignoffs(queue, undefined, undefined,
      signoff => recordListsSignoffMatches(signoff, s.ids)) || null;
  }
  p.workspaceDispose = () => recordListsDispose(p);
  recordListsLoad(p, s);
  // The type list read when the page opened may have changed, and the rows take their field labels from it.
  taskRecordTypesLoad().then(changed => { if (changed) recordListsPaint(p, s); });
}

async function recordListsLoad(p, s) {
  if (s.dead) return;
  if (s.pending) { s.again = true; return; }
  const list = s.lists.find(item => item.id === s.selected) || s.lists[0];
  if (!list) return;
  const generation = ++s.generation, request = s.request = {};
  const args = {record_types: [...list.record_types]};
  if (s.closed) args.include_closed = true;
  s.pending = true;
  try {
    const data = coreData(await post('/root/operations/tasks_records_list', args));
    if (generation !== s.generation || !recordListsMounted(p, s)) return;
    if (!Array.isArray(data?.groups)) throw new Error('Records unavailable. Retrying…');
    s.groups = data.groups;
    s.error = '';
    s.listIds.set(list.id, recordListsIds(data.groups));
    recordListsUnion(s);
    void recordListsSyncIds(p, s);
  } catch (failure) {
    if (generation !== s.generation || !recordListsMounted(p, s)) return;
    s.error = failure?.message || 'This list could not be loaded. Retrying…';
  } finally {
    // The request that was in flight owns the pending flag; a list switched meanwhile is read by the trailing load.
    if (s.request !== request) return;
    s.request = null;
    s.pending = false;
    if (s.dead) return;
    if (s.again) { s.again = false; void recordListsLoad(p, s); return; }
    s.next = Date.now() + RECORD_LISTS_POLL_MS;
    recordListsPaint(p, s);
  }
}

function recordListsSelect(p, s, id) {
  if (s.dead || s.selected === id) return;
  s.selected = id;
  s.generation++;  // an answer for the list that was selected is no longer this tab's
  for (const [key, button] of s.nodes.buttons) button.setAttribute('aria-pressed', String(key === id));
  s.groups = null;
  s.error = '';
  s.signature = null;
  recordListsPaint(p, s);
  void recordListsLoad(p, s);
}

function recordListsShowClosed(p, s, closed) {
  if (s.dead || s.closed === !!closed) return;
  s.closed = !!closed;
  s.generation++;
  s.groups = null;
  s.error = '';
  s.signature = null;
  recordListsClearIds(s);
  recordListsPaint(p, s);
  void recordListsLoad(p, s);
}

// The queue's filter reads this set: a closed-records switch makes every list's ids stale until they are read again.
function recordListsClearIds(s) {
  s.listIds.clear();
  s.idsToken++;  // answers asked for under the previous switch are no longer this tab's
  s.idsPending = false;
  if (s.ids.size) { s.ids = new Set(); recordListsQueuePaint(); }
}

// The ids of every list read so far, and the queue's repaint only when that set actually changed.
function recordListsUnion(s) {
  const ids = new Set();
  for (const found of s.listIds.values()) for (const id of found) ids.add(id);
  const changed = ids.size !== s.ids.size || [...ids].some(id => !s.ids.has(id));
  s.ids = ids;
  if (changed) recordListsQueuePaint();
}

function recordListsQueuePaint() {
  if (typeof attentionQueue !== 'undefined' && typeof attentionQueue.paintSignoffs === 'function') attentionQueue.paintSignoffs();
}

// The signoff queue covers every list of the tab, so the lists that are not selected are read for their record ids too.
// One read at a time; a read in flight is enough and the next poll asks again.
async function recordListsSyncIds(p, s) {
  if (s.dead || s.idsPending || !s.disposeSignoffs) return;
  const lists = s.lists.filter(list => list.id !== s.selected);
  if (!lists.length) { recordListsUnion(s); return; }
  s.idsPending = true;
  const token = ++s.idsToken;
  try {
    for (const list of lists) {
      if (s.dead || token !== s.idsToken) return;
      const args = {record_types: [...list.record_types]};
      if (s.closed) args.include_closed = true;
      try {
        const data = coreData(await post('/root/operations/tasks_records_list', args));
        if (s.dead || token !== s.idsToken) return;
        if (Array.isArray(data?.groups)) s.listIds.set(list.id, recordListsIds(data.groups));
      } catch (_) { /* a list that cannot be read keeps the ids this tab last had for it */ }
    }
  } finally {
    if (token === s.idsToken) s.idsPending = false;
  }
  if (s.dead || token !== s.idsToken) return;
  recordListsUnion(s);
}

function recordListsPaint(p, s) {
  if (!s || s.dead) return;
  const n = s.nodes;
  const loading = s.groups === null && !s.error;
  const groups = Array.isArray(s.groups) ? s.groups : [];
  const records = groups.reduce((total, group) => total + (Array.isArray(group?.records) ? group.records.length : 0), 0);
  n.status.hidden = !loading;
  n.error.hidden = !s.error;
  if (s.error) n.error.textContent = s.error;
  n.empty.hidden = loading || !!s.error || records > 0;
  if (loading) { s.signature = null; n.groups.replaceChildren(); return; }
  // A failed reread keeps the rows that are shown, with the error line above them.
  if (s.error) return;
  // An unchanged list is never repainted, so an open button and the scroll position survive the poll.
  const signature = JSON.stringify([groups, taskRecordTypes]);
  if (signature === s.signature) return;
  s.signature = signature;
  const scroll = n.panel.scrollTop;
  n.groups.replaceChildren(...groups.map(group => recordListsGroup(group)));
  n.panel.scrollTop = scroll;
}

// The list is reread on the pane's cadence, like the other pane views: one read at a time, and never while hidden.
function recordListsTick(p) {
  const s = p.recordLists;
  if (!s || s.dead || p.view !== s.key) return;
  if (typeof agpadActive === 'function' && !agpadActive(p)) return;
  if (!s.pending && Date.now() >= s.next) void recordListsLoad(p, s);
}

function recordListsDispose(p) {
  const s = p.recordLists;
  if (!s || s.dead) return;
  s.dead = true;
  s.generation++;
  if (typeof s.disposeSignoffs === 'function') s.disposeSignoffs();
  s.disposeSignoffs = null;
  p.recordLists = null;
  s.nodes.shell?.remove?.();
  if (typeof p.workspaceDispose === 'function') p.workspaceDispose = null;
}

registerWorkspaceRenderer("record_lists", {
  mount: p => recordListsMount(p), tick: p => recordListsTick(p), dispose: p => recordListsDispose(p), views: {},
});