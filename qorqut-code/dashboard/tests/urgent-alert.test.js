'use strict';
// node --test qorqut-code/dashboard/tests/urgent-alert.test.js
// A time-sensitive alert (a time-critical reminder, an urgent Signoff) chimes once per browser, whichever tab claims it first,
// and notifies the desktop only while the dashboard is not in front.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = name => fs.readFileSync(path.join(__dirname, '../js', name), 'utf8');

// One tab of a browser whose localStorage is `store`, shared by every tab made with it.
function tab(store, {front = true, now = () => 1_000_000} = {}) {
  const listeners = {}, sent = [], tones = [];
  class AudioContext {
    constructor() { this.state = 'running'; this.currentTime = 0; this.destination = {}; }
    resume() { return Promise.resolve(); }
    createOscillator() { return {frequency: {}, connect: gain => gain, start: at => tones.push(at), stop() {}}; }
    createGain() { return {gain: {setValueAtTime() {}, exponentialRampToValueAtTime() {}}, connect: to => to}; }
  }
  const context = {
    Date: {now}, JSON, Object, Promise, AudioContext,
    addEventListener: (type, fn) => { listeners[type] = fn; },
    localStorage: {getItem: key => store.get(key) ?? null, setItem: (key, value) => store.set(key, value)},
    document: {visibilityState: front ? 'visible' : 'hidden', hasFocus: () => front},
    desktopNotify: {send: note => sent.push(note)},
  };
  context.window = context;
  vm.createContext(context);
  vm.runInContext(source('urgent-alert.js') + '\nthis.urgentAlert = urgentAlert;', context);
  return {alert: context.urgentAlert, click: () => listeners.pointerdown(), sent, tones};
}

test('the chime waits for a click on the page, then sounds once per alert', () => {
  const store = new Map(), page = tab(store);
  assert.equal(page.alert.chime(), false, 'no sound before the page has had a click or a key');
  page.click();
  assert.equal(page.alert.ring({key: 'reminder:r:o1', title: 'Time-critical', body: 'In 5 min: Client call at 3:00 PM'}), true);
  assert.equal(page.tones.length, 4);
  assert.equal(page.alert.ring({key: 'reminder:r:o1', title: 'Time-critical'}), false, 'the same alert does not sound again');
  assert.equal(page.tones.length, 4);
  assert.deepEqual(page.sent, [], 'the dashboard is in front: no desktop notification');
});

test('with two tabs open, only the first to claim an alert sounds it', () => {
  const store = new Map(), first = tab(store), second = tab(store);
  first.click(); second.click();
  assert.equal(second.alert.ring({key: 'signoff:d1', title: 'Urgent: Deploy'}), true);
  assert.equal(first.alert.ring({key: 'signoff:d1', title: 'Urgent: Deploy'}), false);
  assert.equal(first.tones.length, 0);
  assert.equal(second.tones.length, 4);
});

test('a background dashboard sends a desktop notification whatever the Settings choice for the kind', () => {
  const page = tab(new Map(), {front: false});
  page.alert.ring({key: 'reminder:r:o2', title: 'Time-critical', body: 'In 15 min: Client call at 3:00 PM'});
  assert.equal(page.sent.length, 1);
  assert.equal(page.sent[0].force, true);
  assert.equal(page.sent[0].body, 'In 15 min: Client call at 3:00 PM');
  assert.equal(page.sent[0].tag, 'reminder:r:o2');
});

test('claims older than two days are forgotten', () => {
  let now = 1_000_000;
  const store = new Map(), page = tab(store, {now: () => now});
  assert.equal(page.alert.claim('signoff:old'), true);
  now += 2 * 86400000 + 1;
  assert.equal(page.alert.claim('signoff:new'), true);
  assert.deepEqual(Object.keys(JSON.parse(store.get('qorqbot:urgent-alerts'))), ['signoff:new']);
});
