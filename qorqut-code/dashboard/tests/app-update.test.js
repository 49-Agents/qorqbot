'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8');
global.esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
global.safeLinkUrl = value => /^https?:\/\//.test(value) ? value : null;
global.ageText = require('../js/relative-time.js').ageText;
const update = require('../js/app-update.js');

const available = {version: '1.8.0', notes_url: 'https://example.test/notes', url: 'https://example.test/download'};
const view = (phase = 'idle', extra = {}) => ({supported: true, installed: '1.7.0', available, phase,
  progress: null, message: null, last: null, ...extra});
const result = ok => ({version: '1.8.0', from: '1.7.0', ok, message: ok ? null : 'The update could not finish.', steps: []});
const install = steps => ({supported: true, phase: 'installing', install: {version: '1.8.0', state: 'running', steps}});
const offline = () => Object.assign(new Error('unavailable'), {code: 'network_unavailable'});

function clock() {
  let time = 0, id = 0;
  const timers = new Map();
  return {now: () => time, schedule: (fn, delay) => { const next = ++id; timers.set(next, {fn, at: time + delay, delay}); return next; },
    cancel: key => timers.delete(key), pending: () => [...timers.values()],
    async tick(ms = 1000) {
      time += ms;
      const due = [...timers.entries()].find(([, item]) => item.at <= time);
      if (due) { timers.delete(due[0]); await due[1].fn(); }
    }};
}

async function wholeRun(ok) {
  const timer = clock(), observed = [], actions = [], reloads = [];
  const replies = [view(), view('downloading', {progress: 25}), view('downloading', {progress: 82}), view('verifying'), view('ready'),
    offline(), offline(), offline(), install([{id: 'stop', state: 'running'}]),
    install([{id: 'stop', state: 'done'}, {id: 'unpack', state: 'running'}]), offline(), offline(), view('idle', {last: result(ok)})];
  const ctl = update.controller({now: timer.now, schedule: timer.schedule, cancel: timer.cancel,
    read: async () => { const next = replies.shift(); assert.ok(next, 'unexpected read'); if (next instanceof Error) throw next; return next; },
    act: async action => { actions.push(action); return action === 'download' ? view('downloading', {progress: 0}) : view('restarting'); },
    reload: () => reloads.push('reload'),
    onChange: state => observed.push({phase: state.view?.phase, error: state.error, updating: state.updating})});
  await ctl.refresh();
  assert.equal(ctl.state.view.phase, 'idle');
  await ctl.run('download');
  for (let i = 0; i < 4; i++) {
    assert.equal(timer.pending()[0].delay, 1000);
    await timer.tick();
  }
  assert.equal(ctl.state.view.phase, 'ready');
  assert.equal(timer.pending().length, 0);
  await ctl.run('restart');
  assert.equal(ctl.state.updating, true);
  for (let i = 0; i < 8; i++) await timer.tick();
  assert.deepEqual(actions, ['download', 'restart']);
  assert.equal(replies.length, 0);
  assert.ok(observed.every(state => !state.error));
  assert.deepEqual(reloads, ok ? ['reload'] : []);
  assert.equal(timer.pending().length, 0);
  if (!ok) {
    assert.equal(ctl.state.updating, false);
    assert.match(update.rowHtml(update.rowState(ctl.state.view)), /The update to 1\.8\.0 was not installed\. The update could not finish\./);
  }
  ctl.stop();
}

test('the whole download and update tolerates gaps and reloads once on success', async () => wholeRun(true));
test('a failed update closes the card and shows the result', async () => wholeRun(false));

