// The generic card of an extension that follows the contract, drawn from its entry alone, and the Connections screen
// unchanged while no such extension is found.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {execFileSync} = require('node:child_process');
const cards = require('../js/extension-cards.js');

const esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
const ORDUBASHY = {agent_id: 'agent-1', name: 'Ordubashy', role: 'ordubashy', on: true, in_effect: false};
const WORKER = {agent_id: 'agent-2', name: 'Researcher', role: 'global-worker', on: false, in_effect: false};
const entry = (status, extra = {}) => ({id: 'keyed', kind: 'contract', name: 'Keyed', summary: 'Tells its agents whether a token is saved.',
  version: '1.0.0', delivery: 'downloadable', status, note: null, can_set_up: !['unsupported', 'not_installed'].includes(status),
  setup: {kind: 'key', fields: [{id: 'token', label: 'Token', secret: true}, {id: 'account', label: 'Account', secret: false}]},
  agents: [ORDUBASHY, WORKER], ...extra});
const read = file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8');

test('every contract status has a label', () => {
  const labels = Object.fromEntries(['not_set_up', 'setting_up', 'ready', 'needs_attention', 'unsupported', 'not_installed']
    .map(status => [status, cards.status({status}).label]));
  assert.deepEqual(labels, {not_set_up: 'Not set up', setting_up: 'Setting up', ready: 'Ready', needs_attention: 'Needs attention',
    unsupported: 'Not available', not_installed: 'Not installed'});
  assert.equal(cards.status({status: 'something_new'}).label, 'Unknown');
  assert.equal(cards.status({status: 'ready'}).tone, 'ok');
});

test('a key is set up on the card: Set up, Cancel while setting up, Try again after a refusal, Disconnect when ready', () => {
  assert.deepEqual(cards.steps(entry('not_set_up')), [{kind: 'key', label: 'Set up'}]);
  assert.deepEqual(cards.steps(entry('setting_up')), [{kind: 'key', label: 'Set up'}, {kind: 'cancel', label: 'Cancel', quiet: true}]);
  assert.deepEqual(cards.steps(entry('needs_attention', {note: 'Keyed did not accept this token.'})), [{kind: 'key', label: 'Try again'}]);
  assert.deepEqual(cards.steps(entry('ready')), [{kind: 'disconnect', label: 'Disconnect', quiet: true}]);
  for (const status of ['unsupported', 'not_installed']) assert.deepEqual(cards.steps(entry(status)), []);
  assert.deepEqual(cards.note(entry('needs_attention', {note: 'Keyed did not accept this token.'})),
    {text: 'Keyed did not accept this token.', tone: 'warn'});
  assert.equal(cards.note(entry('ready')), null);
});

test('a refused folder or code part shows only its note: no set-up step, no form and no switches', () => {
  const finding = 'Its code could not be loaded: its tool names must start with \'keyed_\'.';
  const refused = entry('needs_attention', {note: finding, can_set_up: false});
  assert.deepEqual(cards.steps(refused), []);
  assert.deepEqual(cards.switches(refused), []);
  const html = cards.render(refused, {rows: true, esc});
  assert.match(html, /Its code could not be loaded/);
  assert.doesNotMatch(html, /data-ext-action|data-ext-form|data-ext-switch|Try again/);
  // The server decides; a note alone does not take the step away.
  assert.deepEqual(cards.steps(entry('needs_attention', {note: finding})), [{kind: 'key', label: 'Try again'}]);
});

