// Signing in as a second way to set up a key extension (`setup.sign_in`): the card offers "Sign in" and "Paste a key", the
// sign-in leaves the page and comes back with `?code=`, and only the tab that started it finishes it.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const cards = require('../js/extension-cards.js');

const esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
const read = file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8');
const entry = (status, extra = {}) => ({id: 'keyed', kind: 'contract', name: 'Keyed', summary: 'Signs in or takes a token.',
  version: '1.0.0', delivery: 'built-in', status, note: null, can_set_up: true, restarting: false,
  setup: {kind: 'key', sign_in: true, fields: [{id: 'token', label: 'Token', secret: true}]},
  agents: [], offers: [], ...extra});

test('a sign-in card offers Sign in and Paste a key, and Disconnect once it is ready', () => {
  assert.deepEqual(cards.steps(entry('not_set_up')),
    [{kind: 'sign-in', label: 'Sign in'}, {kind: 'key', label: 'Paste a key', quiet: true}]);
  assert.deepEqual(cards.steps(entry('setting_up')),
    [{kind: 'sign-in', label: 'Sign in'}, {kind: 'key', label: 'Paste a key', quiet: true}, {kind: 'cancel', label: 'Cancel', quiet: true}]);
  assert.deepEqual(cards.steps(entry('needs_attention', {note: 'Keyed did not accept this token.'})),
    [{kind: 'sign-in', label: 'Sign in'}, {kind: 'key', label: 'Paste a key', quiet: true}]);
  assert.deepEqual(cards.steps(entry('ready')), [{kind: 'disconnect', label: 'Disconnect', quiet: true}]);
  for (const status of ['unsupported', 'not_installed']) assert.deepEqual(cards.steps(entry(status, {can_set_up: false})), []);
  assert.deepEqual(cards.steps(entry('not_set_up', {restarting: true})), []);
});

test('the card draws both actions and the form that Paste a key opens', () => {
  for (const rows of [true, false]) {
    const html = cards.render(entry('not_set_up'), {rows, esc});
    assert.match(html, /<button type="button" class="" data-ext-action="sign-in" data-cx-id="keyed">Sign in<\/button>/);
    assert.match(html, /<button type="button" class="quiet" data-ext-action="key" data-cx-id="keyed">Paste a key<\/button>/);
    assert.match(html, /<form class="cx-key" data-ext-form="keyed" hidden>/);
    assert.match(html, /type="password" name="token"/);
  }
  const ready = cards.render(entry('ready'), {rows: true, esc});
  assert.doesNotMatch(ready, /data-ext-action="sign-in"|Paste a key|data-ext-form/);
});

test('a key card without sign_in is drawn as before, and a card that is not a key never offers it', () => {
  const plain = entry('not_set_up', {setup: {kind: 'key', fields: [{id: 'token', label: 'Token', secret: true}]}});
  assert.deepEqual(cards.steps(plain), [{kind: 'key', label: 'Set up'}]);
  assert.doesNotMatch(cards.render(plain, {rows: true, esc}), /sign-in|Sign in|Paste a key/);
  const pairing = entry('not_set_up', {setup: {kind: 'pairing', sign_in: true, fields: []}});
  assert.deepEqual(cards.steps(pairing), [{kind: 'start', label: 'Link a phone'}], 'only its own step, never Sign in');
  assert.doesNotMatch(cards.render(pairing, {rows: true, esc}), /sign-in|Sign in|Paste a key/);
});

test('the requests follow the shapes of qorqut.extension_connections', () => {
  assert.deepEqual(cards.request.signIn(), {action: 'sign_in'});
  assert.deepEqual(cards.request.signInFinish('a-code-from-the-service'),
    {action: 'sign_in_finish', values: {code: 'a-code-from-the-service'}});
  const shapes = read('../app/qorqut/extension_connections.py');
  for (const shape of ['{"action": "sign_in"}', '{"action": "sign_in_finish", "values": {"code"']) assert.ok(shapes.includes(shape), shape);
});

// The cards script run in a small stand-in for the page: the address, the session storage and the requests it makes.
function page({address, flag, answer} = {}) {
  const log = {posts: [], replaced: [], assigned: [], events: [], order: []};
  const storage = new Map(flag ? [['qorqut-sign-in', flag]] : []);
  const context = vm.createContext({
    URL, CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    window: {location: {href: address || 'https://dashboard.example.test:1096/', assign: url => log.assigned.push(url)},
      history: {state: {s: 1}, replaceState: (...args) => { log.order.push('replace'); log.replaced.push(args); }}},
    document: {dispatchEvent: event => log.events.push(event)},
    sessionStorage: {getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value)),
      removeItem: key => storage.delete(key)},
    coreData: value => value,
    post: async (route, body) => { log.order.push('post'); log.posts.push([route, body]); return typeof answer === 'function' ? answer(route, body) : answer; },
  });
  vm.runInContext(read('js/extension-cards.js'), context);
  return {context, log, storage, cards: vm.runInContext('extensionCards', context)};
}
const settled = () => new Promise(resolve => setImmediate(resolve));
// What the script made in its own context is compared as data: its objects have another prototype than the test's.
const plain = value => JSON.parse(JSON.stringify(value ?? null));