test('every About row state has the specified text and action', () => {
  const cases = [
    [view('idle', {available: null}), 'Not checked for updates yet.', 'check', 'Check now'],
    [view('idle', {available: null, checked: {at: Date.now() / 1000 - 2 * 3600 - 60, failed: false}}), 'Up to date, checked 2 hours ago.', 'check', 'Check now'],
    [view('idle', {available: null, checked: {at: null, failed: true}}), 'Couldn’t check for updates.', 'check', 'Check now'],
    [view('idle', {available: null, checked: {at: Date.now() / 1000 - 3 * 86400 - 60, failed: true}}), 'Couldn’t check for updates. The last check was 3 days ago.', 'check', 'Check now'],
    [view(), 'Qorqbot 1.8.0 is available.', 'download', 'Download update'],
    [view('downloading', {progress: 42}), 'Downloading Qorqbot 1.8.0…', 'cancel', 'Cancel'],
    [view('verifying'), 'Checking the download…', null, ''],
    [view('ready'), 'Qorqbot 1.8.0 is ready to install. Qorqbot restarts and is away for a few minutes. Agents stop and start again when you next message them.', 'restart', 'Restart and update'],
    [view('failed', {message: 'The download stopped.'}), 'The download stopped.', 'download', 'Try again'],
    [view('idle', {last: result(false)}), 'The update to 1.8.0 was not installed. The update could not finish.', 'dismiss', 'OK'],
    [view('idle', {last: result(true)}), 'Qorqbot was updated to 1.8.0.', 'dismiss', 'OK'],
  ];
  for (const [input, text, action, label] of cases) {
    const row = update.rowState(input), html = update.rowHtml(row);
    assert.equal(row.text, text); assert.equal(row.action, action); assert.equal(row.label, label);
    assert.ok(html.includes(global.esc(text)));
    if (action) assert.ok(html.includes(`data-update-action="${action}"`));
  }
  const idle = update.rowHtml(update.rowState(view()));
  assert.match(idle, /href="https:\/\/example\.test\/notes" target="_blank" rel="noopener noreferrer">What's new<\/a>/);
  assert.match(update.rowHtml(update.rowState(view('downloading', {progress: 42}))), /aria-valuenow="42"[\s\S]*42%/);
  const checking = update.rowHtml(update.rowState(view('verifying')));
  assert.match(checking, /is-indeterminate/); assert.doesNotMatch(checking, /aria-valuenow/);
  assert.equal(update.rowHtml(update.rowState({supported: false})), '');
});

test('a refused action puts the server message in the row', async () => {
  const ctl = update.controller({read: async () => view(), act: async () => {
    throw Object.assign(new Error('Other message.'), {serverMessage: 'There is not enough space.'});
  }});
  await ctl.refresh(); await ctl.run('download');
  assert.equal(ctl.state.error, 'There is not enough space.');
  assert.match(update.rowHtml(update.rowState(ctl.state.view, ctl.state)), /There is not enough space\./);
  ctl.stop();
});

test('a lost restart answer keeps polling until the update succeeds', async () => {
  const timer = clock(), seen = [], reloads = [], replies = [view('ready'),
    install([{id: 'stop', state: 'running'}]), view('idle', {last: result(true)})];
  const ctl = update.controller({read: async () => replies.shift(), act: async () => { throw offline(); },
    now: timer.now, schedule: timer.schedule, cancel: timer.cancel, reload: () => reloads.push('reload'),
    onChange: state => seen.push({error: state.error, updating: state.updating})});
  await ctl.refresh(); await ctl.run('restart');
  assert.equal(ctl.state.updating, true); assert.equal(ctl.state.error, '');
  assert.equal(timer.pending()[0].delay, 1000);
  await timer.tick(); assert.equal(ctl.state.view.phase, 'installing');
  await timer.tick();
  assert.deepEqual(reloads, ['reload']); assert.ok(seen.every(state => !state.error));
  assert.equal(timer.pending().length, 0); ctl.stop();
});

test('a confirmed restart refusal closes the card and shows the server message', async () => {
  const timer = clock(), ctl = update.controller({read: async () => view('ready'),
    act: async () => { throw Object.assign(new Error('Refused.'), {code: 'validation_error', httpStatus: 409, serverMessage: 'Please try again later.'}); },
    now: timer.now, schedule: timer.schedule, cancel: timer.cancel});
  await ctl.refresh(); await ctl.run('restart');
  assert.equal(ctl.state.updating, false); assert.equal(ctl.state.error, 'Please try again later.');
  assert.match(update.rowHtml(update.rowState(ctl.state.view, ctl.state)), /Please try again later\./);
  assert.equal(timer.pending().length, 0); ctl.stop();
});

test('unreadable and unavailable restart answers keep the card and its delay timer', async () => {
  const errors = [new Error('unavailable'), offline(),
    Object.assign(new Error('unreadable'), {code: 'invalid_response', httpStatus: 400, serverMessage: ''}),
    Object.assign(new Error('server unavailable'), {code: 'server_error', httpStatus: 503, serverMessage: ''}),
    Object.assign(new Error('updating'), {code: 'updating', httpStatus: 400, serverMessage: ''})];
  for (const error of errors) {
    const timer = clock();
    let first = true;
    const ctl = update.controller({read: async () => { if (first) { first = false; return view('ready'); } throw offline(); },
      act: async () => { throw error; }, now: timer.now, schedule: timer.schedule, cancel: timer.cancel});
    await ctl.refresh(); await ctl.run('restart');
    assert.equal(ctl.state.updating, true); assert.equal(ctl.state.error, '');
    await timer.tick(15 * 60 * 1000);
    assert.equal(ctl.state.stalled, true); assert.equal(ctl.state.error, '');
    assert.equal(timer.pending()[0].delay, 1000); ctl.stop();
  }
});

test('the step list keeps every known label, state and mark', () => {
  const labels = ['Closing agent sessions', 'Unpacking the new version', 'Checking the package', 'Switching to the new version',
    'Setting up', 'Backing up your data', 'Updating the database', 'Updating agent instructions', 'Updating agents',
    'Checking that everything opens', 'Starting Qorqbot'];
  const ids = ['stop', 'unpack', 'check', 'switch', 'setup', 'backup', 'database', 'instructions', 'agents', 'verify', 'start'];
  const raw = [{id: 'stop', state: 'pending'}, {id: 'unpack', state: 'running'}, {id: 'check', state: 'done'},
    {id: 'switch', state: 'failed'}, {id: 'setup', state: 'skipped'}, {id: 'unknown', state: 'done'}];
  const state = {view: install(raw), version: '1.8.0', stalled: false};
  const steps = update.steps(state.view), html = update.cardHtml(state);
  assert.deepEqual(steps.map(step => step.id), ids); assert.deepEqual(steps.map(step => step.label), labels);
  assert.deepEqual(steps.map(step => step.state), ['pending', 'running', 'done', 'failed', 'skipped', ...Array(6).fill('pending')]);
  for (const mark of ['○', '◌', '✓', '×', '–']) assert.ok(html.includes(mark));
  for (const label of labels) assert.ok(html.includes(label));
  assert.ok(!html.includes('unknown'));
  const restarting = update.cardHtml({view: view('restarting'), version: '1.8.0', stalled: false});
  assert.match(restarting, /Restarting…/);
  assert.equal((restarting.match(/data-state="pending"/g) || []).length, 11);
});

test('the delayed line appears after 15 minutes with no change and clears when progress changes', async () => {
  const timer = clock();
  let reply = view('restarting');
  const ctl = update.controller({read: async () => reply, now: timer.now, schedule: timer.schedule, cancel: timer.cancel});
  await ctl.refresh();
  await timer.tick(15 * 60 * 1000 - 1);
  assert.equal(ctl.state.stalled, false);
  await timer.tick(1000);
  assert.equal(ctl.state.stalled, true);
  assert.match(update.cardHtml(ctl.state), /This is taking longer than expected\. Look at the Qorqbot window, or start Qorqbot again\./);
  reply = install([{id: 'stop', state: 'running'}]);
  await timer.tick();
  assert.equal(ctl.state.stalled, false);
  ctl.stop();
});

test('a restart that runs no update closes the card', async () => {
  const ctl = update.controller({read: async () => view('restarting'), act: async () => view('idle'), schedule: () => 1, cancel: () => {}});
  await ctl.refresh(); assert.equal(ctl.state.updating, true);
  await ctl.run('dismiss'); assert.equal(ctl.state.updating, false); ctl.stop();
});

test('a stale read cannot undo a newer action', async () => {
  let finish;
  const ctl = update.controller({read: () => new Promise(resolve => { finish = resolve; }), act: async () => view('downloading', {progress: 0}), schedule: () => 1, cancel: () => {}});
  ctl.state.view = view();
  const reading = ctl.refresh(); await ctl.run('download'); finish(view()); await reading;
  assert.equal(ctl.state.view.phase, 'downloading'); ctl.stop();
});

test('the route and action use the core envelope', async () => {
  const calls = [];
  global.api = async url => { calls.push([url]); return {data: view()}; };
  global.post = async (url, body) => { calls.push([url, body]); return {data: view()}; };
  global.coreData = reply => reply.data;
  try {
    await update.read(); await update.act('cancel');
    assert.deepEqual(calls, [['/root/app-update'], ['/root/app-update', {action: 'cancel'}]]);
  } finally { delete global.api; delete global.post; delete global.coreData; }
});

class FakeElement {
  constructor(doc, tag) { this.doc = doc; this.tag = tag; this.children = []; this.parent = null; this.inert = false; this.listeners = {}; this.html = ''; }
  get isConnected() { let node = this; while (node.parent) node = node.parent; return node === this.doc.body; }
  append(child) { child.parent = this; this.children.push(child); }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(child => child !== this); this.parent = null; }
  set innerHTML(value) { this.html = value; if (value.startsWith('<section')) { this.section = new FakeElement(this.doc, 'section'); this.section.parent = this; } }
  get innerHTML() { return this.html; }
  querySelector(selector) { return selector === 'section' ? this.section : null; }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  focus() { this.doc.activeElement = this; }
}
function freshPage(replies, timer = clock()) {
  const doc = {activeElement: null}, notes = [], posts = [];
  doc.body = new FakeElement(doc, 'body'); doc.createElement = tag => new FakeElement(doc, tag);
  const main = doc.createElement('main'); doc.body.append(main); doc.activeElement = main;
  const context = {module: {exports: {}}, document: doc, esc: global.esc, safeLinkUrl: global.safeLinkUrl,
    coreData: body => body.data, notify: note => notes.push(note), location: {reload: () => {}},
    api: async () => ({data: replies.shift()}), post: async (url, body) => { posts.push([url, body.action]); return {data: view()}; },
    setTimeout: timer.schedule, clearTimeout: timer.cancel};
  vm.runInNewContext(source('js/app-update.js'), context);
  return {app: context.module.exports, doc, main, notes, posts, timer};
}