test('a word in backticks in the note is shown as inline code, and the note stays text', () => {
  const html = cards.render(entry('needs_attention', {can_set_up: false,
    note: '`version` must be three numbers, not `<img src=x onerror=alert(1)>`.'}), {rows: true, esc});
  assert.match(html, /<code>version<\/code> must be three numbers, not <code>&lt;img src=x onerror=alert\(1\)(&gt;|>)<\/code>\./);
  assert.doesNotMatch(html, /`|<img/);
});

test('no set-up step for kind none, and sign-in says it is not available yet', () => {
  const none = entry('ready', {setup: {kind: 'none', fields: []}});
  assert.deepEqual(cards.steps(none), []);
  assert.equal(cards.note(none), null);
  for (const kind of ['sign-in']) {
    const item = entry('not_set_up', {setup: {kind, fields: []}});
    assert.deepEqual(cards.steps(item), []);
    assert.deepEqual(cards.note(item), {text: 'Setting this up from Qorqbot is not available yet.', tone: 'info'});
    const html = cards.render(item, {rows: true, esc});
    assert.doesNotMatch(html, /data-ext-form|data-ext-action|<img|href=/);
    assert.match(html, /Not set up/);
  }
});

const paired = (status, extra = {}) => entry(status, {id: 'linked', name: 'Linked', summary: 'Paired by a code.',
  setup: {kind: 'pairing', fields: []}, agents: [], ...extra});

test('a pairing card is set up from its card: Link a phone, Cancel while setting up, Try again, Disconnect when ready', () => {
  assert.deepEqual(cards.steps(paired('not_set_up')), [{kind: 'start', label: 'Link a phone'}]);
  assert.deepEqual(cards.steps(paired('setting_up')), [{kind: 'cancel', label: 'Cancel', quiet: true}]);
  assert.deepEqual(cards.steps(paired('needs_attention', {note: 'The code expired.'})), [{kind: 'start', label: 'Try again'}]);
  assert.deepEqual(cards.steps(paired('ready')), [{kind: 'disconnect', label: 'Disconnect', quiet: true}]);
  for (const status of ['unsupported', 'not_installed']) assert.deepEqual(cards.steps(paired(status)), []);
  // The server decides whether set-up can work, and nothing is offered while a change waits for the restart.
  assert.deepEqual(cards.steps(paired('not_set_up', {can_set_up: false})), []);
  assert.deepEqual(cards.steps(paired('ready', {restarting: true})), []);
  // Each step is a request the card knows.
  for (const step of ['not_set_up', 'setting_up', 'ready'].flatMap(status => cards.steps(paired(status))))
    assert.equal(typeof cards.request[step.kind], 'function', step.kind);
});

test('a pairing card shows its note and never the sentence that set-up is not available', () => {
  for (const status of ['not_set_up', 'setting_up', 'ready', 'needs_attention']) assert.equal(cards.note(paired(status)), null, status);
  assert.deepEqual(cards.note(paired('not_set_up', {note: 'The code was not scanned in time.'})),
    {text: 'The code was not scanned in time.', tone: 'info'});
  assert.deepEqual(cards.note(paired('needs_attention', {note: 'Linking did not finish.'})), {text: 'Linking did not finish.', tone: 'warn'});
  assert.deepEqual(cards.note(paired('setting_up', {note: 'Scan the code.'})), {text: 'Scan the code.', tone: 'warn'});
  for (const status of ['not_set_up', 'setting_up', 'ready', 'needs_attention', 'unsupported'])
    assert.doesNotMatch(cards.render(paired(status), {rows: true, esc}), /not available yet/, status);
});

test('a pairing card is drawn per status: the button, the code or the wait while setting up, and the word Linked when ready', () => {
  const blob = 'blob:http://qorqbot.test/1234';
  const notSetUp = cards.render(paired('not_set_up'), {rows: true, esc});
  assert.match(notSetUp, /data-ext-action="start" data-cx-id="linked">Link a phone</);
  assert.doesNotMatch(notSetUp, /<img|data-ext-pair|data-ext-linked|data-ext-form/);
  // Setting up: the code once there is one, otherwise a short line; Cancel either way.
  const waiting = cards.render(paired('setting_up'), {rows: true, esc});
  assert.match(waiting, /data-ext-pair-wait>Waiting for the code…</);
  assert.match(waiting, /data-ext-action="cancel"/);
  assert.doesNotMatch(waiting, /<img/);
  const shown = cards.render(paired('setting_up'), {rows: true, esc, image: blob});
  assert.match(shown, new RegExp(`<img class="cx-pair-code" data-ext-pair-image="linked" src="${blob}" alt="Code to scan with your phone"`));
  assert.doesNotMatch(shown, /Waiting for the code/);
  assert.match(cards.render(paired('setting_up'), {esc, image: blob}), /^<article class="cx-card" data-cx-card="linked"[\s\S]*<img /);
  // Only an object URL is ever put in the image; the code is never part of the entry.
  assert.doesNotMatch(cards.render(paired('setting_up'), {rows: true, esc, image: 'https://example.com/x.png'}), /<img|example\.com/);
  assert.doesNotMatch(cards.render(paired('setting_up'), {rows: true, esc, image: 'javascript:alert(1)'}), /<img|javascript/);
  // Ready: the word Linked, the generic chip, Disconnect, and no image whatever the page still holds.
  const ready = cards.render(paired('ready'), {rows: true, esc, image: blob});
  assert.match(ready, /data-ext-linked>Linked</);
  assert.match(ready, /<span class="cx-status" data-tone="ok">Ready<\/span>/);
  assert.match(ready, /data-ext-action="disconnect"/);
  assert.doesNotMatch(ready, /<img|Waiting for the code|Link a phone/);
  // Needs attention: Try again and the note.
  const failed = cards.render(paired('needs_attention', {note: 'The code expired.'}), {rows: true, esc, image: blob});
  assert.match(failed, /data-ext-action="start" data-cx-id="linked">Try again</);
  assert.match(failed, /The code expired\./);
  assert.doesNotMatch(failed, /<img|data-ext-linked/);
  // A card of another kind has none of it.
  assert.doesNotMatch(cards.render(entry('setting_up'), {rows: true, esc, image: blob}), /data-ext-pair|<img/);
  assert.equal(cards.linked(entry('ready')), null);
  assert.equal(cards.linked(paired('setting_up')), null);
  assert.equal(cards.linked(paired('ready')), 'Linked');
});

test('a pairing card reads its code and status again only while it is usable and setting up', () => {
  assert.equal(cards.pairingPolls(paired('setting_up')), true);
  for (const status of ['not_set_up', 'ready', 'needs_attention', 'unsupported', 'not_installed']) assert.equal(cards.pairingPolls(paired(status)), false, status);
  assert.equal(cards.pairingPolls(paired('setting_up', {restarting: true})), false);
  assert.equal(cards.pairingPolls(paired('setting_up', {can_set_up: false})), false);
  assert.equal(cards.pairingPolls(paired('setting_up', {setup: null})), false);
  for (const kind of ['key', 'sign-in', 'none']) assert.equal(cards.pairingPolls(entry('setting_up', {setup: {kind, fields: []}})), false, kind);
  assert.equal(cards.PAIRING_EVERY, 5000);
});

test('a sign-in or pairing extension shows the first paragraph of its guide instead of the sentence that the step is not here yet', () => {
  const intro = 'Ordubashy sets Google up when you ask him. You approve one card and sign in to Google yourself.';
  const item = (status, extra = {}) => entry(status, {setup: {kind: 'sign-in', fields: [], guide_intro: intro}, ...extra});
  assert.deepEqual(cards.note(item('not_set_up')), {text: intro, tone: 'info'});
  assert.deepEqual(cards.note(item('setting_up')), {text: intro, tone: 'info'});
  // a note of its own comes first, and a ready extension has none
  assert.deepEqual(cards.note(item('needs_attention', {note: 'Google needs attention.'})), {text: 'Google needs attention.', tone: 'warn'});
  assert.equal(cards.note(item('ready')), null);
  assert.deepEqual(cards.note(entry('not_set_up', {setup: {kind: 'pairing', fields: [], guide_intro: 'Scan the code.'}})),
    {text: 'Scan the code.', tone: 'info'});
  // with no guide the old sentence stays; a key extension never shows one
  assert.deepEqual(cards.note(entry('not_set_up', {setup: {kind: 'sign-in', fields: []}})),
    {text: 'Setting this up from Qorqbot is not available yet.', tone: 'info'});
  assert.equal(cards.note(entry('not_set_up', {setup: {kind: 'key', fields: [], guide_intro: intro}})), null);
  const html = cards.render(item('not_set_up'), {rows: true, esc});
  assert.match(html, /sign in to Google yourself/);
  assert.doesNotMatch(html, /not available yet|data-ext-form/);
});

test('a sign-in extension without a key form offers Disconnect when ready or needing attention and Cancel while setting up', () => {
  const item = status => entry(status, {setup: {kind: 'sign-in', fields: []}});
  assert.deepEqual(cards.steps(item('not_set_up')), []);
  assert.deepEqual(cards.steps(item('setting_up')), [{kind: 'cancel', label: 'Cancel', quiet: true}]);
  assert.deepEqual(cards.steps(item('ready')), [{kind: 'disconnect', label: 'Disconnect', quiet: true}]);
  assert.deepEqual(cards.steps(item('needs_attention')), [{kind: 'disconnect', label: 'Disconnect', quiet: true}]);
  for (const status of ['unsupported', 'not_installed']) assert.deepEqual(cards.steps(item(status)), [], status);
  assert.deepEqual(cards.steps(entry('ready', {setup: {kind: 'sign-in', fields: []}, can_set_up: false})), []);
  const html = cards.render(item('ready'), {rows: true, esc});
  assert.match(html, /data-ext-action="disconnect"/);
  assert.doesNotMatch(html, /data-ext-form/);
});

test('the card is drawn from the entry: name, summary, status, the fields form and one switch per agent', () => {
  const html = cards.render(entry('setting_up', {note: 'Waiting for the token.'}), {rows: true, esc});
  for (const text of ['Keyed', 'Tells its agents whether a token is saved.', 'Setting up', 'Waiting for the token.', 'Ordubashy', 'Researcher'])
    assert.ok(html.includes(text), text);
  assert.match(html, /<form class="cx-key" data-ext-form="keyed" hidden>/);
  assert.match(html, /type="password" name="token" autocomplete="off"/);
  assert.match(html, /type="text" name="account" autocomplete="off"/);
  assert.doesNotMatch(html, /value=/, 'nothing is filled in');
  assert.match(html, /data-agent-id="agent-1" checked>/);
  assert.match(html, /data-agent-id="agent-2">/);
  assert.match(html, /On once it is ready/);
  assert.doesNotMatch(cards.render(entry('ready'), {rows: true, esc}), /data-ext-form/, 'a set-up extension has no form');
  assert.match(cards.render(entry('ready'), {esc}), /^<article class="cx-card" data-cx-card="keyed" data-cx-contract/);
  assert.doesNotMatch(cards.render(entry('unsupported'), {rows: true, esc}), /data-ext-switch|data-ext-action|data-ext-form/);
  assert.match(cards.render(entry('ready', {name: '<b>', summary: '"x"'}), {rows: true, esc}), /&lt;b>.*&quot;x&quot;/s);
});

test('the requests follow the shapes of qorqut.extension_connections', () => {
  assert.equal(cards.path('keyed'), '/root/connections/keyed');
  assert.deepEqual(cards.request.start(), {action: 'start'});
  assert.deepEqual(cards.request.cancel(), {action: 'cancel'});
  assert.deepEqual(cards.request.disconnect(), {action: 'disconnect'});
  assert.deepEqual(cards.request.refresh(), {action: 'refresh'});
  assert.deepEqual(cards.request.accept({token: 't'}), {action: 'accept', values: {token: 't'}});
  assert.deepEqual(cards.request.switch('agent-1', false), {action: 'switch', agent_id: 'agent-1', on: false});
  const shapes = read('../app/qorqut/extension_connections.py');
  for (const action of ['start', 'accept', 'cancel', 'disconnect', 'switch']) assert.ok(shapes.includes(`{"action": "${action}"`), action);
});

test('the server takes the action refresh, which the pairing card repeats while it is setting up', () => {
  assert.match(read('../app/qorqut/extension_connections.py'), /ACTIONS = \([^)]*"refresh"/);
});

test('a downloadable extension offers the owner Install, Update and Remove from its offers, and shows the result', () => {
  assert.deepEqual(cards.downloads(entry('not_installed', {setup: null, offers: [{action: 'install', version: '1.0.0'}]})),
    [{kind: 'install', label: 'Install', version: '1.0.0'}]);
  assert.deepEqual(cards.downloads(entry('ready', {offers: [{action: 'update', version: '1.0.1'}, {action: 'remove'}]})),
    [{kind: 'update', label: 'Update to 1.0.1', version: '1.0.1'}, {kind: 'remove-choose', label: 'Remove', quiet: true}]);
  assert.deepEqual(cards.downloads(entry('ready')), []);
  const html = cards.render(entry('ready', {offers: [{action: 'remove'}], result: 'Installed Keyed 1.0.0. Qorqbot restarted.'}), {rows: true, esc});
  assert.match(html, /data-ext-result>Installed Keyed 1\.0\.0\. Qorqbot restarted\.</);
  assert.match(html, /<div class="cx-key" data-ext-remove="keyed" hidden>/);
  for (const label of ['Remove', 'Remove and delete its data', cards.REMOVE_AFTER]) assert.ok(html.includes(label), label);
  assert.doesNotMatch(cards.render(entry('ready'), {rows: true, esc}), /data-ext-remove|data-ext-result/);
  assert.deepEqual(cards.request.install('1.0.0'), {action: 'install', version: '1.0.0'});
  assert.deepEqual(cards.request.update('1.0.1'), {action: 'update', version: '1.0.1'});
  assert.deepEqual(cards.request.remove(), {action: 'remove', delete_data: false});
  assert.deepEqual(cards.request['remove-delete'](), {action: 'remove', delete_data: true});
  const shapes = read('../app/qorqut/extension_connections.py');
  for (const shape of ['{"action": "install", "version"', '{"action": "remove", "delete_data"']) assert.ok(shapes.includes(shape), shape);
});

test('a card whose change waits for the restart offers no set-up step and no switch', () => {
  const waiting = entry('ready', {can_set_up: true, restarting: true});
  assert.deepEqual([cards.steps(waiting), cards.switches(waiting)], [[], []]);
  assert.ok(cards.steps(entry('ready', {can_set_up: true})).length > 0);
});

test('the card script is loaded before the Connections panel', () => {
  const index = read('index.html');
  assert.ok(index.indexOf('/js/extension-cards.js') > 0 && index.indexOf('/js/extension-cards.js') < index.indexOf('/js/connectors.js'));
});

// The Connections panel drawn in a small stand-in for the page: every element a selector asks for is kept, so what the
// panel writes into it can be read back. Timers never fire and only the extensions list answers. `wire` runs in the same
// page just before the panel is mounted, so a test can register an extension's own panel first.
function drawPanel(source, connectors, options, wire) {
  class Element {
    constructor() { this.parts = new Map(); this.handlers = new Map(); this.innerHTML = ''; this.hidden = false; this.dataset = {};
      this.isConnected = true; this.disabled = false; }
    querySelector(selector) {
      if (selector.includes(':not([hidden])')) return null;
      if (!this.parts.has(selector)) this.parts.set(selector, new Element());
      return this.parts.get(selector);
    }
    querySelectorAll() { return []; }
    addEventListener(type, handler) { this.handlers.set(type, handler); }
    dispatchEvent() {}
    appendChild(child) { this.child = child; }
    replaceChildren(...nodes) { this.replaced = nodes; }
    setAttribute(name, value) { (this.attributes ||= {})[name] = value; }
  }
  const document = {createElement: () => new Element(), activeElement: null, visibilityState: 'visible', addEventListener() {},
    dispatchEvent() {}, body: new Element()};
  const container = Object.assign(new Element(), {ownerDocument: document});
  const context = vm.createContext({
    document,
    window: {addEventListener() {}},
    MutationObserver: class { observe() {} disconnect() {} },
    CustomEvent: class {},
    CSS: {escape: value => value},
    setTimeout: () => 0, clearTimeout() {},
    coreData: result => result,
    api: async route => route === '/root/connectors' ? {connectors: structuredClone(connectors), platform: 'linux'} : new Promise(() => {}),
    post: () => new Promise(() => {}),
  });
  vm.runInContext(`const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));`, context);
  vm.runInContext(read('js/extension-cards.js'), context);
  vm.runInContext(`${source}\n;globalThis.panel = connectorsPanel;`, context);
  wire?.(context);
  const panel = context.panel.mount(container, options);
  // The page keeps the panel's own controller (`reload`, `view`), which a test repaints the list through.
  const root = container.child;
  root.panel = panel;
  return root;
}
// A press on one of the panel's own buttons: the target answers the selectors connectors.js asks it about, and remembers
// the attributes it is given (`aria-expanded`).
function pressPanel(root, action, id) {
  const handler = root.handlers.get('click');
  assert.equal(typeof handler, 'function', 'the Connections panel listens for clicks');
  const button = {dataset: {extAction: action, cxId: id}, attributes: {},
    setAttribute(name, value) { this.attributes[name] = value; },
    closest: selector => selector === '[data-ext-action]' ? button : null};
  return handler({target: button});
}

test('an entry that is not a contract entry draws no card on the Connections panel', async () => {
  const other = {id: 'old', kind: 'extension', status: 'not_installed'};
  for (const options of [{}, {rows: true}]) {
    const drawn = drawPanel(read('js/connectors.js'), [other, entry('not_set_up')], options);
    await new Promise(resolve => setImmediate(resolve));
    const list = drawn.querySelector('[data-cx-list]').innerHTML;
    assert.doesNotMatch(list, /data-cx-card="old"/);
    assert.match(list, /data-cx-card="keyed"/);
  }
});

test('with no contract extension the Connections panel draws exactly as before', async t => {
  let before;
  try { before = execFileSync('git', ['show', 'origin/dev:qorqut-code/dashboard/js/connectors.js'], {cwd: __dirname, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore']}); }
  catch { t.skip('the version before is not available here'); return; }
  // No extension is written into the screen by hand any more, so the old and the new panel draw the same chrome and no card.
  const today = [];
  for (const options of [{}, {rows: true}, {rows: true, compact: true}]) {
    const [now, then] = [read('js/connectors.js'), before].map(source => drawPanel(source, today, options));
    await new Promise(resolve => setImmediate(resolve));
    // The same markup; only the blank lines where the old key field and WhatsApp's link block were drawn are gone.
    const flat = html => html.replace(/\s+/g, ' ');
    const list = root => flat(root.querySelector('[data-cx-list]').innerHTML);
    assert.equal(list(now), list(then));
    assert.equal(flat(now.innerHTML), flat(then.innerHTML));
    assert.equal(now.className, then.className);
  }
  // The same panel with a contract extension adds its card after today's.
  const keyed = drawPanel(read('js/connectors.js'), [...today, entry('not_set_up')], {rows: true});
  await new Promise(resolve => setImmediate(resolve));
  assert.match(keyed.querySelector('[data-cx-list]').innerHTML, /data-cx-contract/);
});

test('a pairing extension that lists its values takes them on the card before its code', () => {
  const pairingFields = [{id: 'bot_token', label: 'Bot token from @BotFather', secret: true}];
  const withFields = (status, extra = {}) => entry(status, {id: 'linked', name: 'Linked', summary: 'Paired by a code.',
    setup: {kind: 'pairing', fields: pairingFields}, agents: [], ...extra});
  // Not set up: the same form a key types into, opened by "Set up", and Link a phone for values given another way.
  const notSetUp = withFields('not_set_up');
  assert.deepEqual(cards.steps(notSetUp), [{kind: 'key', label: 'Set up'}, {kind: 'start', label: 'Link a phone', quiet: true}]);
  // "Set up" opens the form (connectors.js), and Link a phone is the pairing request the card knows.
  assert.equal(typeof cards.request['start'], 'function');
  const html = cards.render(notSetUp, {rows: true, esc});
  assert.match(html, /<form class="cx-key" data-ext-form="linked" hidden>/);
  assert.match(html, /<input type="password" name="bot_token"/);
  assert.match(html, /Bot token from @BotFather/);
  assert.doesNotMatch(html, /data-ext-pair|<img/);
  // Once the values are saved the card waits for the code and shows no form; ready and needs attention show none either.
  assert.deepEqual(cards.steps(withFields('setting_up')), [{kind: 'cancel', label: 'Cancel', quiet: true}]);
  for (const status of ['setting_up', 'ready', 'needs_attention']) {
    assert.doesNotMatch(cards.render(withFields(status), {rows: true, esc, image: 'blob:http://qorqbot.test/1'}), /data-ext-form/, status);
  }
  // A pairing card without fields is drawn exactly as before.
  assert.deepEqual(cards.steps(paired('not_set_up')), [{kind: 'start', label: 'Link a phone'}]);
  assert.doesNotMatch(cards.render(paired('not_set_up'), {rows: true, esc}), /data-ext-form/);
});

test('a pairing that links shows one "Open in Telegram" link while it is setting up, and nothing else', () => {
  const address = 'https://t.me/example_bot?start=abc123';
  const withLink = (status, extra = {}) => paired(status, {...extra, setup: {kind: 'pairing', fields: [], link: address}});
  const html = cards.render(withLink('setting_up'), {rows: true, esc});
  assert.equal((html.match(/<a /g) || []).length, 1, html);
  assert.match(html, /<a class="cx-pair-link" data-ext-pair-link="linked" href="https:\/\/t\.me\/example_bot\?start=abc123" target="_blank" rel="noopener noreferrer">Open in Telegram<\/a>/);
  assert.match(html, /Open this link on the device that has Telegram and press Start\./);
  // The address is in the link only: the line beside it says what to do, and no code is waited for.
  assert.doesNotMatch(html, /data-ext-pair-wait/);
  assert.doesNotMatch(html, new RegExp(`>${address.replace(/[.?/]/g, character => '\\' + character)}<`));
  // Only the refresh answer carries it, so a card that is not setting up draws none.
  for (const status of ['not_set_up', 'ready', 'needs_attention']) {
    assert.doesNotMatch(cards.render(withLink(status), {rows: true, esc}), /cx-pair-link/, status);
  }
  // Only an http(s) address is ever made a link; anything else draws nothing at all.
  for (const bad of ['javascript:alert(1)', 't.me/x', '', 'ftp://t.me/x']) {
    const drawn = cards.render(paired('setting_up', {setup: {kind: 'pairing', fields: [], link: bad}}), {rows: true, esc});
    assert.doesNotMatch(drawn, /cx-pair-link|href=/, bad);
    assert.match(drawn, /data-ext-pair-wait/, bad);
  }
  // A card of another kind never draws it.
  assert.doesNotMatch(cards.render(entry('setting_up', {setup: {kind: 'key', fields: [], link: address}}), {rows: true, esc}), /cx-pair-link/);
});

// An extension may draw a panel of its own on its card (WhatsApp's "Chat privacy"): one more button with the panel's
// label on a ready card, and the box the panel opens in. Every other card is drawn as before.
test('a ready card offers its extension\'s own panel, and only a card that is ready', () => {
  const before = cards.render(entry('ready'), {rows: true, esc});
  assert.doesNotMatch(before, /data-ext-action="panel"|data-ext-panel/, 'no extension registered a panel yet');
  const mount = () => {};
  cards.registerConnectionPanel('whatsapp', {label: 'Chat privacy', mount});
  const ready = {...entry('ready'), id: 'whatsapp', name: 'WhatsApp'};
  const html = cards.render(ready, {rows: true, esc});
  assert.match(html, /<button type="button" class="" data-ext-action="panel" data-cx-id="whatsapp" aria-expanded="false">Chat privacy<\/button>/);
  assert.match(html, /<div class="cx-ext-panel" data-ext-panel="whatsapp" hidden><\/div>/);
  assert.equal(cards.connectionPanel('whatsapp').mount, mount);
  assert.deepEqual(cards.panelStep(ready), {kind: 'panel', label: 'Chat privacy'});
  assert.equal(cards.connectionPanel('keyed'), null);
  // Another extension's ready card, and every card of an extension that is not ready, are drawn exactly as before.
  assert.equal(cards.render(entry('ready'), {rows: true, esc}), before);
  for (const status of ['not_set_up', 'setting_up', 'needs_attention', 'unsupported', 'not_installed']) {
    const item = {...entry(status), id: 'whatsapp'};
    assert.equal(cards.panelStep(item), null, status);
    assert.doesNotMatch(cards.render(item, {rows: true, esc}), /data-ext-action="panel"|data-ext-panel/, status);
  }
  // The label is the extension's text and is escaped like everything else the card shows.
  cards.registerConnectionPanel('quoted', {label: '"x" & <b>', mount});
  assert.match(cards.render({...entry('ready'), id: 'quoted'}, {rows: true, esc}), /&quot;x&quot; &amp; &lt;b>/);
  // One panel per extension, and only a usable shape.
  assert.throws(() => cards.registerConnectionPanel('whatsapp', {label: 'Again', mount}), /Invalid or duplicate/);
  for (const bad of [[undefined, {label: 'x', mount}], ['Bad Id', {label: 'x', mount}], ['good', {label: '', mount}],
    ['good', {label: 'x'}], ['good', null]])
    assert.throws(() => cards.registerConnectionPanel(...bad), /Invalid or duplicate/, bad[0]);
});

test('the panel button mounts the extension\'s panel inside the card, and closes and opens it again', async () => {
  const whatsapp = {id: 'whatsapp', kind: 'contract', name: 'WhatsApp', summary: 'Ordubashy reads your chats.', status: 'ready',
    note: null, can_set_up: true, restarting: false, setup: {kind: 'pairing', fields: []}, agents: [], offers: []};
  // The extension's own asset registers the panel in the page before the card is drawn.
  let page;
  const drawn = drawPanel(read('js/connectors.js'), [whatsapp], {rows: true}, context => {
    page = context;
    vm.runInContext(`window.registerConnectionPanel('whatsapp', {label: 'Chat privacy',
      mount: (container, helpers) => { globalThis.mounted = {container, helpers}; }});`, context);
  });
  await new Promise(resolve => setImmediate(resolve));
  assert.match(drawn.querySelector('[data-cx-list]').innerHTML,
    /data-ext-action="panel" data-cx-id="whatsapp" aria-expanded="false">Chat privacy</);
  const box = drawn.querySelector('[data-ext-panel="whatsapp"]');
  // The card drew the panel's box hidden (above); this stand-in does not read markup, so its state is set here.
  box.hidden = true;
  await pressPanel(drawn, 'panel', 'whatsapp');
  await new Promise(resolve => setImmediate(resolve));
  // The mount gets the card's own box and the dashboard's requests: the panel is drawn there.
  const mounted = vm.runInContext('globalThis.mounted', page);
  assert.equal(mounted.container, box);
  assert.equal(mounted.helpers.post, page.post);
  assert.equal(mounted.helpers.coreData, page.coreData);
  assert.equal(mounted.helpers.esc, vm.runInContext('esc', page));
  assert.equal(box.hidden, false);
  assert.deepEqual(box.replaced, [], 'the box is emptied before the panel is drawn');
  // Pressing the button again closes it; pressing it once more opens it freshly.
  await pressPanel(drawn, 'panel', 'whatsapp');
  assert.equal(box.hidden, true);
  await pressPanel(drawn, 'panel', 'whatsapp');
  assert.equal(box.hidden, false);
  assert.deepEqual(box.replaced, []);
  // A card whose extension registered no panel has none of it.
  const plain = drawPanel(read('js/connectors.js'), [entry('ready')], {rows: true});
  await new Promise(resolve => setImmediate(resolve));
  assert.doesNotMatch(plain.querySelector('[data-cx-list]').innerHTML, /data-ext-action="panel"|data-ext-panel/);
});

test('an open panel survives a repaint of the card, and its mount runs only when it is opened', async () => {
  const whatsapp = {id: 'whatsapp', kind: 'contract', name: 'WhatsApp', summary: 'Ordubashy reads your chats.', status: 'ready',
    note: null, can_set_up: true, restarting: false, setup: {kind: 'pairing', fields: []}, agents: [], offers: []};
  let page;
  const drawn = drawPanel(read('js/connectors.js'), [whatsapp], {rows: true}, context => {
    page = context;
    // The extension's panel counts its mounts and writes something into its box to be found again.
    vm.runInContext(`window.registerConnectionPanel('whatsapp', {label: 'Chat privacy', mount: container => {
      globalThis.mounts = (globalThis.mounts || 0) + 1; container.innerHTML = '<p>kept</p>'; }});`, context);
  });
  await new Promise(resolve => setImmediate(resolve));
  const box = drawn.querySelector('[data-ext-panel="whatsapp"]');
  // The card drew the panel's box hidden (the Connections panel is opened first below); the stand-in does not read markup.
  box.hidden = true;
  await pressPanel(drawn, 'panel', 'whatsapp');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(vm.runInContext('globalThis.mounts', page), 1);
  assert.equal(box.innerHTML, '<p>kept</p>');
  // The list is painted again (the Connections panel reads it again on focus): the open panel keeps its node and content.
  await drawn.panel.reload();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(vm.runInContext('globalThis.mounts', page), 1, 'the open panel is not mounted again');
  assert.equal(box.hidden, false);
  assert.equal(box.innerHTML, '<p>kept</p>');
  // Closing it and opening it again is a new open: the panel is mounted once more, from scratch.
  await pressPanel(drawn, 'panel', 'whatsapp');
  assert.equal(box.hidden, true);
  await pressPanel(drawn, 'panel', 'whatsapp');
  assert.equal(vm.runInContext('globalThis.mounts', page), 2);
});
