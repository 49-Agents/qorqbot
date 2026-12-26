'use strict';
// The read-only Scheduled tab: registration, the three views, the owner's time zone, opened rows, and what its buttons may do.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
let chromium;
try { ({ chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')); } catch (_) { /* Browser checks are optional. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const root = path.join(__dirname, '..');
const read = file => fs.readFileSync(path.join(root, file), 'utf8');

function context(extra = {}) {
  return vm.createContext({
    window: {},
    T_VIEW_LABEL: {},
    T_VIEW_ICON: {},
    SJ_ZONE: 'America/La_Paz',
    esc: value => String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
    sjDateTime: (value, _opts, zone) => `${value} (${zone || 'America/La_Paz'})`,
    sjConfigure: () => {},
    identityAvatar: (kind, name) => `<span class="identity-avatar identity-${kind}">${name}</span>`,
    globalAgentProfile: () => null,
    ...extra,
  });
}

const SAMPLE_DATA = {
  generated_at: '2026-12-18T18:45:00Z',
  operational_timezone: 'America/La_Paz',
  groups: {
    due_now: [
      {
        id: 'rem-due', kind: 'reminder', system_kind: null, collapse_group: null,
        name: 'Reply to partner', text: 'Reply to partner',
        who: [{ id: 'owner-1', name: 'Robin', kind: 'human' }],
        scope: 'global', project: null,
        when_words: 'Once', when_raw: { kind: 'once', due_at: '2026-12-18T13:00:00Z' },
        timezone: null, next_at: null, next_times: [],
        status: 'due', created_by: 'Ordubashy', approved_by: null,
        last_firing: { at: '2026-12-18T13:00:02Z', outcome: 'published', summary: 'via telegram', cost_usd: null },
      },
    ],
    upcoming: [
      {
        id: 'wf-1', kind: 'session', system_kind: null, collapse_group: null,
        name: 'reports/next-draft', text: 'reports/next-draft',
        who: [{ id: 'meter-1', name: 'Meter', kind: 'agent' }],
        scope: 'global', project: null,
        when_words: 'Daily every hour 08:00–18:00', when_raw: { kind: 'cron', cron: '0 8-18 * * *' },
        timezone: 'America/Manaus',
        next_at: '2026-12-18T19:00:00Z',
        next_times: ['2026-12-18T19:00:00Z', '2026-12-18T20:00:00Z', '2026-12-18T21:00:00Z'],
        status: 'active', created_by: 'Ordubashy', approved_by: null,
        last_firing: { at: '2026-12-18T18:06:10Z', outcome: 'done', summary: '1 page open', cost_usd: null },
      },
      {
        id: 't-1', kind: 'task_snooze', system_kind: null, collapse_group: null,
        name: 'Follow up with Helga', text: 'Follow up with Helga',
        who: [{ id: 'ordu-1', name: 'Ordubashy', kind: 'agent' }],
        scope: 'project', project: { id: 'p-1', slug: 'studio', name: 'Studio', archived: false },
        when_words: 'Wakes up at scheduled time', when_raw: { kind: 'snooze', snoozed_until: '2026-12-19T14:00:00Z' },
        timezone: 'America/La_Paz',
        next_at: '2026-12-19T14:00:00Z', next_times: ['2026-12-19T14:00:00Z'],
        status: 'snoozed', created_by: 'Robin', approved_by: null, last_firing: null,
      },
    ],
    later: [
      {
        id: 'rem-later', kind: 'reminder', system_kind: null, collapse_group: null,
        name: 'January report check', text: 'January report check',
        who: [{ id: 'owner-1', name: 'Robin', kind: 'human' }],
        scope: 'global', project: null,
        when_words: 'Once', when_raw: { kind: 'once', at: '2027-01-05T14:00:00Z' },
        timezone: null, next_at: '2027-01-05T14:00:00Z', next_times: ['2027-01-05T14:00:00Z'],
        status: 'scheduled', created_by: 'Ordubashy', approved_by: null, last_firing: null,
      },
    ],
    recurring: [],
    due_dates: [
      {
        id: 't-due', kind: 'task_due', system_kind: null, collapse_group: null,
        name: 'Annual report', text: 'Annual report',
        who: [{ id: 'owner-1', name: 'Robin', kind: 'human' }],
        scope: 'project', project: { id: 'p-1', slug: 'studio', name: 'Studio', archived: false },
        when_words: 'Due 2026-12-24', when_raw: { kind: 'due_date', due: '2026-12-24' },
        timezone: null, next_at: '2026-12-24', next_times: [],
        status: 'working', created_by: 'Robin', approved_by: null, last_firing: null,
      },
    ],
    system: [
      {
        id: 'experience:extraction', kind: 'system', system_kind: 'learning_applier', collapse_group: null,
        name: 'Learning Applier: experience extraction', text: 'Daily extraction',
        who: [{ id: 'la-1', name: 'Learning Applier', kind: 'agent' }],
        scope: 'global', project: null,
        when_words: 'Daily at 03:00', when_raw: { kind: 'cron', cron: '0 3 * * *' },
        timezone: 'America/La_Paz',
        next_at: '2026-12-19T07:00:00Z', next_times: ['2026-12-19T07:00:00Z'],
        status: 'active', created_by: 'system', approved_by: null, last_firing: null,
      },
      {
        id: 'cl-1', kind: 'reminder', system_kind: 'browser_cleanup', collapse_group: 'browser_cleanup',
        name: 'Daily browser cleanup', text: 'Daily browser cleanup',
        who: [{ id: 'meter-1', name: 'Meter', kind: 'agent' }],
        scope: 'global', project: null,
        when_words: 'Daily at 04:20', when_raw: { kind: 'cron', schedule: '20 4 * * *' },
        timezone: 'America/La_Paz', next_at: '2026-12-19T08:20:00Z', next_times: ['2026-12-19T08:20:00Z'],
        status: 'scheduled', created_by: 'Robin', approved_by: null, last_firing: null,
      },
      {
        id: 'cl-2', kind: 'reminder', system_kind: 'browser_cleanup', collapse_group: 'browser_cleanup',
        name: 'Daily browser cleanup', text: 'Daily browser cleanup',
        who: [{ id: 'ordu-1', name: 'Ordubashy', kind: 'agent' }],
        scope: 'global', project: null,
        when_words: 'Daily at 04:00', when_raw: { kind: 'cron', schedule: '0 4 * * *' },
        timezone: 'America/La_Paz', next_at: '2026-12-19T08:00:00Z', next_times: ['2026-12-19T08:00:00Z'],
        status: 'scheduled', created_by: 'Robin', approved_by: null, last_firing: null,
      },
      {
        id: 'cal-1', kind: 'reminder', system_kind: 'calendar_alert', collapse_group: 'calendar_alert',
        name: 'In 5 min: Meet Edgar at 12:00 PM', text: 'In 5 min: Meet Edgar at 12:00 PM',
        who: [{ id: 'owner-1', name: 'Robin', kind: 'human' }],
        scope: 'global', project: null,
        when_words: 'Once', when_raw: { kind: 'once', at: '2026-12-18T15:55:00Z' },
        timezone: null, next_at: null, next_times: [],
        status: 'cancelled', created_by: 'Robin', approved_by: null, last_firing: null,
      },
    ],
    ended: [],
    history: [
      {
        id: 'rtr-1', kind: 'routine', schedule_id: 'rt-1',
        name: 'nightly-notes', who: [{ id: null, name: 'Routine worker', kind: 'system' }],
        scope: 'global', project: null,
        fired_at: '2026-12-18T05:04:10Z', slot: '2026-12-18T05:00:00Z',
        outcome: 'succeeded', summary: 'Filed 3', cost_usd: 0.2468,
      },
    ],
  },
  facets: {
    agents: [{ id: 'meter-1', name: 'Meter' }, { id: 'ordu-1', name: 'Ordubashy' }],
    projects: [{ id: 'p-1', slug: 'studio', name: 'Studio' }],
    kinds: ['session', 'reminder', 'routine', 'task_snooze', 'task_due', 'system'],
  },
};

test('Scheduled tab is registered on Ordubashy pane and included in index.html', () => {
  const loaded = context();
  vm.runInContext(read('js/scheduled.js'), loaded);
  assert.equal(loaded.T_VIEW_LABEL.scheduled, 'Scheduled');
  assert.match(String(loaded.T_VIEW_ICON.scheduled), /<svg/);

  const pane = read('js/agentpane.js');
  assert.match(pane, /if \(view === "scheduled"\) \{ scheduledMount\(p\); return; \}/);
  const html = read('index.html');
  for (const asset of ['/js/scheduled.js', '/css/scheduled.css']) assert.ok(html.includes(asset), asset);

  const paneContext = vm.createContext({ window: {}, T_VIEW_LABEL: {}, T_VIEW_ICON: {}, setInterval() {} });
  vm.runInContext(read('js/testing-mode.js'), paneContext);
  vm.runInContext(read('js/agentpane.js'), paneContext);
  for (const testing of [false, true]) {
    paneContext.testingModeSetState(testing);
    assert.ok(paneContext.agentPaneViews('global', 'ordubashy').includes('scheduled'));
    assert.equal(paneContext.agentPaneViewAllowed('ordubashy', 'scheduled'), true);
  }
  for (const role of ['global-worker', 'learning-applier', null]) {
    assert.ok(!paneContext.agentPaneViews('global', role, [], false, 'agent-1').includes('scheduled'));
  }
});

function load(extra) {
  const loaded = context(extra);
  vm.runInContext(read('js/scheduled.js'), loaded);
  return loaded;
}
const NOW = Date.parse('2026-12-18T18:45:00Z'); // 2:45 PM in La Paz
const sections = html => [...html.matchAll(/data-section="([^"]+)"/g)].map(m => m[1]);
const rowOf = (html, attr) => html.split('<details class="sched-item"').find(part => part.includes(attr)) || '';
const line = row => row.split('</summary>')[0].replace(/<[^>]+>/g, ' ').replace(/^[^>]*>/, ' ').replace(/\s+/g, ' ').trim();

test('Upcoming lists every waiting item once, by day, with due reminders first', () => {
  const loaded = load();
  const html = loaded.scheduledRenderSections(SAMPLE_DATA, { view: 'upcoming', now: NOW });
  assert.deepEqual(sections(html), ['due_now', '2026-12-18', '2026-12-19', '2026-12-24', 'later']);
  assert.match(html, /<h2>Today<\/h2>/);
  assert.match(html, /<h2>Tomorrow<\/h2>/);
  assert.match(html, /<h2>Thu, Dec 24<\/h2>/);
  assert.equal(line(rowOf(html, 'data-id="wf-1"')), '3:00 PM reports/next-draft Hourly, 8 AM to 6 PM Meter Meter');
  assert.equal(line(rowOf(html, 'data-id="t-1"')), '10:00 AM Follow up with Helga Studio Ordubashy Ordubashy');
  assert.match(line(rowOf(html, 'data-id="t-due"')), /^Due Annual report/);
  assert.match(line(rowOf(html, 'data-id="rem-later"')), /^Jan 5 January report check/);
  // Ordinary states have no word on the row, and an ended alert is not upcoming.
  assert.doesNotMatch(line(rowOf(html, 'data-id="wf-1"')), /active|last ran/);
  assert.doesNotMatch(html, /Meet Edgar/);
  // The two tab cleanups are one row that lists both when opened.
  const cleanups = rowOf(html, 'data-collapse-group="browser_cleanup"');
  assert.match(line(cleanups), /^4:00 AM 2 daily tab cleanups/);
  assert.match(cleanups, /<li>4:20 AM · Meter<\/li>/);

  const due = { ...SAMPLE_DATA.groups.due_now[0], when_raw: { kind: 'cron', due_at: '2026-12-18T13:00:00Z' }, next_at: '2026-12-19T13:00:00Z' };
  const twice = { ...SAMPLE_DATA, groups: { ...SAMPLE_DATA.groups, due_now: [due], upcoming: [due], recurring: [due] } };
  assert.equal(loaded.scheduledRenderSections(twice, { view: 'upcoming', now: NOW }).match(/data-id="rem-due"/g).length, 1);
});

test('a schedule linked to Tasks lists them when opened, and says which are closed', () => {
  const loaded = load();
  const tasks = [{ id: 'ab12cd', title: 'Weekly report', status: 'open' }, { id: 'ef34gh', title: 'Old launch', status: 'done' }];
  const pairs = Object.fromEntries(loaded.scheduledItemDetails({ kind: 'session', when_raw: { tasks } }, 'UTC', NOW));
  assert.equal(pairs.Tasks, 'Weekly report (ab12cd) · Old launch (ef34gh, done)');
});

test('repeats are worded in the owner\'s time zone, not the schedule\'s', () => {
  const loaded = load();
  const words = (when_words, timezone, zone, next_at = '2026-12-22T04:43:00Z') => loaded.scheduledWhenWords({ when_words, timezone, next_at }, zone);
  assert.equal(words('Daily at 04:43', 'UTC', 'America/New_York'), 'Daily at 11:43 PM');
  assert.equal(words('Daily at 04:07, 16:07', 'America/Los_Angeles', 'America/La_Paz'), 'Daily at 8:07 AM and 8:07 PM');
  assert.equal(words('Mon at 02:00', 'UTC', 'America/New_York'), 'Sun at 9 PM');
  assert.equal(words('Mon at 02:00, 12:00', 'UTC', 'America/New_York'), 'Mon at 02:00, 12:00 (UTC)');
  assert.equal(words('Daily every hour 08:00–18:00', 'America/New_York', 'America/New_York'), 'Hourly, 8 AM to 6 PM');
  assert.equal(words('Cron 0 8-22/2 * * *', 'America/New_York', 'America/New_York'), 'Every 2 hours, 8 AM to 10 PM');
  assert.equal(words('Every 4 hours', 'UTC', 'America/New_York'), 'Every 4 hours');
});

test('Repeating lists what repeats, with paused schedules and their reason last', () => {
  const loaded = load();
  const routine = (id, name, reason) => ({
    id, kind: 'routine', system_kind: null, collapse_group: null, name, text: 'backups.pull',
    who: [{ id: null, name: 'System (project)', kind: 'system' }], scope: 'project',
    project: { id: 'p-9', slug: 'old', name: 'Old Project', archived: true },
    when_words: 'Every 6 hours', when_raw: { kind: 'cron', schedule: '15 */6 * * *', timezone: 'UTC' }, timezone: 'UTC',
    next_at: null, next_times: [], status: 'paused', status_reason: reason, created_by: 'Robin', approved_by: null,
    last_firing: { at: '2026-12-18T12:15:01Z', outcome: 'skipped_invalid', summary: reason, cost_usd: null }, archived_project: true,
  });
  const data = { ...SAMPLE_DATA, groups: { ...SAMPLE_DATA.groups, recurring: [routine('rt-gone', 'Old sync', 'program not available')] } };
  const html = loaded.scheduledRenderSections(data, { view: 'repeating', now: NOW });
  assert.deepEqual(sections(html), ['repeating', 'paused']);
  // The agent's name is not said twice on its own timer.
  assert.equal(line(rowOf(html, 'data-id="experience:extraction"')), 'Experience extraction Daily at 3 AM Learning Applier Learning Applier');
  assert.doesNotMatch(html, /Follow up with Helga|January report check/);
  const paused = rowOf(html, 'data-id="rt-gone"');
  assert.match(line(paused), /Old sync Program not available/);
  assert.match(paused, /<dt>Project<\/dt><dd>Old Project \(archived\)<\/dd>/);
  assert.doesNotMatch(loaded.scheduledRenderSections(data, { view: 'upcoming', now: NOW }), /Old sync/);
});

test('History lists runs by day, says only what went wrong, and keeps schedules that ended without a run', () => {
  const loaded = load();
  const run = SAMPLE_DATA.groups.history[0];
  const ended = {
    id: 'cl-watcher', kind: 'reminder', system_kind: 'browser_cleanup', collapse_group: null, name: 'Daily browser cleanup', text: 'Daily browser cleanup',
    who: [{ id: 'w-1', name: 'Watcher', kind: 'agent' }], scope: 'global', project: null, when_words: 'Daily at 04:20', when_raw: { kind: 'cron', schedule: '20 4 * * *' },
    timezone: 'America/La_Paz', next_at: null, next_times: [], status: 'cancelled', status_reason: 'recipient receives no reminders', created_by: 'Robin',
    approved_by: null, last_firing: null, ended_at: '2026-12-17T12:00:00Z',
  };
  const data = { ...SAMPLE_DATA, groups: { ...SAMPLE_DATA.groups, ended: [ended, { ...ended, id: run.schedule_id }],
    history: [run, { ...run, id: 'rtr-2', name: 'Weekly report', outcome: 'failed', summary: 'boom', cost_usd: 0.75 }] } };
  const html = loaded.scheduledRenderSections(data, { view: 'history', now: NOW });
  assert.deepEqual(sections(html), ['2026-12-18', '2026-12-17']);
  assert.doesNotMatch(line(rowOf(html, 'data-history-id="rtr-1"')), /succeeded|\$/);
  assert.match(rowOf(html, 'data-history-id="rtr-1"'), /<dd>\$0\.2468<\/dd>/);
  assert.match(rowOf(html, 'data-history-id="rtr-2"'), /class="sched-problem">failed</);
  const row = rowOf(html, 'data-history-id="cl-watcher"');
  assert.match(line(row), /cancelled/);
  assert.match(row, /recipient receives no reminders/);
  // The run log already has the other one.
  assert.equal(html.includes(`data-history-id="${run.schedule_id}"`), false);
});

test('the tab changes nothing, its rows open their own record, and the agent filter narrows every view', () => {
  const loaded = load();
  for (const view of ['upcoming', 'repeating', 'history']) {
    const html = loaded.scheduledRenderShell(SAMPLE_DATA, { view, filters: {} });
    assert.doesNotMatch(html, /<(a|form|input|textarea)\b/i);
    for (const tag of html.match(/<button\b[^>]*>/gi)) assert.match(tag, /data-sched-(view|open)="/);
  }
  const opens = (view, attr) => /data-sched-open="(\w+)" data-open-id="([^"]+)" data-open-project="([^"]*)"/.exec(rowOf(loaded.scheduledRenderSections(SAMPLE_DATA, { view, now: NOW }), attr))?.slice(1) || null;
  assert.deepEqual(opens('upcoming', 'data-id="t-1"'), ['task', 't-1', 'studio']);
  assert.deepEqual(opens('upcoming', 'data-id="t-due"'), ['task', 't-due', 'studio']);
  assert.deepEqual(opens('upcoming', 'data-id="rem-later"'), ['reminder', 'rem-later', '']);
  assert.equal(opens('upcoming', 'data-id="wf-1"'), null);
  assert.equal(opens('history', 'data-history-id="rtr-1"'), null);
  const source = read('js/scheduled.js');
  for (const forbidden of ['reminders_', 'broadcasts_', 'routines_', 'tasks_', 'schedules_message_', 'schedules_update', 'schedules_cancel']) {
    assert.equal(source.includes(forbidden), false, `Forbidden mutating reference: ${forbidden}`);
  }
  // The one request besides the list itself is the read that opens a reminder.
  assert.deepEqual(source.match(/post\([^;]*?'(\w+)'/g).map(call => /'(\w+)'$/.exec(call)[1]), ['schedules_get']);
  const byAgent = loaded.scheduledRenderSections(SAMPLE_DATA, { view: 'upcoming', filters: { agent: 'meter-1' }, now: NOW });
  assert.match(byAgent, /reports\/next-draft/);
  assert.doesNotMatch(byAgent, /Follow up with Helga/);
  assert.match(loaded.scheduledRenderSections(SAMPLE_DATA, { view: 'history', filters: { agent: 'meter-1' }, now: NOW }), /Nothing here for this agent/);
});

test('browser DOM: a repaint keeps the opened row and the reader\'s place', { skip: !available && 'Playwright/Chrome unavailable' }, async () => {
  const browser = await chromium.launch({ executablePath: executable });
  try {
    const page = await browser.newPage({ viewport: { width: 1000, height: 260 } });
    const errors = [];
    page.on('pageerror', err => errors.push(err.message));
    await page.setContent('<body style="margin:0"><aside class="tasks agpad" id="agpad" style="display:flex;flex-direction:column;height:260px;width:1000px"><div class="tbody" id="agpad-body" style="flex:1;min-height:0"></div></aside></body>');
    for (const file of ['app.css', 'css/shared.css', 'css/tasks.css', 'css/scheduled.css', 'css/theme-light.css']) await page.addStyleTag({ path: path.join(root, file) });
    await page.evaluate(sample => {
      window.esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
      window.$ = (selector, host = document) => host.querySelector(selector);
      window.coreData = value => value;
      window.T_VIEW_LABEL = {};
      window.T_VIEW_ICON = {};
      window.identityAvatar = (kind, name) => `<span class="identity-avatar identity-${kind}">${name}</span>`;
      window.agentPaneViewAllowed = (role, view) => role === 'ordubashy' && view === 'scheduled';
      window.uiFailure = () => 'The schedule could not be loaded.';
      window.api = async () => { if (window.down) throw new Error('down'); return sample; };
    }, SAMPLE_DATA);
    await page.addScriptTag({ path: path.join(root, 'js/feedback.js') });
    await page.addScriptTag({ path: path.join(root, 'js/scheduled.js') });
    await page.evaluate(() => {
      window.p = { workspaceRole: 'ordubashy', el: document.querySelector('#agpad'), view: 'scheduled' };
      scheduledMount(window.p);
    });
    await page.waitForSelector('.sched-row');
    const row = page.locator('[data-id="rem-later"]');
    await row.locator('summary').click();
    const before = await page.evaluate(() => { const body = document.querySelector('.sched-body'); body.scrollTop = 120; return body.scrollTop; });
    assert.ok(before > 0);
    await page.evaluate(() => window.p.scheduledMount.load());
    assert.equal(await page.evaluate(() => document.querySelector('.sched-body').scrollTop), before);
    assert.equal(await row.getAttribute('open'), '');
    assert.equal(await page.locator('.sched-item[open]').count(), 1);
    assert.match(await row.locator('.sched-detail').textContent(), /Created by\s*Ordubashy/);

    // A refresh that fails keeps the list, says so above it, and Retry reads again.
    await page.evaluate(() => { window.down = true; return window.p.scheduledMount.load(); });
    assert.match(await page.locator('.sched-stale').textContent(), /Could not refresh\. Retry/);
    assert.equal(await row.count(), 1);
    await page.evaluate(() => { window.down = false; });
    await page.click('[data-sched-retry]');
    await page.waitForFunction(() => !document.querySelector('.sched-stale'));

    await page.click('[data-sched-view="repeating"]');
    assert.equal(await page.locator('.sched-item[open]').count(), 0);
    await page.selectOption('[data-sched-filter="agent"]', 'meter-1');
    assert.equal(await page.locator('.sched-row').count(), 2);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});
