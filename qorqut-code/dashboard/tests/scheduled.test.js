'use strict';
// The read-only Scheduled tab: registration, rendering, collapsing, timezone display, and strict read-only invariants.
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

test('renders sample data read-only with collapsed cleanups/alerts and zero editor links or mutations', () => {
  const loaded = context();
  vm.runInContext(read('js/scheduled.js'), loaded);
  const html = loaded.scheduledRenderShell(SAMPLE_DATA, { view: 'all', filters: {} });

  // Groups, timezone, cost, and collapsed lines appear.
  assert.match(html, /America\/La_Paz/);
  assert.match(html, /Reply to partner/);
  assert.match(html, /reports\/next-draft/);
  assert.match(html, /Follow up with Helga/);
  assert.match(html, /January report check/);
  assert.match(html, /Annual report/);
  assert.match(html, /2 daily tab cleanups/);
  assert.doesNotMatch(html, /🧹/);
  assert.match(html, /1 calendar alert/);
  assert.match(html, /In 5 min: Meet Edgar at 12:00 PM/);
  assert.match(html, /\$0\.2468/);

  // Strictly read-only: only view-switch buttons exist, NO links (<a), NO forms, NO mutating controls.
  assert.equal(/<a\b/i.test(html), false);
  assert.equal(/<form\b/i.test(html), false);
  assert.equal(/<input\b/i.test(html), false);
  assert.equal(/<textarea\b/i.test(html), false);
  const buttonTags = html.match(/<button\b[^>]*>/gi) || [];
  assert.ok(buttonTags.length > 0);
  for (const tag of buttonTags) {
    assert.match(tag, /data-sched-view="/, `Unexpected button: ${tag}`);
  }
  const source = read('js/scheduled.js');
  for (const forbidden of ['post(', 'reminders_', 'broadcasts_', 'routines_', 'tasks_', 'tOpenTask', 'openReminder']) {
    assert.equal(source.includes(forbidden), false, `Forbidden mutating/editor reference: ${forbidden}`);
  }
});

test('ended browser-cleanup reminders of the Watcher and the Learning Applier show why they ended', () => {
  const loaded = context();
  vm.runInContext(read('js/scheduled.js'), loaded);
  const reason = 'recipient receives no reminders';
  const ended = (id, who) => ({
    id, kind: 'reminder', system_kind: 'browser_cleanup', collapse_group: null,
    name: 'Daily browser cleanup', text: 'Daily browser cleanup', who: [who], scope: 'global', project: null,
    when_words: 'Daily at 04:20', when_raw: { kind: 'cron', schedule: '20 4 * * *' }, timezone: 'America/La_Paz',
    next_at: null, next_times: [], status: 'cancelled', status_reason: reason, created_by: 'Robin', approved_by: null,
    last_firing: null, ended_at: '2026-12-18T12:00:00Z',
  });
  const data = { ...SAMPLE_DATA, groups: { ...SAMPLE_DATA.groups, ended: [
    ended('cl-watcher', { id: 'w-1', name: 'Watcher', kind: 'agent' }),
    ended('cl-applier', { id: 'la-1', name: 'Learning Applier', kind: 'agent' }),
  ] } };
  const html = loaded.scheduledRenderShell(data, { view: 'ended', filters: {} });
  for (const id of ['cl-watcher', 'cl-applier']) {
    const row = html.split('<div class="sched-row"').find(part => part.includes(`data-id="${id}"`));
    assert.ok(row, `${id} is listed`);
    assert.match(row, /cancelled \(recipient receives no reminders\)/, id);
  }
});

test('a paused script schedule shows why it is paused, and a script firing shows its cost', () => {
  const loaded = context();
  vm.runInContext(read('js/scheduled.js'), loaded);
  const routine = (id, name, reason) => ({
    id, kind: 'routine', system_kind: null, collapse_group: null, name, text: 'backups.pull',
    who: [{ id: null, name: 'System (project)', kind: 'system' }], scope: 'project',
    project: { id: 'p-9', slug: 'old', name: 'Old Project', archived: true },
    when_words: 'Every 6 hours', when_raw: { kind: 'cron', schedule: '15 */6 * * *', timezone: 'UTC' }, timezone: 'UTC',
    next_at: null, next_times: [], status: 'paused', status_reason: reason, created_by: 'Robin', approved_by: null,
    last_firing: { at: '2026-12-18T12:15:01Z', outcome: 'skipped_invalid', summary: reason, cost_usd: null }, archived_project: true,
  });
  const data = { ...SAMPLE_DATA, groups: { ...SAMPLE_DATA.groups, recurring: [
    routine('rt-archived', 'Old site backup', 'Its project is archived'),
    routine('rt-gone', 'Old sync', 'program not available'),
  ], history: [{
    id: 'fir-rt-claimed', kind: 'routine', schedule_id: 'rt-new', name: 'Weekly report',
    who: [{ id: null, name: 'Routine worker', kind: 'system' }], scope: 'global', project: null,
    fired_at: '2026-12-14T06:00:01Z', slot: '2026-12-14T06:00:00Z', outcome: 'failed', summary: 'boom', cost_usd: 0.75,
  }] } };
  const html = loaded.scheduledRenderShell(data, { view: 'recurring', filters: {} });
  assert.match(html, /paused \(Its project is archived\)/);
  assert.match(html, /paused \(program not available\)/);
  const log = loaded.scheduledRenderShell(data, { view: 'history', filters: {} });
  assert.match(log, /\$0\.7500/);
  assert.match(log, /Weekly report/);
});

test('filters narrow by agent, kind and project without mutating state', () => {
  const loaded = context();
  vm.runInContext(read('js/scheduled.js'), loaded);
  const byAgent = loaded.scheduledRenderSections(SAMPLE_DATA, { view: 'all', filters: { agent: 'meter-1' } });
  assert.match(byAgent, /reports\/next-draft/);
  assert.doesNotMatch(byAgent, /Follow up with Helga/);

  const byProject = loaded.scheduledRenderSections(SAMPLE_DATA, { view: 'all', filters: { project: 'p-1' } });
  assert.match(byProject, /Follow up with Helga/);
  assert.match(byProject, /Annual report/);
  assert.doesNotMatch(byProject, /reports\/next-draft/);
});

test('renders row text in plain words with kind icons, avatars, single next time and no raw cron or ISO timestamps', () => {
  const loaded = context();
  vm.runInContext(read('js/scheduled.js'), loaded);
  const now = Date.parse('2026-12-19T18:00:00Z'); // 10:00 AM America/Los_Angeles
  const data = {
    generated_at: '2026-12-19T18:00:00Z',
    operational_timezone: 'America/Los_Angeles',
    groups: {
      due_now: [
        {
          id: 'rem-morning', kind: 'reminder', system_kind: null, collapse_group: null,
          name: 'Morning check', text: 'Morning check',
          who: [{ id: 'owner-1', name: 'Robin', kind: 'human' }],
          scope: 'global', project: null,
          when_words: 'Daily at 04:07, 16:07',
          when_raw: { kind: 'cron', cron: '7 4,16 * * *', timezone: 'America/Los_Angeles' },
          timezone: 'America/Los_Angeles',
          next_at: '2026-12-19T20:00:00Z',
          next_times: ['2026-12-19T20:00:00Z', '2026-12-20T00:07:00Z', '2026-12-20T12:07:00Z'],
          status: 'due', created_by: 'Ordubashy', approved_by: null,
          last_firing: { at: '2026-12-19T18:00:00Z', outcome: 'published', summary: 'via telegram', cost_usd: null },
        },
      ],
      upcoming: [
        // Duplicate of due_now item must not repeat in All view.
        {
          id: 'rem-morning', kind: 'reminder', system_kind: null, collapse_group: null,
          name: 'Morning check', text: 'Morning check',
          who: [{ id: 'owner-1', name: 'Robin', kind: 'human' }],
          scope: 'global', project: null,
          when_words: 'Daily at 04:07, 16:07',
          when_raw: { kind: 'cron', cron: '7 4,16 * * *', timezone: 'America/Los_Angeles' },
          timezone: 'America/Los_Angeles',
          next_at: '2026-12-19T20:00:00Z',
          next_times: ['2026-12-19T20:00:00Z'],
          status: 'due', created_by: 'Ordubashy', approved_by: null,
          last_firing: { at: '2026-12-19T18:00:00Z', outcome: 'pending', summary: 'via telegram', cost_usd: null },
        },
        {
          id: 't-snooze', kind: 'task_snooze', system_kind: null, collapse_group: null,
          name: 'Follow up with Helga', text: 'Follow up with Helga',
          who: [{ id: 'ordu-1', name: 'Ordubashy', kind: 'agent' }],
          scope: 'project', project: { id: 'p-1', slug: 'studio', name: 'Studio', archived: false },
          when_words: 'Wakes up at scheduled time',
          when_raw: { kind: 'snooze', snoozed_until: '2026-12-20T16:07:00Z' },
          timezone: 'America/Los_Angeles',
          next_at: '2026-12-20T16:07:00Z', next_times: ['2026-12-20T16:07:00Z'],
          status: 'snoozed', created_by: 'Robin', approved_by: null, last_firing: null,
        },
      ],
      recurring: [
        // Also duplicated across recurring and due_now.
        {
          id: 'rem-morning', kind: 'reminder', system_kind: null, collapse_group: null,
          name: 'Morning check', text: 'Morning check',
          who: [{ id: 'owner-1', name: 'Robin', kind: 'human' }],
          scope: 'global', project: null,
          when_words: 'Daily at 04:07, 16:07',
          when_raw: { kind: 'cron', cron: '7 4,16 * * *', timezone: 'America/Los_Angeles' },
          timezone: 'America/Los_Angeles',
          next_at: '2026-12-19T20:00:00Z',
          next_times: ['2026-12-19T20:00:00Z'],
          status: 'due', created_by: 'Ordubashy', approved_by: null,
          last_firing: null,
        },
      ],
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
      later: [], system: [], ended: [], history: [],
    },
    facets: { agents: [], projects: [], kinds: [] },
  };
  const html = loaded.scheduledRenderSections(data, { view: 'all', filters: {}, now });

  // Deduplication: rem-morning appears once (in due_now), not repeated in upcoming or recurring.
  assert.equal(html.match(/data-id="rem-morning"/g)?.length, 1);
  assert.doesNotMatch(html, /data-section="recurring"/);

  // Plain-words schedule, relative next times in owner zone, short last-sent wording, kind icons & avatars.
  assert.match(html, /Daily at 4:07 AM and 4:07 PM/);
  assert.match(html, /in 2 h/);
  assert.match(html, /tomorrow 8:07 AM/);
  assert.match(html, /last sent 10 AM via Telegram/);
  assert.match(html, /Due Dec 24/);
  assert.match(html, /class="sched-kind-icon"/);
  assert.match(html, /class="identity-avatar identity-founder"/);
  assert.match(html, /class="identity-avatar identity-agent"/);

  // No raw cron or raw ISO timestamps in visible text (only in title tooltips at most).
  const visibleText = html.replace(/\s+title="[^"]*"/g, '').replace(/<[^>]+>/g, ' ');
  assert.doesNotMatch(visibleText, /7 4,16 \* \* \*/);
  assert.doesNotMatch(visibleText, /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/);
  assert.doesNotMatch(visibleText, /2026-12-24/);

  // Switching directly to Upcoming still shows the upcoming items when viewed on its own.
  const upcomingOnly = loaded.scheduledRenderSections(data, { view: 'upcoming', filters: {}, now });
  assert.equal(upcomingOnly.match(/data-id="rem-morning"/g)?.length, 1);
  assert.equal(upcomingOnly.match(/data-id="t-snooze"/g)?.length, 1);
});

test('browser DOM renders scheduled tab with no links or mutating controls', { skip: !available && 'Playwright/Chrome unavailable' }, async () => {
  const browser = await chromium.launch({ executablePath: executable });
  try {
    const page = await browser.newPage({ viewport: { width: 1000, height: 700 } });
    const errors = [];
    page.on('pageerror', err => errors.push(err.message));
    await page.setContent('<body style="margin:0"><aside class="tasks agpad" id="agpad" style="display:flex;flex-direction:column;height:700px;width:1000px"><div class="tbody" id="agpad-body" style="flex:1;min-height:0"></div></aside></body>');
    for (const file of ['app.css', 'css/tasks.css', 'css/agent-work.css', 'css/scheduled.css', 'css/theme-light.css']) {
      await page.addStyleTag({ path: path.join(root, file) });
    }
    await page.evaluate(sample => {
      window.esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
      window.$ = (selector, host = document) => host.querySelector(selector);
      window.coreData = value => value;
      window.T_VIEW_LABEL = {};
      window.T_VIEW_ICON = {};
      window.SJ_ZONE = 'America/La_Paz';
      window.sjConfigure = () => {};
      window.sjDateTime = (value, _opts, zone) => `${value} (${zone || 'America/La_Paz'})`;
      window.identityAvatar = (kind, name) => `<span class="identity-avatar identity-${kind}">${name}</span>`;
      window.globalAgentProfile = () => null;
      window.agentPaneViewAllowed = (role, view) => role === 'ordubashy' && view === 'scheduled';
      window.api = async path => {
        if (path !== '/root/scheduled') throw new Error('Unexpected endpoint: ' + path);
        return sample;
      };
    }, SAMPLE_DATA);
    await page.addScriptTag({ path: path.join(root, 'js/scheduled.js') });
    await page.evaluate(() => {
      window.p = { workspaceRole: 'ordubashy', el: document.querySelector('#agpad'), view: 'scheduled' };
      scheduledMount(window.p);
    });
    await page.waitForSelector('.sched-row');
    const summary = await page.evaluate(() => {
      const rootEl = document.querySelector('#agpad-body');
      const buttons = Array.from(rootEl.querySelectorAll('button')).map(b => b.getAttribute('data-sched-view'));
      const dueEl = rootEl.querySelector('.sched-status-due');
      const vbtnEl = rootEl.querySelector('.sched-vbtn[aria-pressed="false"]');
      return {
        links: rootEl.querySelectorAll('a').length,
        inputs: rootEl.querySelectorAll('input, textarea, form').length,
        buttons,
        cleanups: rootEl.querySelector('[data-collapse-group="browser_cleanup"] .ttl')?.textContent?.trim(),
        cleanupsLine: rootEl.querySelector('[data-collapse-group="browser_cleanup"] .sched-line')?.textContent?.trim(),
        cleanupsIcon: rootEl.querySelectorAll('[data-collapse-group="browser_cleanup"] .sched-kind-icon svg').length,
        alerts: rootEl.querySelector('[data-collapse-group="calendar_alert"] .ttl')?.textContent?.trim(),
        alertsLine: rootEl.querySelector('[data-collapse-group="calendar_alert"] .sched-line')?.textContent?.trim(),
        dueColor: dueEl ? getComputedStyle(dueEl).color : '',
        vbtnBg: vbtnEl ? getComputedStyle(vbtnEl).backgroundColor : '',
        visibleText: rootEl.textContent,
      };
    });
    assert.deepEqual(errors, []);
    assert.equal(summary.links, 0);
    assert.equal(summary.inputs, 0);
    assert.ok(summary.buttons.every(v => typeof v === 'string' && v.length > 0));
    assert.equal(summary.cleanups, '2 daily tab cleanups');
    assert.equal(summary.cleanupsIcon, 1);
    assert.match(summary.cleanupsLine, /Meter.*Ordubashy/);
    assert.equal(summary.alerts, '1 calendar alert');
    assert.match(summary.alertsLine, /Robin.*In 5 min: Meet Edgar at 12:00 PM/);
    assert.notEqual(summary.dueColor, '');
    assert.equal(summary.vbtnBg, 'rgba(0, 0, 0, 0)');
    assert.doesNotMatch(summary.visibleText, /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/);
    assert.doesNotMatch(summary.visibleText, /0 8-18 \* \* \*/);

    // Light theme keeps transparent view buttons and clean contrast.
    await page.evaluate(() => { document.documentElement.setAttribute('data-theme', 'light'); });
    const lightVbtnBg = await page.evaluate(() => getComputedStyle(document.querySelector('.sched-vbtn[aria-pressed="false"]')).backgroundColor);
    assert.equal(lightVbtnBg, 'rgba(0, 0, 0, 0)');

    // View switch and filter work client-side without mutations.
    await page.click('[data-sched-view="due_dates"]');
    assert.equal(await page.locator('[data-section]').count(), 1);
    assert.equal(await page.locator('[data-section="due_dates"]').count(), 1);
    await page.click('[data-sched-view="all"]');
    await page.selectOption('[data-sched-filter="kind"]', 'session');
    assert.equal(await page.locator('.sched-row').count(), 1);
    assert.equal(await page.locator('a, input, textarea, form').count(), 0);
  } finally {
    await browser.close();
  }
});

test('browser DOM shows the reason a script schedule is paused, and its cost', { skip: !available && 'Playwright/Chrome unavailable' }, async () => {
  const browser = await chromium.launch({ executablePath: executable });
  try {
    const page = await browser.newPage({ viewport: { width: 1000, height: 700 } });
    const errors = [];
    page.on('pageerror', err => errors.push(err.message));
    await page.setContent('<body style="margin:0"><aside class="tasks agpad" id="agpad" style="display:flex;flex-direction:column;height:700px;width:1000px"><div class="tbody" id="agpad-body" style="flex:1;min-height:0"></div></aside></body>');
    for (const file of ['app.css', 'css/tasks.css', 'css/agent-work.css', 'css/scheduled.css', 'css/theme-light.css']) await page.addStyleTag({ path: path.join(root, file) });
    const routine = (id, name, reason) => ({
      id, kind: 'routine', system_kind: null, collapse_group: null, name, text: 'backups.pull',
      who: [{ id: null, name: 'System (project)', kind: 'system' }], scope: 'project',
      project: { id: 'p-9', slug: 'old', name: 'Old Project', archived: true },
      when_words: 'Every 6 hours', when_raw: { kind: 'cron', schedule: '15 */6 * * *', timezone: 'UTC' }, timezone: 'UTC',
      next_at: null, next_times: [], status: 'paused', status_reason: reason, created_by: 'Robin', approved_by: null,
      last_firing: { at: '2026-12-18T12:15:01Z', outcome: 'skipped_invalid', summary: reason, cost_usd: null }, archived_project: true,
    });
    const sample = { ...SAMPLE_DATA, groups: { ...SAMPLE_DATA.groups, upcoming: [], later: [], due_now: [], due_dates: [], system: [], ended: [],
      recurring: [routine('rt-archived', 'Old site backup', 'Its project is archived'), routine('rt-gone', 'Old sync', 'program not available')],
      history: [{ id: 'fir-rt-claimed', kind: 'routine', schedule_id: 'rt-new', name: 'Weekly report',
        who: [{ id: null, name: 'Routine worker', kind: 'system' }], scope: 'global', project: null,
        fired_at: '2026-12-14T06:00:01Z', slot: '2026-12-14T06:00:00Z', outcome: 'failed', summary: 'boom', cost_usd: 0.75 }] } };
    await page.evaluate(data => {
      window.esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
      window.$ = (selector, host = document) => host.querySelector(selector);
      window.coreData = value => value;
      window.T_VIEW_LABEL = {};
      window.T_VIEW_ICON = {};
      window.SJ_ZONE = 'UTC';
      window.sjConfigure = () => {};
      window.sjDateTime = (value, _opts, zone) => `${value} (${zone || 'UTC'})`;
      window.identityAvatar = (kind, name) => `<span class="identity-avatar identity-${kind}">${name}</span>`;
      window.globalAgentProfile = () => null;
      window.agentPaneViewAllowed = (role, view) => role === 'ordubashy' && view === 'scheduled';
      window.api = async path => { if (path !== '/root/scheduled') throw new Error('Unexpected endpoint: ' + path); return data; };
    }, sample);
    await page.addScriptTag({ path: path.join(root, 'js/scheduled.js') });
    await page.evaluate(() => {
      window.p = { workspaceRole: 'ordubashy', el: document.querySelector('#agpad'), view: 'scheduled' };
      scheduledMount(window.p);
    });
    await page.waitForSelector('.sched-row');
    const archived = await page.locator('[data-id="rt-archived"] .sched-status').textContent();
    const gone = await page.locator('[data-id="rt-gone"] .sched-status').textContent();
    assert.equal(archived.trim(), 'paused (Its project is archived)');
    assert.equal(gone.trim(), 'paused (program not available)');
    assert.match(await page.locator('[data-id="rt-archived"]').textContent(), /last skipped/);
    assert.match(await page.locator('[data-history-id="fir-rt-claimed"]').textContent(), /\$0\.7500/);
    assert.deepEqual(errors, []);
    assert.equal(await page.locator('a, input, textarea, form').count(), 0);
  } finally {
    await browser.close();
  }
});
