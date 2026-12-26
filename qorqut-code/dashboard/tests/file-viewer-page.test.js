'use strict';
// node --test qorqut-code/dashboard/tests/file-viewer-page.test.js
// An HTML file runs as a real page in a sandboxed frame loaded from the server's page route; without that URL the inert copy stays.
const {test} = require('node:test'), assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../js/file-viewer.js'), 'utf8');
const start = source.indexOf('function frameNode(payload) {'), end = source.indexOf('// ------------------------------------------------------------ History');
const frame = (meta, payload) => {
  const context = {state: {meta}, h: (tag, attrs) => ({tag, attrs: {...attrs}, setAttribute(name, value) { this.attrs[name] = value; }})};
  vm.createContext(context);
  vm.runInContext(source.slice(start, end) + '\nthis.frameNode = frameNode;', context);
  return context.frameNode(payload);
};

test('an HTML file loads from the page route in a sandbox with scripts but no same origin and no top navigation', () => {
  const node = frame({urls: {page: '/api/root/files/page?path=a.html'}}, {frame_prefix: '<!doctype html>', text: '<p>x</p>'});
  assert.equal(node.attrs.src, '/api/root/files/page?path=a.html');
  assert.equal(node.attrs.srcdoc, undefined);
  const flags = node.attrs.sandbox.split(' ');
  assert.ok(flags.includes('allow-scripts'));
  for (const never of ['allow-same-origin', 'allow-top-navigation', 'allow-top-navigation-by-user-activation', 'allow-downloads']) assert.ok(!flags.includes(never), never);
});

test('without a page URL the inert copy is shown: no sandbox flags and the local images embedded', () => {
  const node = frame({urls: {}}, {frame_prefix: '<meta csp>', rendered: '<p>embedded</p>', text: '<p>x</p>'});
  assert.equal(node.attrs.sandbox, '');
  assert.equal(node.attrs.srcdoc, '<meta csp><p>embedded</p>');
  assert.equal(node.attrs.src, undefined);
});

// The Markdown rebuild keeps an image only when it is an embedded data image; any other image becomes its alt text.
const mdStart = source.indexOf('const MD_TAGS = new Set('), mdEnd = source.indexOf('// ------------------------------------------------------------ Previews');
const element = (localName, attrs, ...childNodes) => ({nodeType: 1, localName, attrs, childNodes,
  getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; }});
const rebuild = (...childNodes) => {
  const target = element('article', {});
  target.appendChild = target.append = function (...kids) { this.childNodes.push(...kids); };
  const context = {Node: {TEXT_NODE: 3, ELEMENT_NODE: 1}, location: {origin: 'http://localhost'}, VIEWER: '/files/view',
    document: {createElement: localName => { const node = element(localName, {}); node.setAttribute = function (name, value) { this.attrs[name] = value; };
      node.appendChild = node.append = function (...kids) { this.childNodes.push(...kids); }; return node; },
      createTextNode: data => ({nodeType: 3, data})}};
  vm.createContext(context);
  vm.runInContext(source.slice(mdStart, mdEnd) + '\nthis.rebuild = rebuild;', context);
  context.rebuild(target, element('div', {}, ...childNodes));
  return target;
};

test('the Markdown rebuild keeps an embedded data image and copies only its src, alt and title', () => {
  const html = rebuild(element('p', {}, element('img',
    {src: 'data:image/png;base64,iVBORw0KGgo', alt: 'a dot', title: 'A dot', width: '999', onclick: 'alert(1)'})));
  const image = html.childNodes[0].childNodes[0];
  assert.equal(image.localName, 'img');
  assert.deepEqual(Object.keys(image.attrs).sort(), ['alt', 'src', 'title']);
  assert.equal(image.attrs.src, 'data:image/png;base64,iVBORw0KGgo');
  assert.equal(image.attrs.alt, 'a dot');
  assert.equal(image.attrs.title, 'A dot');
});

test('the Markdown rebuild turns any other image into its alt text and never names it', () => {
  const html = rebuild(element('p', {}, element('img', {src: 'https://example.com/pic.png', alt: 'a remote picture'})));
  const [node] = html.childNodes[0].childNodes;
  assert.equal(node.nodeType, 3);
  assert.equal(node.data, 'a remote picture');
  assert.equal(html.childNodes[0].childNodes.length, 1);
});

