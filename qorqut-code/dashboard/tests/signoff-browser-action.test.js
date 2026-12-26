'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {pathToFileURL} = require('node:url');
const path = require('node:path');
const fs = require('node:fs');
const vm = require('node:vm');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const browserTest = (name, run) => test(name, {skip: !available && 'Local Playwright Chromium is unavailable'}, run);
const fixture = pathToFileURL(path.join(__dirname, 'fixtures/signoff-browser-action.html')).href;
const AGENT = '3f6c1b9e-2a47-4d1e-9b0c-5e8a7d2c4f10', TAB = 'A1B2C3D4E5F60718293A4B5C6D7E8F90';

// The chip, evaluated from the real attention-queue.js with the dashboard globals stubbed.
const queueSource = fs.readFileSync(path.join(__dirname, '..', 'js', 'attention-queue.js'), 'utf8');
const browserSvg = /browser: '(<svg[^']*<\/svg>)'/.exec(fs.readFileSync(path.join(__dirname, '..', 'js', 'chat-view.js'), 'utf8'))[1];
function chip() {
  const body = queueSource.slice(queueSource.indexOf('  const messageOperations='), queueSource.indexOf('  function paint(host){'));
  const context = {window: {}, esc: s => String(s ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c])),
    T_VIEW_ICON: {}, CHAT_VIEW_ICONS: {browser: browserSvg}, SG_BELL: ''};
  vm.createContext(context);
  vm.runInContext(`(()=>{${body}\nthis.api={signoffIcon,label,button,askKind};})()`, context);
  return context.api;
}

test('a browser action chip wears the browser icon, says Browser and leaves other chips unchanged', () => {
  const q = chip();
  const row = {kind: 'signoff', id: 's1', title: 'Sign in to Mercury'};
  for (const item of [{...row, asks: 'browser_action'}, {...row, input: {kind: 'browser_action'}}]) {
    const icon = q.signoffIcon(item);
    assert.match(icon, /data-signoff-kind="browser"/);
    assert.ok(icon.includes('<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18"/>'), 'the browser icon of Chat\'s tab card');
    assert.equal(q.label(item), 'Browser · Sign in to Mercury');
    assert.match(q.button(item), /aria-label="Browser · Sign in to Mercury"/);
  }
  // A question is still the bold question mark, a request the open circle, a review the clipboard; labels as before.
  const question = {...row, asks: 'question'}, request = {...row, asks: 'request'}, review = {...row, operation_name: 'x'};
  assert.match(q.signoffIcon(question), /data-signoff-kind="question"[^>]*><svg[^>]*><text /);
  assert.match(q.signoffIcon(request), /data-signoff-kind="request"/);
  assert.match(q.signoffIcon(review), /data-signoff-kind="approval"/);
  assert.deepEqual([question, request, review].map(q.label), ['Question · Sign in to Mercury', 'Request · Sign in to Mercury', 'Review · Sign in to Mercury']);
  // A Delta proposal (its request key) wears the graduation cap; another request keeps the circle.
  const delta = {...row, asks: 'request', title: 'Delta proposal 4: Shorter replies', request_key: 'agentic-delta-proposal:p1:1'};
  assert.match(q.signoffIcon(delta), /data-signoff-kind="learning"/);
  assert.ok(q.signoffIcon(delta).includes('M2 9l10-5 10 5-10 5L2 9Z'), 'the graduation cap');
  assert.match(q.signoffIcon({...request, request_key: 'other:p1'}), /data-signoff-kind="request"/);
  assert.equal(q.askKind({asks: true}), 'question');
  assert.equal(q.askKind({input: {kind: 'request'}}), 'request');
  assert.equal(q.askKind({input: {kind: 'draft_review'}}), null);
});

