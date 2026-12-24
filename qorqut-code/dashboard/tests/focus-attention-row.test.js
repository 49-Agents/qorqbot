'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Browser checks are optional. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const browserTest = (name, fn) => test(name, {skip: (!chromium || !executable || !fs.existsSync(executable)) && 'Local Playwright Chromium is unavailable'}, fn);
const root = path.join(__dirname, '..');
const ZAP_PATH = 'M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z';

browserTest('retry buttons at the end of a full Focus attention row keep it one chip high', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await browser.newPage({viewport: {width: 700, height: 700}});
    const chips = Array.from({length: 20}, () => '<button type="button" class="focus-signoff-chip"><span class="attention-signoff"><svg viewBox="0 0 24 24"><path d="M3 5h18v14H3z"/></svg></span></button>').join('');
    const retry = ['signoffs', 'reminders', 'calendar'].map(name => `<button type="button" class="quiet" data-${name}-retry>Retry ${name}</button>`).join('');
    await page.setContent(`<body class="agent-workspace-app"><div class="agfocus" style="width:600px"><section class="attention-queue agfocus-queues"><div class="attention-stack agfocus-surfaces">
      <div class="agfocus-fixed"><button type="button" class="attention-chip agfocus-surface-chip">N</button></div><span class="agfocus-divider"></span>
      <div class="agfocus-surface-board focus-signoff-queue" role="group">${chips}${retry}</div></div></section></div></body>`);
    for (const file of ['app.css', 'css/agent-focus.css', 'css/agent-workspace.css']) await page.addStyleTag({path: path.join(root, file)});
    const sizes = await page.evaluate(() => {
      const row = document.querySelector('.agfocus-surface-board'), chip = row.querySelector('.focus-signoff-chip');
      return {row: row.getBoundingClientRect().height, chip: chip.getBoundingClientRect().height, overflow: row.scrollWidth > row.clientWidth,
        retry: [...row.querySelectorAll('.quiet')].map(b => ({height: b.getBoundingClientRect().height, width: b.getBoundingClientRect().width, text: b.scrollWidth <= b.clientWidth + 1}))};
    });
    assert.equal(sizes.overflow, true);
    // The row may add the room a horizontal scrollbar takes, never a button's wrapped text.
    assert.ok(sizes.row <= sizes.chip + 20, `row ${sizes.row}px for ${sizes.chip}px chips`);
    for (const button of sizes.retry) {
      assert.ok(button.height <= sizes.chip, `retry button ${button.height}px tall`);
      assert.ok(button.width > 60 && button.text, 'retry text stays on one line at full width');
    }
  } finally { await browser.close(); }
});