// Editing a file in a project's content folder: the section's own functions, run against a page's state.
const editStart = source.indexOf('// ------------------------------------------------------------ Content editing');
const editEnd = source.indexOf('// ------------------------------------------------------------ The page', editStart);
if (editStart < 0 || editEnd < editStart) throw new Error('the content-editing section is missing from file-viewer.js');
const EDITED = '\nthis.page = {editButtons, startEdit, saveEdit, editFrame, pageRuns, pageEdits, changeRunText,' +
  ' savePageEdit, cancelPageEdit, runAtPoint};';

function editPage(state, {call, confirm} = {}) {
  const calls = [], notices = [];
  const parts = {head: {replaceChildren() {}}, tools: {hidden: false}, body: {replaceChildren() {}},
    notices: {append(node) { notices.push(node); }}};
  const context = {
    state, parts,
    // The page's own helpers, reduced to what the editing section touches.
    h: (tag, attrs, ...kids) => ({tag, attrs: {...attrs}, children: kids, setAttribute(name, value) { this.attrs[name] = value; }}),
    call: call || (async (action, extra, options) => {
      calls.push({action, extra, options});
      return {path: '', size: 0, sha256: '0'.repeat(64), committed: false, version: null};
    }),
    main: async () => {}, renderHead() {}, renderTools() {}, renderBody() {},
    document: {addEventListener() {}}, window: {addEventListener() {}, confirm: confirm || (() => true)},
  };
  vm.createContext(context);
  vm.runInContext(source.slice(editStart, editEnd) + EDITED, context);
  return {state, calls, notices, page: context.page};
}

// Values made inside the vm have that realm's Array prototype, so they are compared after a JSON round trip.
const plain = value => JSON.parse(JSON.stringify(value));
const labels = buttons => plain(Array.from(buttons, node => node.children[0]));
const editableMeta = {editable: true, name: 'brief.md', path: 'projects/alpha/content/launch/brief.md',
  sha256: 'a'.repeat(64), edit_modes: ['text']};
const pageMeta = {editable: true, name: 'page.html', path: 'projects/alpha/content/launch/page.html',
  sha256: 'b'.repeat(64), edit_modes: ['page_text', 'text']};

// A stand-in DOM: only the nodes and properties the editing section reads.
function classes() {
  const set = new Set();
  return {add: name => set.add(name), remove: name => set.delete(name),
    toggle: (name, on) => { if (on) set.add(name); else set.delete(name); }, has: name => set.has(name)};
}
const pageText = data => ({nodeType: 3, data, parentElement: null});
function pageElement(localName, ...childNodes) {
  const node = {nodeType: 1, localName, childNodes, classList: classes(), parentElement: null};
  for (const child of childNodes) if (child.nodeType === 3) child.parentElement = node;
  node.contains = other => other === node || childNodes.includes(other);
  return node;
}
function pageEditing(state, root, options) {
  const page = editPage(state, options);
  page.state.pageEdit = {runs: [], count: {textContent: ''}, save: {disabled: true, textContent: ''},
    notices: {replaceChildren() {}}, box: null, failure: null, saving: false};
  if (root) page.state.pageEdit.runs = page.page.pageRuns(root);
  return page;
}
const helloPage = () => pageElement('html', pageElement('body', pageElement('p', pageText('Hello'))));

test('an HTML file shows Edit text and Edit source; other editable files keep one Edit button', () => {
  assert.deepEqual(labels(editPage({meta: pageMeta}).page.editButtons()), ['Edit text', 'Edit source']);
  assert.deepEqual(labels(editPage({meta: editableMeta}).page.editButtons()), ['Edit']);
  for (const state of [{meta: {name: 'page.html'}}, {meta: {name: 'brief.md'}},
    {meta: {...pageMeta, editable: false}}, {meta: {...editableMeta, editable: false}},
    {meta: pageMeta, pageEdit: {}}, {meta: editableMeta, editor: {value: 'x'}},
    // A preview cut at the read limit is not the whole file, so it is never offered for editing.
    {meta: pageMeta, payload: {kind: 'html', text: 'a', truncated: true}},
    {meta: editableMeta, payload: {kind: 'text', text: 'a', truncated: true}}]) {
    assert.deepEqual(plain(editPage(state).page.editButtons()), []);
  }
});

