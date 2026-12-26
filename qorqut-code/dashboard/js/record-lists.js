// Lists an extension declares for its record types. `s` is the pane's state object, `p.recordLists`.
const RECORD_LISTS_POLL_MS = typeof AGPAD_POLL_MS === 'number' ? AGPAD_POLL_MS : 12000;
function recordListIcon(name) {
  if (name === 'list' && typeof aicon === 'function' && typeof AICONS === 'object' && AICONS.list) return aicon('list', 'currentColor', 24);
  const shapes = {
    pencil: '<path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z"/><path d="m15 5 4 4"/>',
    newspaper: '<path d="M4 4h13v16H4z"/><path d="M17 8h3v10a2 2 0 0 1-2 2H6"/><path d="M7 8h7M7 12h7M7 16h4"/>',
    list: '<path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/>',
    image: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="1.6"/><path d="m4 18 5-5 4 4 3-3 4 4"/>',
    video: '<rect x="3" y="5" width="13" height="14" rx="2"/><path d="m16 10 5-3v10l-5-3z"/>',
  };
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${shapes[name] || shapes.list}</svg>`;
}
function recordListsGroupLabel(lists) { return lists.map(list => list.label).join(', ').replace(/, ([^,]+)$/, ' and $1'); }
function recordListsType(p) { return typeof workspaceType === 'function' ? workspaceType(p.view) : null; }
function recordListsMounted(p, s) { return !!s && !s.dead && p.recordLists === s && p.view === s.key; }
// Only a Story in the same group takes children; walking all records after the tops also places parent cycles.
function recordListsGroup(group) {
  const section = document.createElement('section'), heading = document.createElement('h3'), list = document.createElement('div');
  section.className = 'record-lists-group';
  heading.textContent = group?.name || 'Global';
  list.className = 'record-child-list';
  section.append(heading);
  const records = (Array.isArray(group?.records) ? group.records : []).filter(record => record && typeof record === 'object' && record.id != null);
  const byId = new Map(records.map(record => [String(record.id), record]));
  const children = new Map(), drawn = new Set();
  const tops = records.filter(record => {
    const parent = record.parent_id == null ? null : byId.get(String(record.parent_id));
    if (!parent || parent === record || parent.task_type !== 'story') return true;
    const id = String(parent.id);
    children.set(id, [...children.get(id) || [], record]);
  });
  const walk = (record, depth) => {
    const id = String(record.id);
    if (drawn.has(id)) return;
    drawn.add(id);
    list.append(recordListsRow(record, group, depth));
    for (const child of children.get(id) || []) walk(child, depth + 1);
  };
  for (const record of [...tops, ...records]) walk(record, 0);
  section.append(list);
  return section;
}
function recordListsRow(record, group, depth) {
  const project = group?.project_id ?? null;
  const ctx = {task: {project_id: project}, project: recordListsSlug(project), openTask: reference => recordListsOpen(reference)};
  const row = recordChildRow(ctx, record, depth, {expandable: false, expanded: false});
  const head = row.querySelector?.('.record-child-head');
  if (!head) return row;
  const values = record.fields && typeof record.fields === 'object' && !Array.isArray(record.fields) ? record.fields : {};
  const fields = Object.entries(values), {file} = values;
  const declared = taskRecordType(record)?.fields || [];
  const label = name => declared.find(field => field.id === name)?.label || name;
  const text = fields.filter(([, value]) => ['string', 'number', 'boolean'].includes(typeof value) && !taskContextRef(value))
    .map(([name, value]) => `${label(name)}: ${value}`).join(' · ');
  if (text) head.append(Object.assign(document.createElement('span'), {className: 'record-lists-fields muted', textContent: text}));
  if (typeof file === 'string' && file.trim()) head.append(recordListsFileButton(file));
  for (const [name, value] of fields) if (taskContextRef(value)) head.append(recordListsContextButton(value, label(name)));
  return row;
}
function recordListsContextButton(ref, label) {
  const button = Object.assign(document.createElement('button'), {type: 'button', className: 'quiet record-lists-context',
    textContent: 'Open in Context', title: label, onkeydown: event => event.stopPropagation(),
    onclick: event => { event.stopPropagation(); routeTo(globalContextObjectRoute(ref)); }});
  button.setAttribute('aria-label', `Open in Context: ${label}`);
  return button;
}
function recordListsFileButton(path) {
  const button = Object.assign(document.createElement('button'), {type: 'button', className: 'quiet record-lists-file',
    textContent: 'Open file', onkeydown: event => event.stopPropagation(),
    onclick: event => {
      event.stopPropagation();
      if (typeof agentFilePreviewOpen !== 'function') return;
      Promise.resolve(agentFilePreviewOpen({href: path, title: String(path).split('/').filter(Boolean).pop() || 'File'}))
        .catch(() => say('Could not open the file preview.', {at: button, error: true}));
    }});
  button.setAttribute('aria-label', `Open file ${path}`);
  return button;
}
function recordListsSlug(project) {
  if (project == null || typeof state === 'undefined' || !Array.isArray(state.projects)) return null;
  return state.projects.find(item => (item.id ?? item.project_id) === project)?.slug || null;
}
function recordListsIds(groups) {
  const records = (Array.isArray(groups) ? groups : []).flatMap(group => Array.isArray(group?.records) ? group.records : []);
  return new Set(records.filter(record => record && record.id != null).map(record => String(record.id)));
}
function recordListsSignoffMatches(signoff, ids) {
  if (!signoff || signoff.state !== 'pending' || !Array.isArray(signoff.sources) || !ids) return false;
  return signoff.sources.some(source => source?.type === 'task' && ids.has(String(source.id)));
}
function recordListsOpen(reference) {
  if (typeof taskOpenReference !== 'function') return Promise.resolve(false);
  return taskOpenReference({id: reference.task_id, project_id: reference.project_id ?? null, project_slug: reference.project_slug ?? null,
    label: reference.title || null, task_type: reference.task_type || null});
}
function recordListsMount(p) {
  if (p.recordLists) recordListsDispose(p);
  const body = $('#agpad-body', p.el) || p.el;
  const type = recordListsType(p);
  const lists = (Array.isArray(type?.lists) ? type.lists : [])
    .filter(list => list && typeof list.id === 'string' && typeof list.label === 'string')
    .map(({id, label, icon, record_types: types}) => ({id, label, icon: typeof icon === 'string' ? icon : 'list',
      record_types: Array.isArray(types) ? types.filter(item => typeof item === 'string') : []}))
    .filter(list => list.record_types.length);
  if (!body) return;
  if (!lists.length) {
    if (typeof workspaceUnsupportedMount === 'function') workspaceUnsupportedMount(p, type);
    return;
  }
  // `ids` covers every list of the tab, not only the selected one: the signoff queue filters by it.
  const s = p.recordLists = {key: p.view, lists, selected: lists[0].id, closed: false, groups: null, error: '', pending: false,
    again: false, next: 0, generation: 0, signature: null, dead: false, nodes: {},
    ids: new Set(), listIds: new Map(), idsPending: false, idsToken: 0, disposeSignoffs: null};
  const make = (tag, className, textContent) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (textContent) node.textContent = textContent;
    return node;
  };
  const set = (node, attributes) => {
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
    return node;
  };
  const shell = make('div', 'agfocus record-lists'), row = make('section', 'attention-queue agfocus-queues');
  const stack = make('div', 'attention-stack agfocus-surfaces'), fixed = make('div', 'agfocus-fixed');
  set(row, {'aria-label': 'Record lists'});
  set(fixed, {role: 'group', 'aria-label': recordListsGroupLabel(lists)});
  const buttons = new Map(lists.map(list => {
    const button = set(make('button', 'attention-chip agfocus-surface-chip'), {'aria-label': list.label, 'aria-pressed': String(list.id === s.selected)});
    Object.assign(button, {type: 'button', title: list.label, onclick: () => recordListsSelect(p, s, list.id)});
    const icon = set(make('span', 'record-lists-chip-icon'), {'aria-hidden': 'true'});
    icon.innerHTML = recordListIcon(list.icon);
    button.append(icon, make('span', 'attention-label', list.label));
    fixed.append(button);
    return [list.id, button];
  }));
  const divider = set(make('span', 'agfocus-divider'), {'aria-hidden': 'true'});
  const queue = set(make('div', 'focus-signoff-queue'), {role: 'group', 'aria-label': 'Attention queue'});
  queue.hidden = true;
  stack.append(fixed, divider, queue);
  row.append(stack);

  const panel = make('div', 'record-lists-panel'), toolbar = make('div', 'record-lists-toolbar'), toggle = make('label', 'record-lists-closed');
  const checkbox = set(make('input'), {'data-record-lists-closed': ''});
  Object.assign(checkbox, {type: 'checkbox', checked: false, onchange: () => recordListsShowClosed(p, s, checkbox.checked)});
  toggle.append(checkbox, make('span', '', 'Show closed'));
  toolbar.append(toggle);
  const status = set(make('p', 'muted record-lists-status', 'Loading…'), {role: 'status'});
  const error = set(make('p', 'ferr record-lists-error'), {role: 'alert'});
  const empty = make('p', 'muted record-lists-empty', 'Nothing here yet.'), groups = make('div', 'record-lists-groups');
  error.hidden = empty.hidden = true;
  panel.append(toolbar, status, error, empty, groups);
  shell.append(row, panel);
  body.replaceChildren(shell);
  s.nodes = {shell, panel, buttons, checkbox, status, error, empty, groups, queue};
  if (typeof attentionQueue !== 'undefined' && typeof attentionQueue.mountSignoffs === 'function') {
    s.disposeSignoffs = attentionQueue.mountSignoffs(queue, undefined, undefined, signoff => recordListsSignoffMatches(signoff, s.ids)) || null;
  }
  p.workspaceDispose = () => recordListsDispose(p);
  recordListsLoad(p, s);
  taskRecordTypesLoad().then(changed => { if (changed) recordListsPaint(p, s); });
}
async function recordListsLoad(p, s) {
  if (s.dead) return;
  if (s.pending) return void (s.again = true);
  const list = s.lists.find(item => item.id === s.selected) || s.lists[0];
  if (!list) return;
  const generation = ++s.generation, request = s.request = {};
  const stale = () => generation !== s.generation || !recordListsMounted(p, s);
  s.pending = true;
  try {
    const data = coreData(await post('/root/operations/tasks_records_list',
      {record_types: [...list.record_types], ...(s.closed && {include_closed: true})}));
    if (stale()) return;
    if (!Array.isArray(data?.groups)) throw new Error('Records unavailable. Retrying…');
    s.groups = data.groups;
    s.error = '';
    s.listIds.set(list.id, recordListsIds(data.groups));
    recordListsUnion(s);
    void recordListsSyncIds(p, s);
  } catch (failure) {
    if (!stale()) s.error = failure?.message || 'This list could not be loaded. Retrying…';
  } finally {
    // Only the request still in flight owns `pending`; a list switched meanwhile is read by the trailing load.
    if (s.request === request) {
      s.request = null;
      s.pending = false;
      if (!s.dead) {
        if (s.again) {
          s.again = false;
          void recordListsLoad(p, s);
        } else {
          s.next = Date.now() + RECORD_LISTS_POLL_MS;
          recordListsPaint(p, s);
        }
      }
    }
  }
}
// Drops the answer in flight and the shown rows, then reads again.
function recordListsSelect(p, s, id) {
  if (s.dead || s.selected === id) return;
  s.selected = id;
  s.generation++;
  for (const [key, button] of s.nodes.buttons) button.setAttribute('aria-pressed', String(key === id));
  s.groups = s.signature = null;
  s.error = '';
  recordListsPaint(p, s);
  void recordListsLoad(p, s);
}
function recordListsShowClosed(p, s, closed) {
  if (s.dead || s.closed === !!closed) return;
  s.closed = !!closed;
  s.generation++;
  s.groups = s.signature = null;
  s.error = '';
  recordListsClearIds(s);
  recordListsPaint(p, s);
  void recordListsLoad(p, s);
}
// The closed-records switch makes every list's ids stale, including answers still in flight.
function recordListsClearIds(s) {
  s.listIds.clear();
  s.idsToken++;
  s.idsPending = false;
  if (s.ids.size) {
    s.ids = new Set();
    recordListsQueuePaint();
  }
}
function recordListsUnion(s) {
  const ids = new Set([...s.listIds.values()].flatMap(found => [...found]));
  const changed = ids.size !== s.ids.size || [...ids].some(id => !s.ids.has(id));
  s.ids = ids;
  if (changed) recordListsQueuePaint();
}
function recordListsQueuePaint() {
  if (typeof attentionQueue !== 'undefined' && typeof attentionQueue.paintSignoffs === 'function') attentionQueue.paintSignoffs();
}
// Reads the lists that are not selected for their ids, one request at a time; a failed one keeps its earlier ids.
async function recordListsSyncIds(p, s) {
  if (s.dead || s.idsPending || !s.disposeSignoffs) return;
  const lists = s.lists.filter(list => list.id !== s.selected);
  if (!lists.length) return recordListsUnion(s);
  s.idsPending = true;
  const token = ++s.idsToken, stale = () => s.dead || token !== s.idsToken;
  try {
    for (const list of lists) {
      if (stale()) return;
      try {
        const data = coreData(await post('/root/operations/tasks_records_list',
          {record_types: [...list.record_types], ...(s.closed && {include_closed: true})}));
        if (stale()) return;
        if (Array.isArray(data?.groups)) s.listIds.set(list.id, recordListsIds(data.groups));
      } catch {}
    }
  } finally {
    if (token === s.idsToken) s.idsPending = false;
  }
  if (!stale()) recordListsUnion(s);
}
function recordListsPaint(p, s) {
  if (!s || s.dead) return;
  const n = s.nodes, loading = s.groups === null && !s.error, groups = Array.isArray(s.groups) ? s.groups : [];
  n.status.hidden = !loading;
  n.error.hidden = !s.error;
  if (s.error) n.error.textContent = s.error;
  n.empty.hidden = loading || !!s.error || groups.some(group => Array.isArray(group?.records) && group.records.length);
  if (loading) {
    s.signature = null;
    return n.groups.replaceChildren();
  }
  // No repaint after a failed reread or without a change: shown rows, their focus and the scroll stay.
  if (s.error) return;
  const signature = JSON.stringify([groups, taskRecordTypes]);
  if (signature === s.signature) return;
  s.signature = signature;
  const scroll = n.panel.scrollTop;
  n.groups.replaceChildren(...groups.map(group => recordListsGroup(group)));
  n.panel.scrollTop = scroll;
}
function recordListsTick(p) {
  const s = p.recordLists;
  if (!s || s.dead || p.view !== s.key || typeof agpadActive === 'function' && !agpadActive(p)) return;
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
registerWorkspaceRenderer('record_lists', {mount: p => recordListsMount(p), tick: p => recordListsTick(p), dispose: p => recordListsDispose(p), views: {}});