test('startup announces the last result once and OK dismisses it', async () => {
  for (const ok of [true, false]) {
    const page = freshPage([view('idle', {last: result(ok)})]);
    await page.app.start(); await page.app.start();
    assert.equal(page.notes.length, 1); assert.equal(page.notes[0].sub, 'Update');
    assert.equal(page.notes[0].text, ok ? 'Qorqbot was updated to 1.8.0.' : 'The update to 1.8.0 was not installed. The update could not finish.');
    assert.equal(page.notes[0].actions[0].label, 'OK'); await page.notes[0].actions[0].run();
    assert.deepEqual(page.posts, [['/root/app-update', 'dismiss']]);
  }
});

test('startup in restarting shows the card and a failed result returns to the row', async () => {
  const page = freshPage([view('restarting'), install([{id: 'stop', state: 'running'}]), view('idle', {last: result(false)})]);
  const host = page.doc.createElement('div'); page.main.append(host); page.app.mount(host);
  await page.app.start();
  assert.equal(page.doc.body.children.length, 2); assert.equal(page.main.inert, true);
  const section = page.doc.body.children[1].querySelector('section');
  assert.match(section.innerHTML, /Updating Qorqbot to 1\.8\.0/); assert.match(section.innerHTML, /Restarting…/);
  await page.timer.tick(); assert.match(section.innerHTML, /data-update-step="stop" data-state="running"/);
  await page.timer.tick();
  assert.equal(page.doc.body.children.length, 1); assert.equal(page.main.inert, false);
  assert.match(host.innerHTML, /The update to 1\.8\.0 was not installed\. The update could not finish\./);
});

