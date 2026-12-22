const test = require('node:test');
const assert = require('node:assert');
const gate = require('../js/account-gate.js');

test('a newer release is announced with its download page', () => {
  const message = gate.updateMessage({update: {version: '1.3.1', url: 'https://qorqbot.com/downloads/'}});
  assert.strictEqual(message.text, 'Qorqbot 1.3.1 is available.');
  assert.strictEqual(message.url, 'https://qorqbot.com/downloads/');
  assert.strictEqual(message.version, '1.3.1');
});

test('nothing is announced without a newer release', () => {
  assert.strictEqual(gate.updateMessage({update: null}), null);
  assert.strictEqual(gate.updateMessage({}), null);
  assert.strictEqual(gate.updateMessage(null), null);
});

test('a newer release is an ordinary pop-up, shown once per page and not again after Later', () => {
  const notes = [], store = new Map(), opened = [];
  global.notify = n => notes.push(n);
  global.sessionStorage = {getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v)};
  global.window = {open: (...args) => opened.push(args)};
  try {
    const release = {update: {version: '9.9.1', url: 'https://qorqbot.com/downloads/'}};
    gate.paintUpdate(release); gate.paintUpdate(release);
    assert.strictEqual(notes.length, 1);
    assert.strictEqual(notes[0].text, 'Qorqbot 9.9.1 is available.');
    assert.deepStrictEqual(notes[0].actions.map(a => a.label), ['Later', 'Download']);
    notes[0].actions[1].run();
    assert.deepStrictEqual(opened, [['https://qorqbot.com/downloads/', '_blank', 'noopener,noreferrer']]);
    assert.strictEqual(store.get('qorqbot:update-notice-dismissed'), '9.9.1');
  } finally { delete global.notify; delete global.sessionStorage; delete global.window; }
});

test('a supported update opens About and keeps the session dismissal', async () => {
  const notes = [], store = new Map(), navigation = [];
  global.notify = note => notes.push(note);
  global.sessionStorage = {getItem: key => store.get(key) ?? null, setItem: (key, value) => store.set(key, value)};
  global.appUpdate = {view: () => ({supported: true, available: {version: '9.9.2'}})};
  global.selectGlobal = async section => navigation.push(section);
  global.settingsShowSection = section => navigation.push(section);
  try {
    gate.paintUpdate({update: {version: '9.9.2'}});
    assert.strictEqual(notes[0].text, 'Qorqbot 9.9.2 is available.');
    assert.deepStrictEqual(notes[0].actions.map(action => action.label), ['Later', 'Update']);
    await notes[0].actions[1].run();
    assert.deepStrictEqual(navigation, ['settings', 'about']);
    assert.strictEqual(store.get('qorqbot:update-notice-dismissed'), '9.9.2');
  } finally {
    delete global.notify; delete global.sessionStorage; delete global.appUpdate; delete global.selectGlobal; delete global.settingsShowSection;
  }
});

test('the release recheck refreshes update support before painting the notice', async () => {
  const notes = [], timers = [], calls = [], release = {version: '9.9.3', url: 'https://example.test/download'};
  let reads = 0;
  global.notify = note => notes.push(note);
  global.sessionStorage = {getItem: () => null, setItem: () => {}};
  global.coreData = response => response.data;
  global.api = async () => ({data: {required: false, update: reads++ ? release : null}});
  global.appUpdate = {start: async () => calls.push('start'), view: () => ({supported: true, available: null}),
    refresh: async () => { calls.push('refresh'); return {supported: true, available: release}; }};
  const oldTimeout = global.setTimeout, oldInterval = global.setInterval;
  global.setTimeout = (fn, ms) => { timers.push([fn, ms]); }; global.setInterval = () => {};
  try {
    await gate.boot(); assert.strictEqual(notes.length, 0);
    assert.strictEqual(timers[0][1], 15000); await timers[0][0]();
    assert.deepStrictEqual(calls, ['start', 'refresh']);
    assert.strictEqual(notes[0].text, 'Qorqbot 9.9.3 is available.');
    assert.deepStrictEqual(notes[0].actions.map(action => action.label), ['Later', 'Update']);
  } finally {
    global.setTimeout = oldTimeout; global.setInterval = oldInterval;
    delete global.notify; delete global.sessionStorage; delete global.coreData; delete global.api; delete global.appUpdate;
  }
});

