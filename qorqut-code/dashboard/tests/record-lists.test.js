'use strict';
// The record-list tab an installed extension declares (docs/EXTENSION-CONTRACT.md section 6): the dashboard's built-in
// ``record_lists`` renderer draws the Focus row's launchers, the selected list's records by project (Stories as parent
// rows, their children nested), the "Show closed" toggle, the "Open file" button of a record that names a file and the
// "Open in Context" button of a field that names a Context object.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const dashboard = path.join(__dirname, '..');
const read = file => fs.readFileSync(path.join(dashboard, file), 'utf8');
// The record type code of tasks.js, which cannot load whole outside the dashboard.
const tasksSource = read('js/tasks.js');
const typeSource = tasksSource.slice(tasksSource.indexOf('// Record types extensions add on top'),
  tasksSource.indexOf("// A Customer's free-text state label."));

const TYPE = {key: 'ext_content', display_name: 'Content', supported_roles: ['ordubashy'], renderer: 'record_lists',
  presentation_actions: [], lists: [
    {id: 'pieces', label: 'Pieces of content', icon: 'pencil', record_types: ['content_piece', 'content_blob']},
    {id: 'posts', label: 'Posts', icon: 'newspaper', record_types: ['content_posting', 'content_post']},
  ]};

// A small element tree: the renderer and record-panel.js need no layout, only children, classes and attributes.
class Element {
  constructor(tag = 'div') {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.dataset = {};
    this.attributes = {};
    this.className = '';
    this.hidden = false;
    this.isConnected = true;
    this.style = {setProperty(name, value) { this[name] = value; }};
  }
  classes() { return String(this.className).split(/\s+/).filter(Boolean); }
  get textContent() { return this.text || this.children.map(child => child.textContent).join(''); }
  set textContent(value) { this.text = String(value ?? ''); this.children = []; }
  get innerHTML() { return this.html || ''; }
  set innerHTML(value) { this.html = String(value ?? ''); }
  append(...nodes) { for (const node of nodes) { node.parent = this; this.children.push(node); } }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  remove() { this.removed = true; if (this.parent) this.parent.children = this.parent.children.filter(child => child !== this); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return Object.hasOwn(this.attributes, name) ? this.attributes[name] : null; }
  hasAttribute(name) { return Object.hasOwn(this.attributes, name); }
  removeAttribute(name) { delete this.attributes[name]; }
  matches(selector) {
    if (selector.startsWith('.')) return this.classes().includes(selector.slice(1));
    return selector === this.tagName.toLowerCase() || selector === this.tagName;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  querySelectorAll(selector) {
    const found = [];
    for (const child of this.children) {
      if (child.matches(selector)) found.push(child);
      found.push(...child.querySelectorAll(selector));
    }
    return found;
  }
}

// Values built inside the vm carry that context's prototypes; compare them as plain data.
const plain = value => JSON.parse(JSON.stringify(value));
const flush = async () => { for (let index = 0; index < 12; index += 1) await Promise.resolve(); };
const record = (id, overrides = {}) => ({id, revision: 1, title: id, status: 'open', task_type: 'task',
  record_type: 'content_piece', parent_id: null, fields: {}, ...overrides});

function harness(response = {groups: []}) {
  const calls = [], opened = [], files = [], queues = [], paints = [], routes = [];
  let answer = response;
  const context = vm.createContext({
    window: {}, console, Promise, Map, Set, JSON, Object, Array, Number, String, Boolean, RegExp, Error, Date,
    setInterval: () => 0, clearInterval: () => {}, setTimeout: () => 0, clearTimeout: () => {},
    document: {createElement: tag => new Element(tag), activeElement: null, hidden: false},
    T_VIEW_LABEL: {}, T_VIEW_ICON: {focus: '<svg class="focus"></svg>', notes: '<svg class="notes"></svg>'},
    T_LABEL: {open: 'Open', done: 'Done', waiting: 'Waiting'},
    TASK_SPECIAL_TYPES: ['story', 'customer', 'email'],
    taskShowsState: task => !['story', 'customer', 'email'].includes(task?.task_type),
    taskTypeIcon: type => `<svg class="task-type-icon">${type}</svg>`,
    customerStateChip: () => '',
    esc: value => String(value ?? ''),
    $: (selector, host) => selector === '#agpad-body' ? host.body || null : null,
    state: {projects: [{id: 'p1', project_id: 'p1', slug: 'alpha', name: 'Alpha'}]},
    coreData: value => value,
    say: message => calls.push({say: String(message)}),
    post: (url, args) => { calls.push({url, args});
      return Promise.resolve(typeof answer === 'function' ? answer(url, args) : answer); },
    taskOpenReference: reference => { opened.push(reference); return Promise.resolve(true); },
    agentFilePreviewOpen: reference => { files.push(reference); return Promise.resolve(true); },
    routeTo: hash => routes.push(hash),
    agpadActive: () => true,
  });
  vm.runInContext(read('js/agentpane.js'), context);
  vm.runInContext(read('js/feedback.js'), context);
  vm.runInContext(read('js/record-panel.js'), context);
  vm.runInContext(read('js/context-published.js'), context);
  vm.runInContext(read('js/global-context-base.js'), context);
  vm.runInContext(typeSource, context);
  // The Focus row's queue component; the tab mounts it with a filter, so the spy records what it was given.
  context.attentionQueue = {
    mountSignoffs: (host, name, opener, filter) => {
      queues.push({host, name, opener, filter, disposed: false});
      return () => { queues.at(-1).disposed = true; };
    },
    paintSignoffs: () => paints.push(1),
  };
  const labels = JSON.stringify(context.T_VIEW_LABEL);
  const registered = [];
  context.registerWorkspaceRenderer = (name, definition) => registered.push({name, definition});
  vm.runInContext(read('js/record-lists.js'), context);
  context.workspaceType = key => key === TYPE.key ? TYPE : null;
  // The pane's own visibility guard needs a mounted pane; every mount here stands for a visible one.
  context.agpadActive = () => true;
  const pane = {agentId: 'a', view: TYPE.key, el: new Element('aside'), workspaceRole: 'ordubashy',
    workspaceScope: 'global', views: [TYPE.key], open: true, isCurrent: () => true};
  pane.el.body = new Element('div');
  return {context, registered, labels, pane, calls, opened, files, queues, paints, routes,
    respond: next => { answer = next; },
    mount: () => registered[0].definition.mount(pane), tick: () => registered[0].definition.tick(pane),
    requests: () => calls.filter(item => item.url), shell: () => pane.el.body.children[0]};
}

test('the record_lists renderer registers and adds no static view of its own', () => {
  const harnessed = harness();
  assert.deepEqual(harnessed.registered.map(item => item.name), ['record_lists']);
  for (const key of ['mount', 'tick', 'dispose']) {
    assert.equal(typeof harnessed.registered[0].definition[key], 'function', key);
  }
  assert.deepEqual(Object.keys(harnessed.registered[0].definition.views), []);
  // With no extension declaring a workspace, nothing of the pane's own labels or icons changes.
  assert.equal(JSON.stringify(harnessed.context.T_VIEW_LABEL), harnessed.labels);
});

test('the tab draws one button per list, the first selected, then the divider and its hidden signoff queue', async () => {
  const harnessed = harness();
  harnessed.mount();
  await flush();
  const shell = harnessed.shell();
  assert.ok(shell.classes().includes('agfocus') && shell.classes().includes('record-lists'));
  const fixed = shell.querySelector('.agfocus-fixed');
  assert.deepEqual(fixed.children.map(button => button.getAttribute('aria-label')), ['Pieces of content', 'Posts']);
  assert.deepEqual(fixed.children.map(button => button.getAttribute('aria-pressed')), ['true', 'false']);
  assert.deepEqual(fixed.children.map(button => button.title), ['Pieces of content', 'Posts']);
  // The Notes button's classes and its hidden label, with the list's own icon.
  for (const button of fixed.children) {
    assert.deepEqual(button.classes(), ['attention-chip', 'agfocus-surface-chip']);
    assert.equal(button.querySelector('.attention-label').textContent, button.title);
    assert.ok(button.querySelector('.record-lists-chip-icon').innerHTML.includes('<svg'));
  }
  assert.equal(fixed.getAttribute('aria-label'), 'Pieces of content and Posts');
  const stack = shell.querySelector('.attention-stack');
  assert.deepEqual(stack.children.map(node => node.classes()[0]), ['agfocus-fixed', 'agfocus-divider', 'focus-signoff-queue']);
  // The tab mounts the Focus row's own queue, filtered to its records; with none read yet its place stays hidden.
  const queue = shell.querySelector('.focus-signoff-queue');
  assert.equal(queue.hidden, true);
  assert.equal(harnessed.queues.length, 1);
  assert.equal(harnessed.queues[0].host, queue);
  assert.equal(typeof harnessed.queues[0].filter, 'function');
});

test('the selected list is read with its own record types, and a list button switches it', async () => {
  const harnessed = harness();
  harnessed.mount();
  await flush();
  // Each answer is followed by the other list's read: the queue filters by every list of the tab, not only the selected one.
  assert.deepEqual(plain(harnessed.requests().map(item => [item.url, item.args])),
    [['/root/operations/tasks_records_list', {record_types: ['content_piece', 'content_blob']}],
     ['/root/operations/tasks_records_list', {record_types: ['content_posting', 'content_post']}]]);
  harnessed.shell().querySelector('.agfocus-fixed').children[1].onclick();
  await flush();
  assert.deepEqual(plain(harnessed.requests().slice(2).map(item => item.args)),
    [{record_types: ['content_posting', 'content_post']}, {record_types: ['content_piece', 'content_blob']}]);
  assert.deepEqual(harnessed.shell().querySelector('.agfocus-fixed').children.map(button => button.getAttribute('aria-pressed')),
    ['false', 'true']);
});

test('Stories are parent rows, their children nest under them, and the state marker is drawn', async () => {
  const harnessed = harness({groups: [{project_id: 'p1', name: 'Alpha', records: [
    record('s1', {title: 'A post', task_type: 'story', record_type: 'content_post'}),
    record('c1', {title: 'A piece', parent_id: 's1', fields: {note: 'draft'}}),
    record('t1', {title: 'A loose piece', status: 'done'}),
  ]}]});
  harnessed.mount();
  await flush();
  const groups = harnessed.shell().querySelector('.record-lists-groups');
  assert.equal(groups.children.length, 1);
  assert.equal(groups.children[0].children[0].tagName, 'H3');
  assert.equal(groups.children[0].children[0].textContent, 'Alpha');
  const rows = groups.querySelectorAll('.record-child-row');
  assert.deepEqual(rows.map(row => row.querySelector('.record-child-title').textContent),
    ['A post', 'A piece', 'A loose piece']);
  // The Story is the parent row; its child is nested one level under it, and the loose record is top level.
  assert.deepEqual(rows.map(row => row.style['--record-depth']), ['0', '1', '0']);
  // The state marker is the record panel's own: a Story keeps its type icon, a Task its status ball.
  assert.equal(rows[0].querySelectorAll('.ball').length, 0);
  assert.match(rows[0].children[0].innerHTML, /task-type-icon/);
  assert.equal(rows[1].querySelectorAll('.ball').length, 1);
  assert.ok(rows[1].querySelector('.ball').classes().includes('open'));
  assert.equal(rows[1].querySelector('.ball').getAttribute('aria-label'), 'Status: Open');
  assert.ok(rows[2].querySelector('.ball').classes().includes('done'));
  // The field values follow the title as small muted text.
  assert.equal(rows[1].querySelector('.record-lists-fields').textContent, 'note: draft');
  assert.equal(rows[0].querySelector('.record-lists-fields'), null);
  // A row opens the record the way a Task link does.
  rows[1].onclick({target: {closest: () => null}});
  assert.deepEqual(plain(harnessed.opened), [{id: 'c1', project_id: 'p1', project_slug: 'alpha', label: 'A piece',
    task_type: 'task'}]);
});

test('"Show closed" sends include_closed, off by default', async () => {
  const harnessed = harness();
  harnessed.mount();
  await flush();
  assert.equal('include_closed' in harnessed.requests().at(-1).args, false);
  const checkbox = harnessed.shell().querySelector('input');
  assert.equal(checkbox.checked, false);
  assert.equal(checkbox.parent.children[1].textContent, 'Show closed');
  const before = harnessed.requests().length;
  checkbox.checked = true;
  checkbox.onchange();
  await flush();
  // The selected list and the other list the queue filters by are both read with the switch.
  assert.deepEqual(plain(harnessed.requests().slice(before).map(item => item.args)),
    [{record_types: ['content_piece', 'content_blob'], include_closed: true},
     {record_types: ['content_posting', 'content_post'], include_closed: true}]);
  checkbox.checked = false;
  checkbox.onchange();
  await flush();
  assert.equal('include_closed' in harnessed.requests().at(-1).args, false);
});

test('a record whose file field is a non-empty string gets an Open file button that opens that path', async () => {
  const harnessed = harness({groups: [{project_id: 'p1', name: 'Alpha', records: [
    record('c1', {title: 'A piece', fields: {file: '/projects/alpha/notes.md'}}),
    record('c2', {title: 'No file', fields: {file: '  '}}),
  ]}]});
  harnessed.mount();
  await flush();
  const rows = harnessed.shell().querySelectorAll('.record-child-row');
  const button = rows[0].querySelector('.record-lists-file');
  assert.equal(button.textContent, 'Open file');
  assert.equal(rows[1].querySelector('.record-lists-file'), null);
  button.onclick({stopPropagation() {}});
  assert.deepEqual(plain(harnessed.files), [{href: '/projects/alpha/notes.md', title: 'notes.md'}]);
  assert.deepEqual(harnessed.opened, [], 'a file button does not open the record itself');
});

test('a field that names a Context object is a button to that object, not grey text', async () => {
  const fields = {person: 'node:ab12c', last_contact: '2026-12-20', odd: 'see node:ab12c', edge: 'edge:ab12c', long: 'node:ab12c4'};
  const harnessed = harness({groups: [{project_id: 'p1', name: 'Alpha', records: [
    record('c1', {title: 'A connection', task_type: 'customer', record_type: 'connection', fields}),
  ]}]});
  harnessed.mount();
  await flush();
  const rows = () => harnessed.shell().querySelectorAll('.record-child-row');
  // Only the exact reference is one; while the type is not known the ids stand in for the labels.
  assert.equal(rows()[0].querySelector('.record-lists-fields').textContent,
    'last_contact: 2026-12-20 · odd: see node:ab12c · edge: edge:ab12c · long: node:ab12c4');
  assert.equal(rows()[0].querySelectorAll('.record-lists-context').length, 1);
  const button = rows()[0].querySelector('.record-lists-context');
  assert.equal(button.textContent, 'Open in Context');
  let stopped = false;
  button.onclick({stopPropagation() { stopped = true; }});
  assert.ok(stopped);
  assert.deepEqual(harnessed.routes, ['#/global/context/object/node%3Aab12c']);
  assert.deepEqual(harnessed.opened, [], 'the button does not open the record itself');
  // The record type arrives: the next paint of the unchanged list shows its own field labels.
  harnessed.context.uiReads = {read: (key, loader) => loader()};
  harnessed.context.workCall = async () => ({record_types: [{id: 'connection', based_on: 'customer', label: 'Connection',
    fields: [{id: 'person', label: 'Person', type: 'string'}, {id: 'last_contact', label: 'Last contact', type: 'date'}]}]});
  harnessed.mount();
  await flush();
  assert.equal(rows()[0].querySelector('.record-lists-fields').textContent,
    'Last contact: 2026-12-20 · odd: see node:ab12c · edge: edge:ab12c · long: node:ab12c4');
  assert.equal(rows()[0].querySelector('.record-lists-context').getAttribute('aria-label'), 'Open in Context: Person');
});

test('an empty list is one muted line', async () => {
  const harnessed = harness({groups: []});
  harnessed.mount();
  await flush();
  const empty = harnessed.shell().querySelector('.record-lists-empty');
  assert.equal(empty.hidden, false);
  assert.equal(empty.textContent, 'Nothing here yet.');
  assert.equal(harnessed.shell().querySelectorAll('.record-child-row').length, 0);
});
test('the tab wears the workspace name and the icon of its first list', async () => {
  const harnessed = harness();
  const other = {key: 'other', display_name: 'Other', supported_roles: ['ordubashy'], renderer: 'plain', lists: []};
  // The one best-effort read of the declared types: a record-list type registers its header label and icon; no other type does.
  harnessed.context.extensionsLoad = () => Promise.resolve();
  harnessed.context.post = url => Promise.resolve(url.includes('workspace_types')
    ? {types: [TYPE, other]} : {extensions: []});
  await harnessed.context.workspaceTypesLoad();
  assert.equal(harnessed.context.T_VIEW_LABEL.ext_content, 'Content');
  // The first list's own icon: "pencil" draws the pencil, not the dashboard's Notes glyph.
  assert.equal(harnessed.context.T_VIEW_ICON.ext_content, harnessed.context.recordListIcon('pencil'));
  assert.match(harnessed.context.recordListIcon('pencil'), /m15 5 4 4/);
  assert.notEqual(harnessed.context.recordListIcon('pencil'), harnessed.context.T_VIEW_ICON.notes);
  assert.equal(harnessed.context.T_VIEW_LABEL.other, undefined);
  assert.equal(harnessed.context.T_VIEW_ICON.other, undefined);
});

test('the queue filter keeps only pending signoffs opened from a record in any of the tab lists', async () => {
  const harnessed = harness();
  // The selected list answers c1, the list the queue's filter also covers answers c2.
  harnessed.respond((url, args) => ({groups: [{project_id: 'p1', name: 'Alpha',
    records: args.record_types.includes('content_piece') ? [record('c1')] : [record('c2')]}]}));
  harnessed.mount();
  await flush();
  assert.equal(harnessed.queues.length, 1);
  const filter = harnessed.queues[0].filter;
  assert.equal(filter({state: 'pending', sources: [{type: 'task', id: 'c1', project_id: 'p1'}]}), true);
  // c2 is a record of the other list, and the queue covers every list of the tab.
  assert.equal(filter({state: 'pending', sources: [{type: 'task', id: 'c2', project_id: 'p1'}]}), true);
  assert.equal(filter({state: 'pending', sources: [{type: 'task', id: 'elsewhere', project_id: 'p1'}]}), false);
  assert.equal(filter({state: 'approved', sources: [{type: 'task', id: 'c1'}]}), false);
  assert.equal(filter({state: 'pending', sources: [{type: 'table', id: 'c1'}]}), false);
  assert.equal(filter({state: 'pending'}), false);
  assert.equal(filter({state: 'pending', sources: [{type: 'task', id: 'c1'}, {type: 'task', id: 'no'}]}), true);
  assert.ok(harnessed.paints.length > 0, 'the queue repaints when the id set changes');
  harnessed.registered[0].definition.dispose(harnessed.pane);
  assert.equal(harnessed.queues[0].disposed, true);
});
