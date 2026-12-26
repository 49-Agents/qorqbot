'use strict';
// The owner's reminder detail: read through schedules_get, with Snooze and Dismiss only (no editor, no cancel, no create).
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Optional browser dependency. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const root = path.join(__dirname, '..');

async function fixture(run) {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await browser.newPage();
    await page.setContent('<main id="host"></main>');
    await page.evaluate(() => {
      window.writes = []; window.reads = [];
      window.state = {session: {principal_id: 'owner'}, projects: []};
      window.esc = value => String(value ?? '');
      window.coreData = value => value;
      window.newRequestId = (() => { let n = 0; return () => `key-${++n}`; })();
      window.loadSession = async () => ({principal_id: 'owner', principal_kind: 'human', is_owner: true});
      window.uiFailure = () => 'failed';
      window.toast = () => {};
      window.accessLost = () => false;
      window.sourceGone = () => false;
      window.view = {id: 'r1', revision: 3, status: 'paused', next_at: null, when: {kind: 'once', at: '2099-01-01T10:00:00Z', timezone: 'UTC'},
        reminder: {reminder_id: 'r1', recipient_id: 'owner', project_id: null, text: 'Call back', time_critical: true,
          linked_item: {type: 'task', id: 'T1'}, due: true, due_at: '2099-01-01T10:00:00Z', occurrence_id: 'occ-1'}};
      window.post = async (url, args) => {
        if (/schedules_get$/.test(url)) { reads.push({url, args: {...args}}); return {schedule: view}; }
        writes.push({url, args: {...args}});
        return {schedule: {...view, status: 'ended', reminder: {...view.reminder, due: false, occurrence_id: null}}};
      };
    });
    await page.addScriptTag({path: path.join(root, 'js/san-juan-time.js')});
    await page.addScriptTag({path: path.join(root, 'js/relative-time.js')});
    await page.addScriptTag({path: path.join(root, 'js/reminders.js')});
    await run(page);
  } finally { await browser.close(); }
}

const mount = (page, opts = 'false') => page.evaluate(reviewLayout => {
  window.detail = remindersDetailMount(document.getElementById('host'), {reminder_id: 'r1', text: 'Call back', revision: 3, state: 'due', occurrence_id: 'occ-1', recipient_id: 'owner'}, {reviewLayout});
}, opts === 'true');

for (const layout of ['false', 'true']) {
  test(`the ${layout === 'true' ? 'Focus card' : 'plain detail'} reads with schedules_get and has Snooze and Dismiss only`, {skip: !available}, async () => {
    await fixture(async page => {
      await mount(page, layout);
      await page.waitForFunction(() => reads.length >= 1);
      assert.deepEqual(await page.evaluate(() => reads[0]), {url: '/root/operations/schedules_get', args: {schedule_id: 'r1'}});
      const labels = (await page.locator('#host button').allInnerTexts()).map(t => t.trim());
      assert.ok(labels.some(t => /^Done$|^Dismiss$/.test(t)), labels.join('|'));
      assert.ok(labels.some(t => /Snooze|1 hour/.test(t)), labels.join('|'));
      assert.ok(!labels.some(t => /^Edit$|Cancel/.test(t)), labels.join('|'));
      assert.equal(await page.evaluate(() => typeof remindersEditor + typeof remRecipients), 'undefinedundefined');
      if (layout === 'false') assert.match(await page.locator('#host').innerText(), /Call back/);
    });
  });
}

test('Done dismisses the occurrence it saw and Snooze sends an until time and the occurrence it saw, nothing else is written', {skip: !available}, async () => {
  await fixture(async page => {
    await mount(page, 'true');
    await page.waitForFunction(() => reads.length >= 1);
    await page.click('#host button:has-text("In 1 hour")');
    await page.waitForFunction(() => writes.length === 1);
    const snooze = await page.evaluate(() => writes[0]);
    assert.equal(snooze.url, '/root/operations/schedules_message_snooze');
    assert.deepEqual(Object.keys(snooze.args).sort(), ['idempotency_key', 'occurrence_id', 'reminder_id', 'until']);
    assert.equal(snooze.args.occurrence_id, 'occ-1');       // the occurrence the owner saw, so a late click cannot hide a newer one
    assert.match(snooze.args.until, /[+-]\d\d:\d\d$/);
    await page.evaluate(() => { window.writes.length = 0; });
    await mount(page, 'true');
    await page.waitForFunction(() => reads.length >= 2);
    await page.click('#host button:has-text("Done")');
    await page.waitForFunction(() => writes.length === 1);
    const done = await page.evaluate(() => writes[0]);
    assert.equal(done.url, '/root/operations/schedules_message_dismiss');
    assert.deepEqual(done.args, {reminder_id: 'r1', occurrence_id: 'occ-1', idempotency_key: done.args.idempotency_key});
  });
});

test('a dismissed reminder reads as Dismissed and an unreadable link says so', {skip: !available}, async () => {
  await fixture(async page => {
    await page.evaluate(() => {
      view.status = 'ended'; view.reminder = {...view.reminder, state: 'dismissed', due: false, occurrence_id: null, linked_item: null, link_available: false};
    });
    await mount(page, 'false');
    await page.waitForFunction(() => reads.length >= 1);
    const text = await page.locator('#host').innerText();
    assert.match(text, /Dismissed/);
    assert.match(text, /Not available to you/);
    assert.equal(await page.locator('#host button').count(), 0);
  });
});

test('Tomorrow and Next week are 9 AM in the app timezone, whatever zone the browser is in', {skip: !available}, async () => {
  await fixture(async page => {
    const shown = await page.evaluate(() => {
      const now = new Date('2026-11-11T03:00:00Z');      // still the 10th in New York, already the 11th in Tokyo
      return ['America/New_York', 'Asia/Tokyo'].map(zone => {
        sjConfigure(zone);
        return ['tomorrow', 'week'].map(option => remInputOf(remSnoozeTime(option, now)));
      });
    });
    assert.deepEqual(shown, [['2026-11-11T09:00', '2026-11-17T09:00'], ['2026-11-12T09:00', '2026-11-18T09:00']]);
  });
});

test('a chosen snooze time survives a return to the window and a refused time', {skip: !available}, async () => {
  await fixture(async page => {
    await mount(page, 'false');
    await page.waitForFunction(() => reads.length >= 1);
    await page.click('#host button:has-text("Snooze…")');
    const until = page.locator('#host input[aria-label="Snooze until"]');
    await until.fill('2099-03-04T15:30');
    await page.evaluate(async () => { window.dispatchEvent(new Event('focus')); await new Promise(done => setTimeout(done, 50)); });
    assert.equal(await until.inputValue(), '2099-03-04T15:30');
    await until.fill('2001-03-04T15:30');
    await page.click('#host .rem-snooze-custom button');
    await page.locator('#host .rem-error', {hasText: 'Choose a future date and time.'}).waitFor();
    assert.equal(await until.inputValue(), '2001-03-04T15:30');
  });
});