test('a failed update read during a release recheck uses the download notice', async () => {
  const notes = [], timers = [], release = {version: '9.9.4', url: 'https://example.test/download'};
  let reads = 0;
  global.notify = note => notes.push(note);
  global.sessionStorage = {getItem: () => null, setItem: () => {}};
  global.coreData = response => response.data;
  global.api = async () => ({data: {required: false, update: reads++ ? release : null}});
  global.appUpdate = {start: async () => {}, view: () => ({supported: true, available: null}),
    refresh: async () => { throw new Error('unavailable'); }};
  const oldTimeout = global.setTimeout, oldInterval = global.setInterval;
  global.setTimeout = fn => { timers.push(fn); }; global.setInterval = () => {};
  try {
    await gate.boot(); await timers[0]();
    assert.deepStrictEqual(notes[0].actions.map(action => action.label), ['Later', 'Download']);
  } finally {
    global.setTimeout = oldTimeout; global.setInterval = oldInterval;
    delete global.notify; delete global.sessionStorage; delete global.coreData; delete global.api; delete global.appUpdate;
  }
});

test('the license and privacy links point at the website pages', () => {
  assert.strictEqual(gate.LICENSE_URL, 'https://qorqbot.com/license/');
  assert.strictEqual(gate.PRIVACY_URL, 'https://qorqbot.com/privacy/');
});

const view = (license, use = 'work') => ({signed_in: true, account: {email: 'sam@example.com', use}, license});

test('a paid license shows its plan and paid-through date, for work or personal use', () => {
  const paid = {commercial_free_until: '2027-01-01', paid: true, paid_until: '2027-03-15T00:00:00Z', price: 'yearly'};
  assert.deepStrictEqual(gate.licenseMessage(view(paid)), {status: 'paid', text: 'Paid license (yearly) through March 15, 2027.'});
  assert.deepStrictEqual(gate.licenseMessage(view(paid, 'personal')), {status: 'paid', text: 'Paid license (yearly) through March 15, 2027.'});
});

test('the paid-through date is a calendar date whatever the time zone', () => {
  const text = gate.licenseMessage(view({paid: true, paid_until: '2027-03-15', price: 'monthly'})).text;
  assert.strictEqual(text, 'Paid license (monthly) through March 15, 2027.');
});

test('a paid license without a plan or date still reads as paid and invents neither', () => {
  assert.strictEqual(gate.licenseMessage(view({paid: true, price: null, paid_until: null})).text, 'Paid license.');
  assert.strictEqual(gate.licenseMessage(view({paid: true, price: 'weekly', paid_until: 'soon'})).text, 'Paid license.');
});

test('an unpaid work license shows the free date and a personal one says nothing extra', () => {
  const unpaid = {commercial_free_until: '2027-01-01', paid: false, paid_until: null, price: null};
  assert.deepStrictEqual(gate.licenseMessage(view(unpaid)), {status: 'free', text: 'Commercial license free until January 1, 2027.'});
  assert.deepStrictEqual(gate.licenseMessage(view(unpaid, 'personal')), {status: 'free', text: ''});
});

test('an unknown paid status is shown as not known, never as paid', () => {
  const unknown = {commercial_free_until: '2027-01-01', paid: null, paid_until: null, price: null};
  assert.deepStrictEqual(gate.licenseMessage(view(unknown)),
    {status: 'unknown', text: 'Commercial license free until January 1, 2027. Paid status not known yet.'});
  assert.deepStrictEqual(gate.licenseMessage(view(unknown, 'personal')), {status: 'unknown', text: 'Paid status not known yet.'});
  assert.strictEqual(gate.licenseMessage(view({commercial_free_until: '2027-01-01'})).status, 'unknown');
  assert.strictEqual(gate.licenseMessage(view({paid: 'yes'})).status, 'unknown');
});

test('an older reply without a license object shows nothing', () => {
  assert.strictEqual(gate.licenseMessage({signed_in: true, account: {use: 'work'}}), null);
  assert.strictEqual(gate.licenseMessage(null), null);
});

test('the sign-in screen blocks the page behind it and reports a resent code as a status, not an error', () => {
  const source = require('node:fs').readFileSync(require('node:path').join(__dirname, '../js/account-gate.js'), 'utf8');
  assert.match(source, /blocked = \[\.\.\.document\.body\.children\]\.filter\(el => el !== root && !el\.inert && el\.className !== 'setup-notices'\)/);
  assert.match(source, /blocked\.forEach\(el => \{ el\.inert = false; \}\)/);
  assert.match(source, /<p class="account-gate-note" data-account-note role="status">/);
  assert.match(source, /showNote\(section, 'A new code is on its way\.'\)/);
  assert.ok(!source.includes("showError(section, {message: 'A new code"));
});