test('the card title gains the version as soon as it is known', async () => {
  const page = freshPage([view('restarting', {available: null}), install([{id: 'stop', state: 'running'}])]);
  await page.app.start();
  const section = page.doc.body.children[1].querySelector('section');
  assert.match(section.innerHTML, /<h2 id="app-update-title">Updating Qorqbot<\/h2>/);
  await page.timer.tick();
  assert.match(section.innerHTML, /<h2 id="app-update-title">Updating Qorqbot to 1\.8\.0<\/h2>/);
});

test('About retains the version link only when in-app update is unsupported', async () => {
  const settings = source('js/settings.js'), start = settings.indexOf('async function paintAbout(pane)');
  const code = settings.slice(start, settings.indexOf('\nfunction envError', start));
  for (const supported of [false, true]) {
    const rowHost = {}, host = {isConnected: true, innerHTML: '', querySelector: selector => selector === '[data-app-update]' ? rowHost : null, querySelectorAll: () => []};
    const pane = {querySelector: () => host, dispatchEvent: () => {}}, mounted = [];
    const ctx = {esc: global.esc, coreData: result => result.data, api: async () => ({data: {version: '1.7.0'}}),
      accountGate: {read: async () => ({update: available})}, appUpdate: {refresh: async () => view('idle', {supported}), mount: node => mounted.push(node)},
      settingsRow: ({label, help}) => `<div>${label} ${help}</div>`, settingsAccountRow: () => '', Event: class {}};
    vm.runInNewContext(code + '\nthis.paintAbout = paintAbout;', ctx); await ctx.paintAbout(pane);
    assert.equal(host.innerHTML.includes('Qorqbot 1.8.0 is available</a>'), !supported);
    assert.equal(mounted[0], rowHost);
  }
});

test('the update script and stylesheet are loaded in the dashboard', () => {
  const page = source('index.html');
  assert.ok(page.indexOf('/js/app-update.js') > page.indexOf('/js/account-gate.js'));
  assert.ok(page.indexOf('/js/app-update.js') < page.indexOf('/js/main.js'));
  assert.match(page, /<link rel="stylesheet" href="\/css\/app-update\.css">/);
});