test('the edit frame has allow-same-origin alone and the inert preview frame keeps its empty sandbox', () => {
  const node = editPage({meta: pageMeta}).page.editFrame(
    {frame_prefix: '<meta csp>', rendered: '<p>embedded</p>', text: '<p>x</p>'});
  assert.equal(node.attrs.sandbox, 'allow-same-origin');
  assert.equal(node.attrs.srcdoc, '<meta csp><p>embedded</p>');
  for (const never of ['allow-scripts', 'allow-forms', 'allow-popups', 'allow-top-navigation', 'allow-downloads']) {
    assert.ok(!node.attrs.sandbox.includes(never), never);
  }
  // The preview's own inert copy is unchanged, and the page route's frame still runs scripts in a unique origin.
  assert.equal(frame({urls: {}}, {frame_prefix: '<meta csp>', rendered: '<p>x</p>', text: '<p>x</p>'}).attrs.sandbox, '');
  const preview = frame({urls: {page: '/api/root/files/page?path=a.html'}}, {text: '<p>x</p>'});
  assert.ok(preview.attrs.sandbox.includes('allow-scripts'));
  assert.ok(!preview.attrs.sandbox.includes('allow-same-origin'));
});

test('a changed run is one edit with the text the page loaded, its occurrence and the last new text', () => {
  const first = pageElement('p', pageText('Hello')), other = pageElement('p', pageText('Other')),
    second = pageElement('p', pageText('Hello'));
  const root = pageElement('html', pageElement('body', first, other, second,
    pageElement('script', pageText('var x = 1;')), pageElement('title', pageText('Title')),
    pageElement('noscript', pageElement('p', pageText('No'))), pageElement('p', pageText('   '))));
  const page = pageEditing({meta: pageMeta}, root);
  const runs = page.state.pageEdit.runs;
  // Text in script, title and noscript is never matched, and a run of only whitespace is no text to edit.
  assert.deepEqual(plain(runs.map(run => [run.old, run.occurrence])), [['Hello', 1], ['Other', 1], ['Hello', 2]]);
  const [one, , two] = runs;
  page.page.changeRunText(one, 'Hi');
  page.page.changeRunText(one, 'Hello again');
  page.page.changeRunText(two, 'Hey');
  assert.deepEqual(plain(page.page.pageEdits()), [{old: 'Hello', occurrence: 1, new: 'Hello again'},
                                                   {old: 'Hello', occurrence: 2, new: 'Hey'}]);
  assert.equal(one.node.data, 'Hello again');                    // the page shows the new text at once
  assert.equal(first.classList.has('fv-page-changed'), true);    // and its parent element is outlined
  assert.equal(page.state.pageEdit.count.textContent, '2 texts changed');
  assert.equal(page.state.pageEdit.save.disabled, false);
  // A run changed back to its own text is no edit, and its outline goes.
  page.page.changeRunText(two, 'Hello');
  assert.deepEqual(plain(page.page.pageEdits()), [{old: 'Hello', occurrence: 1, new: 'Hello again'}]);
  assert.equal(second.classList.has('fv-page-changed'), false);
  assert.equal(page.state.pageEdit.count.textContent, '1 text changed');
});

test('Save sends the path, the hash the page loaded and the edits made to its text', async () => {
  const page = pageEditing({meta: pageMeta}, helloPage());
  page.page.changeRunText(page.state.pageEdit.runs[0], 'Hi');
  await page.page.savePageEdit();
  assert.equal(page.calls.length, 1);
  const [{action, extra, options}] = page.calls;
  assert.equal(action, 'save');
  assert.equal(extra, '');
  assert.equal(options.method, 'POST');
  assert.equal(options.headers['Content-Type'], 'application/json');
  assert.deepEqual(JSON.parse(options.body), {path: pageMeta.path, expected_sha256: pageMeta.sha256,
    edits: [{old: 'Hello', occurrence: 1, new: 'Hi'}]});
  assert.equal(page.state.pageEdit, null);      // saved: the file's own preview is shown again
  assert.equal(page.notices[0].children[0], 'Saved');
});