browserTest('the chip opens the browser action panel: heading, live view, note, Later and two answers, no radios', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable, args: ['--allow-file-access-from-files']});
  try {
    const page = await browser.newPage({viewport: {width: 800, height: 700}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(fixture);
    await page.addScriptTag({path: path.join(__dirname, '../js/attention-queue.js')});
    await page.evaluate(() => { const host = document.createElement('div'); host.className = 'focus-signoff-queue'; document.querySelector('.agfocus').prepend(host); attentionQueue.mountSignoffs(host); });
    const chipEl = page.locator('[data-signoff-group="browser"]');
    await chipEl.waitFor();
    assert.equal(await chipEl.getAttribute('aria-label'), 'Browser actions · 3');
    assert.equal(await chipEl.locator('.focus-group-count').textContent(), '3');
    assert.equal(await chipEl.locator('.attention-signoff').getAttribute('data-signoff-kind'), 'browser');
    assert.equal(await chipEl.locator('svg').count(), 1);
    await chipEl.click();await page.locator('.focus-queue-row[data-queue-id="browser"]').click();
    await page.waitForSelector('.sg-row[data-id="browser"] .sg-actions [data-answer]:not([disabled])');
    const panel = await page.evaluate(() => {
      const row = document.querySelector('.sg-row[data-id="browser"]'), live = row.querySelector('.sg-browser-tab .aglive');
      return {heading: row.querySelector('.sg-browser-heading').textContent, explanation: row.querySelector('.sg-rationale').textContent,
        radios: row.querySelectorAll('[role="radio"],[role="radiogroup"],[data-choice]').length,
        live: !!live, chip: row.querySelectorAll('.sg-browser-tab button.gchat-tab-reference').length, mounts: liveMounts.map(m => [m.agentId, m.tab, m.disposed]),
        injected: row.querySelectorAll('.sg-browser-tab img:not(.aglive-screen), .sg-browser-tab b').length, pwned: !!window.pwned,
        buttons: [...row.querySelectorAll('.sg-actions button')].map(b => [b.textContent, b.dataset.sg, b.dataset.answer, b.classList.contains('sg-primary-action')]),
        submit: row.querySelectorAll('.sg-actions button').length, note: row.querySelector('textarea.sg-feedback').placeholder, noteLabel: row.querySelector('textarea.sg-feedback').getAttribute('aria-label'),
        asks: row.classList.contains('sg-asks'), overflow: document.documentElement.scrollWidth > innerWidth};
    });
    assert.equal(panel.heading, 'Browser action needed');
    assert.equal(panel.explanation, 'Open the tab and sign in with your Mercury account.');
    assert.equal(panel.radios, 0);
    // The live view of the shared browser is mounted on that agent's tab, once; no chip.
    assert.equal(panel.live, true); assert.equal(panel.chip, 0);
    assert.deepEqual(panel.mounts, [[AGENT, TAB, false]]);
    assert.equal(panel.injected, 0); assert.equal(panel.pwned, false);
    assert.deepEqual(panel.buttons, [['Later', 'later', undefined, false], ['Could not do it', 'respond', 'not_done', false], ['Done', 'respond', 'done', true]]);
    assert.equal(panel.note, 'Add a note (optional)'); assert.equal(panel.noteLabel, 'Note (optional)');
    assert.equal(panel.asks, true); assert.equal(panel.overflow, false);
    // A repaint keeps the same live view (no remount) and the typed note.
    await page.fill('.sg-row[data-id="browser"] textarea.sg-feedback', 'Captcha solved');
    const same = await page.evaluate(() => { const el = document.querySelector('.sg-browser-tab .aglive'); sgViews.forEach(v => v.render()); return el === document.querySelector('.sg-browser-tab .aglive') && liveMounts.length === 1 && !liveMounts[0].disposed && liveMounts[0].current(); });
    assert.equal(same, true);
    // Done sends the choice and the note through the ordinary respond request, once.
    await page.click('.sg-row[data-id="browser"] [data-answer="done"]');
    const calls = await page.evaluate(() => testHarness.calls.map(c => ({url: c.url, body: c.body})));
    assert.equal(calls.length, 1);
    assert.match(calls[0].url, /\/respond$/);
    assert.deepEqual([calls[0].body.selected_choices, calls[0].body.notes], [['done'], 'Captcha solved']);
    assert.deepEqual(Object.keys(calls[0].body).sort(), ['expected_status_revision', 'idempotency_key', 'notes', 'payload_hash', 'proposal_revision', 'selected_choices']);
    // Answered: the live view is closed and nothing is shown any more.
    await page.evaluate(() => testHarness.releaseWrite());
    // The row is repainted or replaced; the next check by the live view (every picture) closes the stream.
    assert.equal(await page.evaluate(() => liveMounts[0].current()), false);
    assert.equal(await page.evaluate(() => liveMounts[0].disposed), true);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

browserTest('Could not do it answers not_done with the note; a closed or missing tab shows the plain line and still answers', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable, args: ['--allow-file-access-from-files']});
  try {
    const page = await browser.newPage({viewport: {width: 380, height: 700}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(fixture);
    await page.evaluate(() => { document.body.style.width = 'auto'; document.querySelector('.agfocus').style.width = '340px'; });
    const ready = async id => { await page.evaluate(id => openItem(id), id); await page.waitForSelector(`.sg-row[data-id="${id}"] .sg-actions [data-answer]:not([disabled])`); };
    for (const id of ['browsergone', 'browserbare']) {
      await ready(id);
      const state = await page.evaluate(id => { const row = document.querySelector(`.sg-row[data-id="${id}"]`); return {button: row.querySelectorAll('.sg-browser-tab button').length,
        line: row.querySelector('.sg-browser-tab').textContent, radios: row.querySelectorAll('[role="radio"]').length, overflow: [...row.querySelectorAll('*')].some(e => e.getBoundingClientRect().right > document.querySelector('.agfocus').getBoundingClientRect().right + 1)}; }, id);
      assert.deepEqual(state, {button: 0, line: 'This tab is no longer open.', radios: 0, overflow: false}, id);
    }
    await page.fill('.sg-row[data-id="browserbare"] textarea.sg-feedback', 'Page asked for a code I do not have');
    await page.click('.sg-row[data-id="browserbare"] [data-answer="not_done"]');
    const calls = await page.evaluate(() => testHarness.calls.map(c => ({url: c.url, body: c.body})));
    assert.equal(calls.length, 1);
    assert.match(calls[0].url, /\/respond$/);
    assert.deepEqual([calls[0].body.selected_choices, calls[0].body.notes], [['not_done'], 'Page asked for a code I do not have']);
    // The two buttons fit a 380 px window.
    const fits = await page.evaluate(() => [...document.querySelectorAll('.sg-detail-footer button, .sg-detail-footer textarea')].every(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.right <= document.querySelector('.agfocus').getBoundingClientRect().right + 1; }));
    assert.equal(fits, true);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

browserTest('a tab that closes while the panel is open swaps the live view for the plain line', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable, args: ['--allow-file-access-from-files']});
  try {
    const page = await browser.newPage({viewport: {width: 800, height: 700}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(fixture);
    await page.evaluate(() => openItem('browser'));
    await page.waitForSelector('.sg-row[data-id="browser"] .sg-browser-tab .aglive');
    await page.evaluate(() => { items.browser.__tab = tabs.closed; return Promise.all([...sgViews].map(v => v.refresh())); });
    await page.waitForFunction(() => document.querySelector('.sg-row[data-id="browser"] .sg-browser-tab')?.textContent === 'This tab is no longer open.');
    assert.equal(await page.locator('.sg-browser-tab .aglive').count(), 0);
    assert.equal(await page.evaluate(() => liveMounts[0].disposed), true);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

browserTest('the card\'s live view offers full screen: the tab moves to a window-sized view (one stream), and the card\'s own view comes back when it closes', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable, args: ['--allow-file-access-from-files']});
  try {
    const page = await browser.newPage({viewport: {width: 1200, height: 800}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(fixture);
    await page.addScriptTag({path: path.join(__dirname, '../js/attention-queue.js')});
    await page.evaluate(() => { const host = document.createElement('div'); host.className = 'focus-signoff-queue'; document.querySelector('.agfocus').prepend(host); attentionQueue.mountSignoffs(host); });
    await page.locator('[data-signoff-group="browser"]').click();await page.locator('.focus-queue-row[data-queue-id="browser"]').click();
    await page.waitForSelector('.sg-row[data-id="browser"] .sg-actions [data-answer]:not([disabled])');
    assert.equal(await page.evaluate(() => typeof liveMounts[0].expand), 'function', 'the live view is given the full-screen callback');
    // Pressing the button: the picked tab goes full screen, the card's own view is closed, the card says so.
    const other = 'B'.repeat(32);
    await page.evaluate(id => liveMounts[0].expand(id), other);
    const open = await page.evaluate(() => ({
      mounts: liveMounts.map(m => [m.tab, m.disposed]), overlay: document.querySelectorAll('body > .overlay.sg-live-full').length,
      title: document.querySelector('.sg-live-full-title')?.textContent, note: document.querySelector('.sg-row[data-id="browser"] .sg-browser-tab')?.textContent, pwned: !!window.pwned}));
    assert.deepEqual(open.mounts, [[TAB, true], [other, false]]);
    assert.equal(open.overlay, 1);
    assert.equal(open.title, '<img src=x onerror=window.pwned=1>Log in | Mercury', 'the page\'s label is text');
    assert.equal(open.pwned, false);
    assert.equal(open.note, 'This tab is open full screen.');
    // A repaint while it is open leaves it alone: no second view of the tab.
    await page.evaluate(() => sgViews.forEach(v => v.render()));
    assert.equal(await page.evaluate(() => liveMounts.length), 2);
    // Closing brings the card's view back on the Signoff's tab, and the overlay and its stream are gone.
    await page.click('.sg-live-full-min');
    const closed = await page.evaluate(() => ({mounts: liveMounts.map(m => [m.tab, m.disposed]), overlay: document.querySelectorAll('.sg-live-full').length,
      live: !!document.querySelector('.sg-row[data-id="browser"] .sg-browser-tab .aglive'), note: document.querySelector('.sg-row[data-id="browser"] .sg-browser-tab .sg-notice')?.textContent ?? null}));
    assert.deepEqual(closed.mounts, [[TAB, true], [other, true], [TAB, false]]);
    assert.equal(closed.overlay, 0); assert.equal(closed.live, true); assert.equal(closed.note, null);
    // A Signoff answered while full screen is open takes the overlay with it.
    await page.evaluate(() => liveMounts.at(-1).expand(TAB));
    assert.equal(await page.locator('.sg-live-full').count(), 1);
    await page.evaluate(() => document.querySelector('.sg-row[data-id="browser"] .sg-actions [data-answer="done"]').click());
    await page.evaluate(() => testHarness.releaseWrite());
    // The row is repainted or replaced; the next picture's check (the stub makes none, so it is made here) closes the view.
    await page.evaluate(() => liveMounts.at(-1).current());
    await page.waitForFunction(() => document.querySelectorAll('.sg-live-full').length === 0);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