browserTest('session-creation Signoffs wear the lightning icon and group 3 pending cards into one chip whose list shows all 3', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await browser.newPage({viewport: {width: 700, height: 700}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.setContent(`<body class="agent-workspace-app"><div class="agfocus" style="width:600px">
      <section class="attention-queue agfocus-queues"><div class="attention-stack agfocus-surfaces">
        <div class="agfocus-fixed"><button type="button" class="attention-chip agfocus-surface-chip">N</button></div><span class="agfocus-divider"></span>
        <div class="agfocus-surface-board focus-signoff-queue" role="group"></div>
      </div></section>
      <section class="agfocus-surface" hidden><div class="agfocus-surface-bar"><button type="button" class="agfocus-close">Close</button><span class="agfocus-surface-title"></span></div><div class="agfocus-surface-body"><div class="agfocus-expansion-content"></div></div></section>
    </div></body>`);
    for (const file of ['app.css', 'css/agent-focus.css', 'css/agent-workspace.css']) await page.addStyleTag({path: path.join(root, file)});
    await page.evaluate(() => {
      const t = n => new Date(1_700_000_000_000 + n * 1000).toISOString();
      window.__rows = [
        {id: 's3', title: 'Scheduled session', state: 'pending', operation_name: 'schedules_session_set', proposal_revision: 1, payload_hash: 'h3', created_at: t(30), proposer_display_name: 'Ordubashy'},
        {id: 's1', title: 'Start research', state: 'pending', operation_name: 'sessions_start', proposal_revision: 1, payload_hash: 'h1', created_at: t(10), proposer_display_name: 'Ordubashy'},
        {id: 's2', title: 'Start review', state: 'pending', operation_name: 'sessions_start', proposal_revision: 1, payload_hash: 'h2', created_at: t(20), proposer_display_name: 'Alice'},
      ];
      window.__opened = [];
      window.esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
      window.coreData = r => r;
      window.accessLost = () => false;
      window.toast = () => {};
      window.remAttempts = new Map();
      window.remVerifiedOwner = async () => 'o1';
      window.api = async url => url.startsWith('/root/signoffs') ? {items: window.__rows.map(r => ({...r})), next_cursor: null} : {items: []};
      window.post = async () => ({items: []});
      let currentSession = null, dispose = null;
      window.focusExpansion = {
        async open({title, mount}) {
          if (currentSession) await currentSession.close();
          const shell = document.querySelector('.agfocus-surface'), bar = shell.querySelector('.agfocus-surface-bar');
          const host = shell.querySelector('.agfocus-expansion-content');
          bar.querySelectorAll('.agfocus-surface-action').forEach(el => el.remove());
          host.replaceChildren();
          shell.hidden = false;
          shell.querySelector('.agfocus-surface-title').textContent = title;
          const listeners = [];
          const session = {
            isCurrent: () => currentSession === session,
            setTitle(v) { shell.querySelector('.agfocus-surface-title').textContent = v; },
            addHeaderAction(node) { node.classList.add('agfocus-surface-action'); bar.append(node); },
            onDispose(fn) { listeners.push(fn); },
            async close() {
              if (!this.isCurrent()) return false;
              dispose?.(); dispose = null; currentSession = null;
              listeners.forEach(fn => fn()); host.replaceChildren(); shell.hidden = true;
              return true;
            },
          };
          currentSession = session;
          dispose = mount(host, session);
          return session;
        },
      };
    });
    await page.addScriptTag({path: path.join(root, 'js/attention-queue.js')});

    const icons = await page.evaluate(() => ({
      start: attentionQueue.signoffIcon({operation_name: 'sessions_start'}),
      sched: attentionQueue.signoffIcon({operation_name: 'schedules_session_set'}),
      typeSave: attentionQueue.signoffIcon({operation_name: 'sessions_type_save'}),
      expert: attentionQueue.signoffIcon({operation_name: 'expert_message_send'}),
      generic: attentionQueue.signoffIcon({operation_name: 'generic_change'}),
      toRead: attentionQueue.signoffIcon({operation_name: 'sessions_start', to_read: true}),
    }));
    for (const html of [icons.start, icons.sched, icons.typeSave]) {
      assert.match(html, /data-signoff-kind="session"/);
      assert.ok(html.includes(`<path d="${ZAP_PATH}"/>`), 'uses the Expert lightning bolt SVG path');
    }
    assert.match(icons.expert, /data-signoff-kind="expert"/);
    assert.match(icons.generic, /data-signoff-kind="approval"/);
    assert.match(icons.toRead, /data-signoff-kind="read"/);

    await page.evaluate(() => {
      const host = document.querySelector('.focus-signoff-queue');
      attentionQueue.mountSignoffs(host, null, item => {
        window.__opened.push(item.id);
        return window.focusExpansion.open({title: item.title, mount(box) { box.textContent = item.id; return () => {}; }});
      });
    });

    const chip = page.locator('[data-signoff-group="session"]');
    await chip.waitFor();
    assert.equal(await page.locator('.focus-signoff-chip').count(), 1);
    assert.equal(await page.locator('[data-signoff-key]').count(), 0);
    assert.equal(await chip.locator('.focus-group-count').textContent(), '3');
    assert.equal(await chip.locator('.attention-signoff').getAttribute('data-signoff-kind'), 'session');
    assert.equal(await chip.locator('path').getAttribute('d'), ZAP_PATH);
    assert.match(await chip.getAttribute('aria-label'), /^Sessions · 3/);

    await chip.click();
    await page.waitForSelector('.focus-queue-row[data-queue-id="s1"]');
    assert.equal(await page.locator('.agfocus-surface-title').textContent(), 'Sessions · 3');
    assert.equal(await chip.getAttribute('aria-current'), 'true');
    const listed = await page.locator('.focus-queue-row').evaluateAll(rows => rows.map(row => ({
      id: row.dataset.queueId,
      title: row.querySelector('.focus-queue-title')?.textContent,
      kind: row.querySelector('.attention-signoff')?.getAttribute('data-signoff-kind'),
      path: row.querySelector('.attention-signoff path')?.getAttribute('d'),
      label: row.getAttribute('aria-label'),
    })));
    assert.deepEqual(listed.map(r => r.id), ['s1', 's2', 's3']);
    assert.deepEqual(listed.map(r => r.title), ['Start research', 'Start review', 'Scheduled session']);
    for (const row of listed) {
      assert.equal(row.kind, 'session');
      assert.equal(row.path, ZAP_PATH);
      assert.match(row.label, /^Session: /);
    }

    await page.locator('.focus-queue-row[data-queue-id="s2"]').click();
    assert.deepEqual(await page.evaluate(() => window.__opened), ['s2']);
    assert.equal(await page.locator('.focus-queue-back').textContent(), '← Sessions');
    await page.locator('.focus-queue-back').click();
    await page.waitForSelector('.focus-queue-row[data-queue-id="s1"]');
    assert.equal(await page.locator('.focus-queue-row').count(), 3);
    await chip.click();
    assert.equal(await page.locator('.focus-queue-row').count(), 0);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
