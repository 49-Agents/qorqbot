'use strict';
// The On-call tab: its state, Call and Hang up, its chat and the call bar, over a stub of the routes under /api/root/oncall
// and a small fake of `onCallCall` (js/oncall-call.js).
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {openChatInput} = require('./chat-input');
let chromium;
try { ({chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright')); } catch (_) { /* Browser checks are optional. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const root = path.join(__dirname, '..');
const read = file => fs.readFileSync(path.join(root, file), 'utf8');

function context() {
  const loaded = vm.createContext({window: {}, T_VIEW_LABEL: {}, T_VIEW_ICON: {}});
  vm.runInContext(read('js/expert-chat.js'), loaded);
  vm.runInContext(read('js/oncall.js'), loaded);
  return loaded;
}

test('a feed note is a notice without a heading, never the owner’s or On-call’s message', () => {
  const loaded = context();
  const speaker = entry => loaded.ocEntry(entry).speaker;
  assert.equal(speaker({speaker: 'owner'}), 'user');
  assert.equal(speaker({speaker: 'oncall'}), 'agent');
  for (const kind of ['owner_text', 'ordubashy_reply', 'signoff']) {
    const note = loaded.ocEntry({speaker: 'note', note_kind: kind, text: 'x'});
    assert.equal(note.speaker, 'notice');
    assert.deepEqual({...note.notice}, {inputType: kind});
  }
});

test('pages fold in by key and sequence, and a gap replaces what was held', () => {
  const loaded = context();
  const entry = (sequence, text = '') => ({key: `e${sequence}`, sequence, speaker: 'oncall', text});
  const merged = loaded.ocMerge([entry(1), entry(2, 'half')], [entry(3), entry(2, 'whole')], 1);
  assert.deepEqual(Array.from(merged.entries, e => [e.key, e.text]), [['e1', ''], ['e2', 'whole'], ['e3', '']]);
  assert.equal(merged.reset, false);
  const gap = loaded.ocMerge([entry(1)], [entry(40), entry(41)], 40);
  assert.equal(gap.reset, true);
  assert.deepEqual(Array.from(gap.entries, e => e.key), ['e40', 'e41']);
});

test('words being written show until the finished entry takes their place', () => {
  const loaded = context();
  const held = [{key: 'e1', sequence: 1, speaker: 'owner', text: 'Hi'}];
  const words = new Map([['e2', {text: 'Ordubashy is', done: false}]]);
  const shown = loaded.ocShown(held, words);
  assert.deepEqual(Array.from(shown, e => [e.key, e.speaker, e.text]), [['e1', 'user', 'Hi'], ['e2', 'agent', 'Ordubashy is']]);
  assert.equal(shown[1].partial, true);
  const later = loaded.ocShown([...held, {key: 'e2', sequence: 2, speaker: 'oncall', text: 'Ordubashy is done.'}], words);
  assert.deepEqual(Array.from(later, e => e.text), ['Hi', 'Ordubashy is done.']);
});

test('the pane offers the tab to Ordubashy and the page loads its files', () => {
  assert.match(read('js/agentpane.js'), /\["oncall", "scheduled"\]/);
  assert.match(read('js/agentpane.js'), /view === "oncall"\) \{ oncallMount\(p\)/);
  const html = read('index.html');
  assert.ok(html.includes('/css/oncall.css'));
  assert.ok(html.indexOf('/js/expert-chat.js') < html.indexOf('/js/oncall.js'));
  assert.ok(html.indexOf('/js/oncall-call.js') < html.indexOf('/js/oncall.js'));
});

test('without the call: Call, a message, the three note kinds, stopping a reply and Hang up', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await status(page, 'On-call is off');
    assert.equal(await page.locator('.oncall textarea').isDisabled(), true);
    assert.equal(await page.textContent('.oncall-toggle'), 'Call');
    assert.equal(await page.locator('.oncall-toggle.btn-main').count(), 1);
    await openChatInput(page, '.oncall');
    assert.match(await page.textContent('.oncall .gchat-model'), /Sonnet/);
    await page.click('.oncall .gchat-model');
    await page.click('.oncall .gchat-model-item[data-model="haiku"]');
    await page.locator('.oncall .gchat-model', {hasText: 'Haiku'}).waitFor();

    await page.click('.oncall-toggle');
    await status(page, 'On-call is on');
    assert.deepEqual(await page.evaluate(() => window.posts[0]), ['/root/oncall/start', {model: 'haiku'}]);
    await page.waitForFunction(() => document.querySelector('.oncall .gchat-model').disabled);
    assert.equal(await page.textContent('.oncall-toggle'), 'Hang up');

    await openChatInput(page, '.oncall');
    await page.fill('.oncall textarea', 'What is stuck?');
    await page.press('.oncall textarea', 'Enter');
    await page.locator('.oncall .gchat-log .gchat-user', {hasText: 'What is stuck?'}).waitFor();
    assert.equal(await page.locator('.oncall .gchat-pending').count(), 0);
    assert.deepEqual(await page.evaluate(() => window.posts[1]), ['/root/oncall/messages', {text: 'What is stuck?', idempotency_key: 'key-1'}]);

    await page.evaluate(() => {
      add('note', 'user texted to Ordubashy: """hi"""', 'owner_text');
      add('note', 'Done.', 'ordubashy_reply');
      add('note', 'Approve the invoice', 'signoff');
      add('oncall', 'Ordubashy says it is done.');
      server.working = true;
      server.activity = 'Checking the board';
      changed();
    });
    await page.locator('.oncall .gchat-agent', {hasText: 'it is done'}).waitFor();
    assert.deepEqual(await page.locator('.oncall .gchat-notice .gchat-body .gchat-text').allTextContents(),
      ['user texted to Ordubashy: """hi"""', 'Done.', 'Approve the invoice']);
    assert.equal(await page.locator('.oncall .gchat-notice .gchat-marker').count(), 0);
    assert.equal(await page.textContent('.oncall .mchat-activity .mchat-activity-text'), 'Checking the board');
    await openChatInput(page, '.oncall');
    await page.click('.oncall .gchat-composer .gchat-stop');
    await page.waitForFunction(() => window.posts.some(([url]) => url === '/root/oncall/interrupt'));

    await page.click('.oncall-toggle');
    await status(page, 'On-call is off');
    assert.equal(await page.locator('.oncall textarea').isDisabled(), true);
    // The finished conversation stays readable.
    assert.equal(await page.locator('.oncall .gchat-msg').count(), 5);

    // The next Call is another conversation.
    await page.click('.oncall-toggle');
    await status(page, 'On-call is on');
    assert.equal(await page.locator('.oncall .gchat-msg').count(), 0);
    assert.equal(await page.locator('.oncall-bar').count(), 0);

    await page.evaluate(() => pane.workspaceDispose());
    assert.equal(await page.evaluate(() => sources.every(source => source.closed)), true);
    assert.equal(await page.locator('.oncall').count(), 0);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a call: state words, words as they are written, mute, typing, the bar while the pane is off screen and Hang up', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser, {call: true});
    await status(page, 'On-call is off');
    assert.equal(await page.locator('.oncall-mute').isVisible(), false);
    await page.click('.oncall-toggle:not([disabled])');
    assert.deepEqual(await page.evaluate(() => fake.log), [['start', {model: 'sonnet'}]]);
    await status(page, 'Connecting');
    await page.locator('.oncall', {hasText: 'Connecting…'}).waitFor();        // the empty log too
    assert.equal(await page.getByText('Press Call to begin.').count(), 0);
    await page.evaluate(() => fake.set({phase: 'listening'}));
    await status(page, 'Listening');
    // The pane's own controls are on screen: no bar, and no strip for it.
    assert.equal(await page.locator('.oncall-bar').count(), 0);
    assert.equal(await page.evaluate(() => document.body.classList.contains('oncall-calling')), false);
    assert.equal(await page.evaluate(() => sources.length), 0);   // the pane holds no stream of its own

    for (const [phase, word] of [['hearing', 'Hearing you'], ['thinking', 'Thinking'], ['speaking', 'Speaking']]) {
      await page.evaluate(next => fake.set({phase: next}), phase);
      await status(page, word);
    }
    await page.evaluate(() => { fake.set({phase: 'listening'}); });
    await page.click('.oncall-mute');
    await status(page, 'Muted');
    // The pane is mounted but covered, as on a phone that shows the chat: the bar has the call. Shown again, it goes.
    await page.evaluate(() => { pane.el.style.display = 'none'; });
    await page.locator('.oncall-bar-state', {hasText: 'Muted'}).waitFor();
    await page.click('.oncall-bar [data-oncall="mute"]');
    await page.locator('.oncall-bar-state', {hasText: 'Listening'}).waitFor();
    await page.evaluate(() => { pane.el.style.display = 'flex'; });
    await page.locator('.oncall-bar').waitFor({state: 'detached'});
    await status(page, 'Listening');
    await page.evaluate(() => {
      const cover = Object.assign(document.createElement('div'), {id: 'cover'});
      cover.style.cssText = 'position:fixed;inset:0';
      document.body.append(cover);
    });
    await page.locator('.oncall-bar').waitFor();
    await page.evaluate(() => document.getElementById('cover').remove());
    await page.locator('.oncall-bar').waitFor({state: 'detached'});

    await page.evaluate(() => fake.emit('words', {key: 'e1', text: 'Ordubashy is', done: false}));
    await page.locator('.oncall .gchat-agent', {hasText: 'Ordubashy is'}).waitFor();
    await page.evaluate(() => { add('oncall', 'Ordubashy is done.'); fake.emit('changed'); });
    await page.locator('.oncall .gchat-agent', {hasText: 'Ordubashy is done.'}).waitFor();
    assert.equal(await page.locator('.oncall .gchat-agent').count(), 1);

    await openChatInput(page, '.oncall');
    await page.fill('.oncall textarea', 'Thanks');
    await page.press('.oncall textarea', 'Enter');
    await page.locator('.oncall .gchat-log .gchat-user', {hasText: 'Thanks'}).waitFor();
    assert.deepEqual(await page.evaluate(() => fake.log.at(-1)), ['said', 'Thanks']);
    // Stop silences the voice too.
    await page.evaluate(() => { server.working = true; fake.emit('changed'); });
    await page.click('.oncall .gchat-composer .gchat-stop');
    await page.waitForFunction(() => window.posts.some(([url]) => url === '/root/oncall/interrupt'));
    assert.deepEqual(await page.evaluate(() => fake.log.at(-1)), ['said', '']);
    // A finished reply the voice still reads has its Stop too, and nothing left to stop at the server is no error.
    const stop = page.locator('.oncall .gchat-composer .gchat-stop');
    await stop.waitFor({state: 'detached'});
    await page.evaluate(() => { fake.log.length = 0; posts.length = 0; fake.set({phase: 'speaking', voice: true}); });
    await stop.click();
    await page.waitForFunction(() => window.posts.some(([url]) => url === '/root/oncall/interrupt'));
    assert.deepEqual(await page.evaluate(() => fake.log), [['said', '']]);
    assert.equal(await page.locator('.oncall .gchat-banner:visible').count(), 0);
    await page.evaluate(() => fake.set({phase: 'listening', voice: false}));
    await stop.waitFor({state: 'detached'});
    // While the call ends, Hang up takes no second press.
    await page.evaluate(() => fake.set({phase: 'ending'}));
    await status(page, 'Ending…');
    assert.equal(await page.locator('.oncall-toggle').isDisabled(), true);
    await page.evaluate(() => fake.set({phase: 'listening'}));
    assert.equal(await page.locator('.oncall-toggle').isDisabled(), false);

    // Leaving the tab: the bar is there at once, with its Hang up.
    assert.equal(await page.evaluate(() => { pane.workspaceDispose(); return !!document.querySelector('.oncall-bar'); }), true);
    assert.match(await page.textContent('.oncall-bar-time'), /^\d+:\d\d$/);
    await page.click('.oncall-bar [data-oncall="hang-up"]');
    await page.locator('.oncall-bar').waitFor({state: 'detached'});
    assert.equal(await page.evaluate(() => document.body.classList.contains('oncall-calling')), false);
    assert.equal(await page.evaluate(() => fake.listeners.size), 1);   // only the bar's watch is left
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a Call the server refuses says that On-call could not start', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser, {call: true});
    const refuse = serverMessage => page.evaluate(message => {
      onCallCall.start = async () => { throw Object.assign(new Error('x'), {code: 'host_start_failed', serverMessage: message}); };
    }, serverMessage);
    for (const [sent, shown] of [['On-call could not be started (host_did_not_start)', 'On-call could not start. Press Call again.'],
      ["On-call's client did not answer", "On-call's client did not answer. On-call could not start. Press Call again."]]) {
      await refuse(sent);
      await page.click('.oncall-toggle');
      await page.waitForFunction(text => document.querySelector('.oncall .gchat-banner')?.textContent === text, shown);
    }
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a call in another tab, and a voice that cannot be used', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser, {call: true});
    await status(page, 'On-call is off');
    await page.evaluate(() => {
      Object.assign(server, {active: true, call: true, voice: 'unavailable', voice_problem: 'No voice here.',
        session: {id: 's9', model: 'sonnet'}});
      fake.emit('changed');
    });
    await status(page, 'On a call in another tab.');
    assert.equal(await page.textContent('.oncall .gchat-banner'), 'No voice here.');
    assert.equal(await page.locator('.oncall-bar').count(), 0);
    await page.click('.oncall-toggle');
    await status(page, 'On-call is off');
    assert.deepEqual(await page.evaluate(() => posts.at(-1)), ['/root/oncall/stop', {}]);
    assert.deepEqual(await page.evaluate(() => fake.log), []);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a message that did not go stays with Resend, under the same key', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await page.click('.oncall-toggle:not([disabled])');
    await status(page, 'On-call is on');
    await page.evaluate(() => { window.failSends = 1; });
    await openChatInput(page, '.oncall');
    await page.fill('.oncall textarea', 'Hello');
    await page.press('.oncall textarea', 'Enter');
    await page.click('.oncall [data-pending-action="resend"]');
    await page.locator('.oncall .gchat-log .gchat-user', {hasText: 'Hello'}).waitFor();
    const keys = await page.evaluate(() => posts.filter(([url]) => url === '/root/oncall/messages').map(([, body]) => body.idempotency_key));
    assert.deepEqual(keys, ['key-1', 'key-1']);
    assert.equal(await page.locator('.oncall .gchat-pending').count(), 0);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

const status = (page, text) => page.locator('.oncall .gchat-session-text').getByText(text, {exact: true}).waitFor();

async function fixture(browser, {call = false} = {}) {
  const page = await browser.newPage({viewport: {width: 480, height: 760}});
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.setContent(`<body style="margin:0"><aside class="tasks agpad" id="agpad" style="display:flex;flex-direction:column;height:740px;width:440px">
    <div class="tbody" id="agpad-body" style="flex:1;min-height:0"></div></aside></body>`);
  for (const file of ['app.css', 'css/tasks.css', 'css/chat-view.css', 'css/global-chat.css', 'css/managed-chat.css', 'css/oncall.css']) {
    await page.addStyleTag({path: path.join(root, file)});
  }
  await page.evaluate(() => {
    window.esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
    window.$ = (selector, host = document) => host.querySelector(selector);
    window.state = {};
    window.evUrl = value => '/api' + value;
    window.toast = () => {};
    window.uiFailure = error => error?.message || 'This did not work.';
    window.coreData = answer => answer.data;
    window.T_VIEW_LABEL = {};
    window.T_VIEW_ICON = {};
    let keys = 0;
    window.newRequestId = () => `key-${++keys}`;
    window.FAILURE_TECHNICAL = /\b[a-z]+_[a-z_]+\b/i;
    window.sources = [];
    window.EventSource = class extends EventTarget {
      static CLOSED = 2;
      constructor(url) { super(); this.url = url; this.closed = false; sources.push(this); }
      close() { this.closed = true; }
    };
    window.changed = () => sources.at(-1).dispatchEvent(new Event('changed'));
    window.server = {active: false, starting: false, session: null, working: false, activity: '',
      models: [{id: 'sonnet', name: 'Sonnet'}, {id: 'haiku', name: 'Haiku'}], default_model: 'sonnet', default_effort: 'low',
      entries: [], older: null};
    let sequence = 0, sessions = 0;
    window.add = (speaker, text, note_kind = null) => {
      sequence += 1;
      server.entries.push({key: `e${sequence}`, sequence, speaker, note_kind, text, timestamp: '2026-12-21T10:00:00Z', partial: false});
      return `e${sequence}`;
    };
    const answer = extra => ({status: 'ok', data: {...structuredClone(server), ...extra}});
    window.posts = [];
    window.failSends = 0;
    window.api = async url => {
      if (url === '/root/oncall') return answer();
      throw new Error('Unexpected read: ' + url);
    };
    window.post = async (url, body) => {
      posts.push([url, body]);
      if (url === '/root/oncall/start') {
        sessions += 1;
        Object.assign(server, {active: true, entries: [],
          session: {id: `s${sessions}`, model: body.model, effort: 'low', started_at: '2026-12-21T10:00:00Z', ended_at: null}});
        return answer();
      }
      if (url === '/root/oncall/stop') { Object.assign(server, {active: false, working: false}); return answer(); }
      if (url === '/root/oncall/interrupt') { const stopped = server.working; server.working = false; return {status: 'ok', data: {stopped}}; }
      if (url === '/root/oncall/messages') {
        if (failSends > 0) { failSends -= 1; throw new Error('The reply to your message was lost.'); }
        return answer({message_key: add('owner', body.text), created: true});
      }
      throw new Error('Unexpected write: ' + url);
    };
  });
  if (call) await page.evaluate(() => {
    const listeners = new Set(), events = new Set();
    const state = {phase: 'off', here: false, muted: false, startedAt: null, level: 0, problem: ''};
    window.fake = {log: [], listeners,
      set(patch) { Object.assign(state, patch); for (const fn of listeners) fn(state); },
      emit(type, data) { for (const fn of events) fn(type, data); }};
    window.onCallCall = {state,
      subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); },
      events(fn) { events.add(fn); return () => events.delete(fn); },
      async start(options) {
        fake.log.push(['start', options]);
        fake.set({phase: 'connecting', here: true, startedAt: Date.now()});
        Object.assign(server, {active: true, call: true, session: {id: 's1', model: options.model}});
      },
      async hangUp() { fake.log.push(['hangUp']); Object.assign(server, {active: false}); fake.set({phase: 'off', here: false}); },
      setMuted(muted) { fake.set({muted}); },
      said(text) { fake.log.push(['said', text]); },
    };
  });
  for (const file of ['js/feedback.js', 'js/safe-links.js', 'js/chat-view.js', 'js/chat-model-picker.js', 'js/expert-chat.js', 'js/oncall.js']) {
    await page.addScriptTag({path: path.join(root, file)});
  }
  await page.evaluate(() => { window.pane = {el: document.getElementById('agpad'), workspaceRole: 'ordubashy'}; oncallMount(pane); });
  return {page, errors};
}
