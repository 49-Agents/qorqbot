'use strict';
// node --test qorqut-code/dashboard/tests/reply-notifications-push.test.js
// An `attention` change event makes the reply notifications read once, however many arrive together; other kinds do not. The
// polling, the hidden-tab pace and the desktop notifications stay as they were (hidden-tab.test.js, focus-attention.test.js).
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = name => fs.readFileSync(path.join(__dirname, '../js', name), 'utf8');
const flush = async () => { for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve)); };

function page() {
  let now = 1_000_000, seq = 0;
  const timers = new Map(), listeners = {document: {}, window: {}}, requests = [];
  const add = (where, type, fn) => { (listeners[where][type] ||= []).push(fn); };
  const fire = (where, type) => (listeners[where][type] || []).slice().forEach(fn => fn({}));
  const document = {hidden: false, addEventListener: (t, f) => add('document', t, f), removeEventListener() {}, dispatchEvent() {},
    querySelectorAll: () => [], querySelector: () => null, createElement: () => ({}), hasFocus: () => true, body: {append() {}}};
  const context = {document, Date: {now: () => now}, JSON, Promise, Map, Set, Object, Array, Math, String, Number, Event: class {},
    URLSearchParams, Intl, console, Notification: Object.assign(function () {}, {permission: 'default'}),
    addEventListener: (t, f) => add('window', t, f), removeEventListener() {},
    localStorage: {getItem: () => '{}', setItem() {}}, sessionStorage: {getItem: () => null, setItem() {}},
    setTimeout: (fn, ms) => { timers.set(++seq, {fn, at: now + ms}); return seq; },
    clearTimeout: id => timers.delete(id),
    coreData: x => x, accessLost: () => false, esc: String, notify() {},
    api: async url => { requests.push(url); return {items: []}; },
    loadGlobalAgentProfiles: async () => {}, primaryAgent: () => true, globalAgentProfile: () => null};
  context.window = context;
  vm.createContext(context);
  ['store.js', 'desktop-notify.js', 'reply-notifications.js'].forEach(name => vm.runInContext(source(name), context));
  vm.runInContext('this.replies = replyNotifications', context);
  const advance = async ms => {
    const end = now + ms;
    for (;;) {
      const due = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) break;
      const [id, timer] = due; now = timer.at; timers.delete(id);
      timer.fn(); await flush();
    }
    now = end;
  };
  return {context, advance, requests, fire, document};
}
const reads = p => p.requests.filter(r => r.startsWith('/root/reply-notifications')).length;

test('an attention change event makes one read of the reply notifications', async () => {
  const p = page();
  p.context.replies.start();
  await flush();
  assert.equal(reads(p), 1);
  p.context.storeNotify('attention', null);
  await p.advance(1000);
  assert.equal(reads(p), 2);
});

test('events that arrive together make one read, and other kinds make none', async () => {
  const p = page();
  p.context.replies.start();
  await flush();
  p.context.storeNotify('signoffs', null);
  p.context.storeNotify('tasks', null);
  await p.advance(1000);
  assert.equal(reads(p), 1, 'only attention is listened to');
  p.context.storeNotify('attention', null);
  p.context.storeNotify('attention', 'some-project');
  p.context.storeNotify('attention', null);
  await p.advance(1000);
  assert.equal(reads(p), 2);
});

test('the poll goes on at its own pace after an event', async () => {
  const p = page();
  p.context.replies.start();
  await flush();
  p.context.storeNotify('attention', null);
  await p.advance(1000);
  assert.equal(reads(p), 2);
  await p.advance(10000);
  assert.equal(reads(p), 3, 'the next poll is ten seconds after the last read');
});

test('an event while the tab is hidden waits for the return to the tab: the return reads, and the held-back event reads once more', async () => {
  const p = page();
  p.context.replies.start();
  await flush();
  p.document.hidden = true; p.fire('document', 'visibilitychange');
  p.requests.length = 0;
  p.context.storeNotify('attention', null);
  p.context.storeNotify('attention', null);
  await p.advance(1000);
  assert.equal(reads(p), 0, 'nothing is asked while hidden');
  p.document.hidden = false; p.fire('document', 'visibilitychange'); p.fire('window', 'focus');
  await flush();
  assert.equal(reads(p), 1, 'the return to the tab reads once, as before');
  await p.advance(1000);
  assert.equal(reads(p), 2, 'the held-back events read once between them (a 304 when nothing changed since)');
});
