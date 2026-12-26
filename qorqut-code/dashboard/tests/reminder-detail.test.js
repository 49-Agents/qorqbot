'use strict';
// The owner's reminder detail: read through schedules_get, with Later and Done only (no editor, no cancel, no create).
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
    for (const file of ['js/feedback.js', 'js/task-snooze.js', 'js/reminders.js']) await page.addScriptTag({path: path.join(root, file)});
    await run(page);
  } finally { await browser.close(); }
}

const mount = (page, opts = 'false') => page.evaluate(reviewLayout => {
  window.detail = remindersDetailMount(document.getElementById('host'), {reminder_id: 'r1', text: 'Call back', revision: 3, state: 'due', occurrence_id: 'occ-1', recipient_id: 'owner'}, {reviewLayout});
}, opts === 'true');

for (const layout of ['false', 'true']) {
  test(`the ${layout === 'true' ? 'Focus card' : 'plain detail'} reads with schedules_get and has Later and Done only`, {skip: !available}, async () => {
    await fixture(async page => {
      await mount(page, layout);
      await page.waitForFunction(() => reads.length >= 1);
      assert.deepEqual(await page.evaluate(() => reads[0]), {url: '/root/operations/schedules_get', args: {schedule_id: 'r1'}});
      const labels = (await page.locator('#host button').allInnerTexts()).map(t => t.trim());
      assert.ok(labels.includes('Done'), labels.join('|'));
      assert.ok(labels.includes('Later'), labels.join('|'));
      assert.ok(!labels.some(t => /^Edit$|Cancel/.test(t)), labels.join('|'));
      assert.equal(await page.evaluate(() => typeof remindersEditor + typeof remRecipients), 'undefinedundefined');
      if (layout === 'false') assert.match(await page.locator('#host').innerText(), /Call back/);
    });
  });
}

test('Done dismisses the occurrence it saw and Later sends an until time and the occurrence it saw, nothing else is written', {skip: !available}, async () => {
  await fixture(async page => {
    await mount(page, 'true');
    await page.waitForFunction(() => reads.length >= 1);
    await page.click('#host button:has-text("Later")');
    await page.click('.later-menu button:has-text("In 1 hour")');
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
        return ['tomorrow', 'week'].map(option => remLocalInput(laterTime(option, now)));
      });
    });
    assert.deepEqual(shown, [['2026-11-11T09:00', '2026-11-17T09:00'], ['2026-11-12T09:00', '2026-11-18T09:00']]);
  });
});

test('any other time is two taps, and only times still ahead are offered', {skip: !available}, async () => {
  await fixture(async page => {
    const offered = await page.evaluate(() => {
      sjConfigure('America/New_York');
      return ['2026-11-11T14:00:00Z', '2026-11-11T22:30:00Z'].map(now => laterChoices(new Date(now)).map(row => row.label + ' ' + remLocalInput(row.date)));
    });
    assert.deepEqual(offered.map(rows => rows.map(row => row.replace(/ \S+$/, ''))), [['In 1 hour', 'This evening', 'Tomorrow', 'Next week'], ['In 1 hour', 'Tomorrow', 'Next week']]);
    assert.equal(offered[0][1], 'This evening 2026-11-11T18:00');
    await mount(page, 'false');
    await page.waitForFunction(() => reads.length >= 1);
    await page.click('#host button:has-text("Later")');
    const day = page.locator('.later-days button').nth(3), date = await day.getAttribute('data-day');
    await day.click();
    assert.equal(await page.locator('.later-days [aria-pressed="true"]').getAttribute('data-day'), date);
    await page.locator('.later-hours button').nth(3).click();
    await page.waitForFunction(() => writes.length === 1);
    assert.equal(await page.evaluate(() => remLocalInput(new Date(writes[0].args.until))), date + 'T14:00');
    assert.equal(await page.locator('.later-menu').count(), 0);
  });
});

test('a picked time in the past is refused in the menu and a later one is sent', {skip: !available}, async () => {
  await fixture(async page => {
    await mount(page, 'false');
    await page.waitForFunction(() => reads.length >= 1);
    await page.click('#host button:has-text("Later")');
    await page.click('.later-menu button:has-text("Exact time")');
    const until = page.locator('.later-menu input');
    await until.fill('2001-03-04T15:30');
    await page.click('.later-menu button:has-text("Set")');
    await page.locator('.later-menu [role="alert"]', {hasText: 'Choose a time in the future.'}).waitFor();
    assert.equal(await until.inputValue(), '2001-03-04T15:30');
    assert.equal(await page.evaluate(() => writes.length), 0);
    await until.fill('2099-03-04T15:30');
    await page.click('.later-menu button:has-text("Set")');
    await page.waitForFunction(() => writes.length === 1);
    assert.match(await page.evaluate(() => writes[0].args.until), /^2099-03-04T15:30:00/);
    assert.equal(await page.locator('.later-menu').count(), 0);
  });
});