test('Sign in posts the action, keeps the extension id for this tab and goes to the service', async () => {
  const opened = 'https://service.example.test/auth?callback=https%3A%2F%2Fdashboard.example.test%3A1096%2F';
  const {log, storage, cards: loaded} = page({answer: {id: 'keyed', status: 'setting_up', open_url: opened}});
  await loaded.startSignIn('keyed');
  assert.deepEqual(plain(log.posts), [['/root/connections/keyed', {action: 'sign_in'}]]);
  assert.equal(storage.get('qorqut-sign-in'), 'keyed');
  assert.deepEqual(plain(log.assigned), [opened]);
});

test('an answer without an address that a browser can open leaves the page where it is and keeps no flag', async () => {
  for (const open_url of [undefined, '', 5, 'javascript:alert(1)', '//service.example.test/x', 'data:text/html,x']) {
    const {log, storage, cards: loaded} = page({answer: {id: 'keyed', status: 'setting_up', open_url}});
    await assert.rejects(() => loaded.startSignIn('keyed'));
    assert.deepEqual(plain(log.assigned), []);
    assert.equal(storage.has('qorqut-sign-in'), false);
  }
});

test('back from the service the tab that signed in removes code and state from the address and finishes once', async () => {
  const {log, storage} = page({flag: 'keyed', address: 'https://dashboard.example.test:1096/focus?code=abc12345def&state=xyz&keep=1#top',
    answer: {id: 'keyed', status: 'ready'}});
  await settled();
  assert.deepEqual(plain(log.replaced), [[{s: 1}, '', '/focus?keep=1#top']]);
  assert.equal(storage.has('qorqut-sign-in'), false);
  assert.deepEqual(plain(log.posts), [['/root/connections/keyed', {action: 'sign_in_finish', values: {code: 'abc12345def'}}]]);
  assert.equal(log.events.length, 1);
  assert.deepEqual(plain(log.events[0].detail), {id: 'keyed', entry: {id: 'keyed', status: 'ready'}});
});

test('the address is cleaned before the request is made, so a failed finish cannot leave the code in it', async () => {
  const {log, cards: loaded} = page({flag: 'keyed', address: 'https://dashboard.example.test:1096/?code=abc12345def&state=xyz',
    answer: () => { throw new Error('This sign-in has expired. Start it again.'); }});
  await settled();
  assert.deepEqual(plain(log.order), ['replace', 'post']);
  assert.deepEqual(plain(log.events[0].detail), {id: 'keyed', failure: 'This sign-in has expired. Start it again.'});
  assert.deepEqual(plain(loaded.takeSignInResult()), {id: 'keyed', failure: 'This sign-in has expired. Start it again.'});
  assert.equal(loaded.takeSignInResult(), null, 'a result is shown once');
});

test('a tab that did not start a sign-in does nothing, whatever the address holds', async () => {
  const {log, storage} = page({address: 'https://dashboard.example.test:1096/?code=abc12345def&state=xyz', answer: {}});
  await settled();
  assert.deepEqual(plain([log.posts, log.replaced, log.assigned, log.events]), [[], [], [], []]);
  assert.equal(storage.size, 0);
});

test('a tab that started a sign-in and is not back from the service yet keeps waiting', async () => {
  const {log, storage} = page({flag: 'keyed', address: 'https://dashboard.example.test:1096/?keep=1', answer: {}});
  await settled();
  assert.deepEqual(plain([log.posts, log.replaced, log.events]), [[], [], []]);
  assert.equal(storage.get('qorqut-sign-in'), 'keyed');
});

test('the script does nothing when it is loaded without a page', () => {
  assert.equal(typeof cards.startSignIn, 'function');
  assert.equal(cards.takeSignInResult(), null);
});

test('the panel starts a sign-in from its button, shows the result on the card and reads the list again', () => {
  const panel = read('js/connectors.js');
  assert.match(panel, /extAction\.dataset\.extAction === 'sign-in'/);
  assert.match(panel, /extensionCards\.startSignIn\(id\)/);
  assert.match(panel, /extension-sign-in-finished/);
  assert.match(panel, /extensionCards\.takeSignInResult\(\)/);
});