test('a text still open in the small editor is saved with the others', async () => {
  const root = helloPage(), {page, state, calls} = pageEditing({meta: pageMeta}, root);
  const [run] = state.pageEdit.runs;
  state.pageEdit.box = {remove() {}};
  state.pageEdit.open = {run, area: {value: 'Hello again'}};
  await page.savePageEdit();
  assert.deepEqual(JSON.parse(calls[0].options.body).edits, [{old: 'Hello', occurrence: 1, new: 'Hello again'}]);
});

test('a conflict keeps the frame and its edits and offers the file as it is now', async () => {
  const conflict = new Error("The page's text could not be matched; reload the file and try again.");
  conflict.code = 'conflict';
  const page = pageEditing({meta: pageMeta}, helloPage(), {call: async () => { throw conflict; }});
  page.page.changeRunText(page.state.pageEdit.runs[0], 'Hi');
  await page.page.savePageEdit();
  assert.notEqual(page.state.pageEdit, null);
  assert.equal(page.state.pageEdit.runs[0].value, 'Hi');
  assert.equal(page.state.pageEdit.failure.conflict, true);
  assert.match(page.state.pageEdit.failure.message, /could not be matched/);
  assert.equal(page.state.pageEdit.saving, false);
});

test('the Edit button appears only for a file the server answered as editable', () => {
  const open = editPage({meta: editableMeta});
  assert.equal(open.page.editButtons()[0].tag, 'button');
  assert.equal(open.page.editButtons()[0].attrs.type, 'button');
  assert.equal(open.page.editButtons()[0].children[0], 'Edit');
});

test('Edit holds the file\'s unchanged source text in a plain textarea', () => {
  const page = editPage({meta: editableMeta, payload: {kind: 'markdown', text: '# Brief\n\nHello.\n'}});
  page.page.startEdit();
  assert.equal(page.state.editor.value, '# Brief\n\nHello.\n');
  assert.equal(page.state.editor.tag, 'textarea');
  assert.equal(page.state.editor.attrs.class, 'fv-editor');
  assert.equal(page.state.source, '# Brief\n\nHello.\n');
});

test('Save sends the path, the text and the hash the page loaded, then shows a short notice', async () => {
  const page = editPage({meta: editableMeta, source: '# Original'});
  page.state.editor = {value: '# Edited by the owner'};
  await page.page.saveEdit();
  assert.equal(page.calls.length, 1);
  const [{action, extra, options}] = page.calls;
  assert.equal(action, 'save');
  assert.equal(extra, '');
  assert.equal(options.method, 'POST');
  assert.equal(options.headers['Content-Type'], 'application/json');
  assert.deepEqual(JSON.parse(options.body),
    {path: 'projects/alpha/content/launch/brief.md', text: '# Edited by the owner', expected_sha256: 'a'.repeat(64)});
  assert.equal(page.state.editor, null);        // The textarea closes: the file's own preview is shown again.
  assert.equal(page.notices[0].children[0], 'Saved');
});

test('a save that was committed names the new version in its notice', async () => {
  const page = editPage({meta: editableMeta}, {call: async () => ({committed: true, version: '1a2b3c4', sha256: 'b'.repeat(64), size: 3})});
  page.state.editor = {value: 'Text'};
  await page.page.saveEdit();
  assert.equal(page.notices[0].children[0], 'Saved as version 1a2b3c4');
});

test('saving the text the file already holds says there was nothing to save', async () => {
  const page = editPage({meta: editableMeta},
    {call: async () => ({unchanged: true, committed: false, version: null, sha256: 'a'.repeat(64), size: 3})});
  page.state.editor = {value: '# Brief'};
  await page.page.saveEdit();
  assert.equal(page.notices[0].children[0], 'No changes to save');
  assert.equal(page.state.editor, null);
});

test('a conflict keeps the typed text and says the file changed', async () => {
  const conflict = new Error('conflict');
  conflict.code = 'conflict';
  const page = editPage({meta: editableMeta}, {call: async () => { throw conflict; }});
  const area = {value: 'My text, typed here'};
  page.state.editor = area;
  await page.page.saveEdit();
  assert.equal(page.state.editor.value, 'My text, typed here');
  assert.equal(page.state.editor, area);
  assert.equal(page.state.editFailure.conflict, true);
  assert.match(page.state.editFailure.message, /changed since you opened it/);
  assert.equal(page.state.saving, false);
});
