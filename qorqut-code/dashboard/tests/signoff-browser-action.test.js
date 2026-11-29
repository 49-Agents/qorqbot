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
  assert.equal(q.askKind({asks: true}), 'question');
  assert.equal(q.askKind({input: {kind: 'request'}}), 'request');
  assert.equal(q.askKind({input: {kind: 'draft_review'}}), null);
});

// The real shared dialog from core.js (the fixture stubs the other dashboard globals).
const coreSource = fs.readFileSync(path.join(__dirname, '..', 'js', 'core.js'), 'utf8');
const modalSource = coreSource.slice(coreSource.indexOf('let _modal = null;'), coreSource.indexOf('// ---------------------------------------------------------------- dropdown')) + '\nlet _menu = null;';
async function openFixture(page) {
  await page.goto(fixture);
  await page.addScriptTag({content: modalSource});
}
const popupState = page => page.evaluate(() => {
  const dialog = document.querySelector('.overlay .modal.sg-browser-popup');
  if (!dialog) return null;
  return {title: dialog.querySelector('.mhead').textContent, live: !!dialog.querySelector('.sg-browser-live .aglive'), width: dialog.offsetWidth, height: dialog.offsetHeight,
    buttons: [...dialog.querySelectorAll('.mfoot button')].map(b => [b.textContent, b.dataset.browserAnswer, b.disabled]),
    note: dialog.querySelector('.mfoot textarea')?.placeholder, injected: dialog.querySelectorAll('.mhead img, .mhead b').length};
});

browserTest('the chip opens a plain browser action card: heading, page label, Open browser, note and two answers, no live view', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable, args: ['--allow-file-access-from-files']});
  try {
    const page = await browser.newPage({viewport: {width: 800, height: 700}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await openFixture(page);
    await page.addScriptTag({path: path.join(__dirname, '../js/attention-queue.js')});
    await page.evaluate(() => { const host = document.createElement('div'); host.className = 'focus-signoff-queue'; document.querySelector('.agfocus').prepend(host); attentionQueue.mountSignoffs(host); });
    const chipEl = page.locator('[data-signoff-key="browser"]');
    await chipEl.waitFor();
    assert.equal(await chipEl.getAttribute('aria-label'), 'Browser action Sign in to Mercury');
    assert.equal(await chipEl.locator('.attention-signoff').getAttribute('data-signoff-kind'), 'browser');
    assert.equal(await chipEl.locator('svg').count(), 1);
    await chipEl.click();
    await page.waitForSelector('.sg-row[data-id="browser"] .sg-actions [data-answer]:not([disabled])');
    const panel = await page.evaluate(() => {
      const row = document.querySelector('.sg-row[data-id="browser"]'), tab = row.querySelector('.sg-browser-tab');
      const open = tab.querySelector('button.sg-browser-open'), style = getComputedStyle(open);
      return {heading: row.querySelector('.sg-browser-heading').textContent, explanation: row.querySelector('.sg-rationale').textContent,
        radios: row.querySelectorAll('[role="radio"],[role="radiogroup"],[data-choice]').length,
        live: row.querySelectorAll('.aglive, .aglive-screen').length, mounts: liveMounts.length, chip: tab.querySelectorAll('button.gchat-tab-reference').length,
        label: tab.querySelector('.sg-browser-label').textContent, open: [open.textContent, open.dataset.sg, style.borderRadius !== '0px'],
        injected: row.querySelectorAll('.sg-browser-tab img, .sg-browser-tab b').length, pwned: !!window.pwned, agent: /Ordubashy/.test(tab.textContent),
        buttons: [...row.querySelectorAll('.sg-actions button')].map(b => [b.textContent, b.dataset.sg, b.dataset.answer, b.classList.contains('sg-primary-action')]),
        note: row.querySelector('textarea.sg-feedback').placeholder, noteLabel: row.querySelector('textarea.sg-feedback').getAttribute('aria-label'),
        asks: row.classList.contains('sg-asks'), overflow: document.documentElement.scrollWidth > innerWidth};
    });
    assert.equal(panel.heading, 'Browser action needed');
    assert.equal(panel.explanation, 'Open the tab and sign in with your Mercury account.');
    assert.equal(panel.radios, 0);
    // No live view in the card, and none opened; the page label as text and the Open browser button instead.
    assert.equal(panel.live, 0); assert.equal(panel.mounts, 0); assert.equal(panel.chip, 0);
    assert.equal(panel.label, '<img src=x onerror=window.pwned=1>Log in | Mercury');
    assert.deepEqual(panel.open, ['Open browser', 'open-browser', true]);
    assert.equal(panel.injected, 0); assert.equal(panel.pwned, false); assert.equal(panel.agent, false);
    assert.deepEqual(panel.buttons, [['Could not do it', 'respond', 'not_done', false], ['Done', 'respond', 'done', true]]);
    assert.equal(panel.note, 'Add a note (optional)'); assert.equal(panel.noteLabel, 'Note (optional)');
    assert.equal(panel.asks, true); assert.equal(panel.overflow, false);
    // Done on the card sends the choice and the note through the ordinary respond request, once.
    await page.fill('.sg-row[data-id="browser"] textarea.sg-feedback', 'Captcha solved');
    await page.click('.sg-row[data-id="browser"] [data-answer="done"]');
    const calls = await page.evaluate(() => testHarness.calls.map(c => ({url: c.url, body: c.body})));
    assert.equal(calls.length, 1);
    assert.match(calls[0].url, /\/respond$/);
    assert.deepEqual([calls[0].body.selected_choices, calls[0].body.notes], [['done'], 'Captcha solved']);
    assert.deepEqual(Object.keys(calls[0].body).sort(), ['expected_status_revision', 'idempotency_key', 'notes', 'payload_hash', 'proposal_revision', 'selected_choices']);
    await page.evaluate(() => testHarness.releaseWrite());
    await page.waitForFunction(() => !document.querySelector('.sg-row[data-id="browser"] .sg-browser-tab'));
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

browserTest('Open browser shows the live view in a large pop-up titled by the page label only; Done there answers and closes it', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable, args: ['--allow-file-access-from-files']});
  try {
    const page = await browser.newPage({viewport: {width: 1500, height: 1000}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await openFixture(page);
    await page.evaluate(() => openItem('browser'));
    await page.waitForSelector('.sg-row[data-id="browser"] .sg-actions [data-answer]:not([disabled])');
    await page.fill('.sg-row[data-id="browser"] textarea.sg-feedback', 'Signed in');
    await page.click('.sg-row[data-id="browser"] button.sg-browser-open');
    const popup = await popupState(page);
    assert.equal(popup.title, '<img src=x onerror=window.pwned=1>Log in | Mercury');
    assert.doesNotMatch(popup.title, /Ordubashy/);
    assert.equal(popup.injected, 0);
    assert.equal(popup.live, true);
    // min(1280px, 94vw) wide, 88vh tall.
    assert.deepEqual([popup.width, popup.height], [1280, 880]);
    assert.deepEqual(popup.buttons, [['Could not do it', 'not_done', false], ['Done', 'done', false]]);
    assert.equal(popup.note, 'Add a note (optional)');
    assert.deepEqual(await page.evaluate(() => liveMounts.map(m => [m.agentId, m.tab, m.disposed, m.current(), !!m.body.closest('.sg-browser-popup')])), [[AGENT, TAB, false, true, true]]);
    // The note is the card's own draft, both ways.
    assert.equal(await page.inputValue('.sg-browser-popup .mfoot textarea'), 'Signed in');
    await page.fill('.sg-browser-popup .mfoot textarea', 'Signed in, code from phone');
    assert.equal(await page.inputValue('.sg-row[data-id="browser"] textarea.sg-feedback'), 'Signed in, code from phone');
    // A repaint keeps the pop-up and its stream.
    await page.evaluate(() => sgViews.forEach(v => v.render()));
    assert.equal(await page.evaluate(() => document.querySelectorAll('.sg-browser-popup').length === 1 && liveMounts.length === 1 && !liveMounts[0].disposed), true);
    await page.click('.sg-browser-popup [data-browser-answer="done"]');
    const calls = await page.evaluate(() => testHarness.calls.map(c => ({url: c.url, body: c.body})));
    assert.equal(calls.length, 1);
    assert.match(calls[0].url, /\/browser\/respond$/);
    assert.deepEqual([calls[0].body.selected_choices, calls[0].body.notes], [['done'], 'Signed in, code from phone']);
    // While it saves both answers are disabled; once answered the pop-up closes, the stream stops and the card shows the answer.
    assert.deepEqual((await popupState(page)).buttons.map(b => b[2]), [true, true]);
    await page.evaluate(() => testHarness.releaseWrite());
    await page.waitForFunction(() => !document.querySelector('.sg-browser-popup'));
    assert.equal(await page.evaluate(() => liveMounts[0].disposed), true);
    assert.equal(await page.evaluate(() => liveMounts[0].current()), false);
    assert.equal(await page.locator('.sg-row[data-id="browser"]').getAttribute('data-state'), 'answered');
    assert.equal(await page.locator('.sg-row[data-id="browser"] .sg-browser-tab').count(), 0);
    assert.equal(await page.evaluate(() => !!window.pwned), false);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

browserTest('Escape, × and the backdrop close the pop-up and stop the stream; the Signoff stays pending; Escape in the page is the page’s', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable, args: ['--allow-file-access-from-files']});
  try {
    const page = await browser.newPage({viewport: {width: 900, height: 700}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await openFixture(page);
    await page.evaluate(() => openItem('browser'));
    await page.waitForSelector('.sg-row[data-id="browser"] .sg-actions [data-answer]:not([disabled])');
    const open = async () => { await page.click('.sg-row[data-id="browser"] button.sg-browser-open'); await page.waitForSelector('.sg-browser-popup .aglive'); };
    await open();
    // Narrow window: 94vw wide.
    assert.equal((await popupState(page)).width, Math.floor(900 * 0.94));
    // Escape typed into the live picture goes to the page, not to the dialog.
    await page.evaluate(() => { const screen = document.querySelector('.sg-browser-popup .aglive-screen'); screen.tabIndex = 0; screen.focus(); });
    await page.keyboard.press('Escape');
    assert.notEqual(await popupState(page), null);
    await page.evaluate(() => document.activeElement.blur());
    await page.keyboard.press('Escape');
    assert.equal(await popupState(page), null);
    await open();
    await page.click('.sg-browser-popup .mx');
    assert.equal(await popupState(page), null);
    await open();
    await page.mouse.click(5, 5);
    assert.equal(await popupState(page), null);
    assert.deepEqual(await page.evaluate(() => liveMounts.map(m => [m.tab, m.disposed, m.current()])), [[TAB, true, false], [TAB, true, false], [TAB, true, false]]);
    // Nothing was answered: the card is still pending, with its answers.
    assert.equal(await page.evaluate(() => testHarness.calls.length), 0);
    assert.equal(await page.locator('.sg-row[data-id="browser"]').getAttribute('data-state'), 'pending');
    assert.equal(await page.locator('.sg-row[data-id="browser"] .sg-actions [data-answer]:not([disabled])').count(), 2);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

browserTest('the pop-up closes when the Signoff stops being pending or its tab closes', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable, args: ['--allow-file-access-from-files']});
  try {
    const page = await browser.newPage({viewport: {width: 1200, height: 800}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await openFixture(page);
    await page.evaluate(() => openItem('browser'));
    await page.waitForSelector('.sg-row[data-id="browser"] .sg-actions [data-answer]:not([disabled])');
    await page.click('.sg-row[data-id="browser"] button.sg-browser-open');
    await page.waitForSelector('.sg-browser-popup .aglive');
    // Withdrawn elsewhere.
    await page.evaluate(() => { items.browser = {...items.browser, state: 'cancelled', status_revision: 2}; return sgRefresh(); });
    await page.waitForFunction(() => !document.querySelector('.sg-browser-popup'));
    assert.equal(await page.evaluate(() => liveMounts[0].disposed), true);
    // A pending one whose tab closes while the pop-up is open: the pop-up closes, the card shows the plain line.
    await page.evaluate(() => { items.browser = {...items.browser, state: 'pending', status_revision: 3}; return sgRefresh(); });
    await page.waitForSelector('.sg-row[data-id="browser"] button.sg-browser-open');
    await page.click('.sg-row[data-id="browser"] button.sg-browser-open');
    await page.waitForSelector('.sg-browser-popup .aglive');
    await page.evaluate(() => { items.browser.__tab = tabs.closed; items.browser.status_revision = 4; return sgRefresh(); });
    await page.waitForFunction(() => !document.querySelector('.sg-browser-popup') && document.querySelector('.sg-row[data-id="browser"] .sg-browser-tab')?.textContent === 'This tab is no longer open.');
    assert.equal(await page.locator('.sg-row[data-id="browser"] button.sg-browser-open').count(), 0);
    assert.equal(await page.evaluate(() => liveMounts.every(m => m.disposed)), true);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

browserTest('Could not do it answers not_done with the note; a closed or missing tab shows the plain line and still answers', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable, args: ['--allow-file-access-from-files']});
  try {
    const page = await browser.newPage({viewport: {width: 380, height: 700}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await openFixture(page);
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

browserTest('a dialog the pop-up opens (the live view asking before it closes a tab) shows above it and takes the clicks', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable, args: ['--allow-file-access-from-files']});
  try {
    const page = await browser.newPage({viewport: {width: 1200, height: 800}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await openFixture(page);
    await page.evaluate(() => openItem('browser'));
    await page.waitForSelector('.sg-row[data-id="browser"] .sg-actions [data-answer]:not([disabled])');
    await page.click('.sg-row[data-id="browser"] button.sg-browser-open');
    await page.waitForSelector('.sg-browser-popup .aglive');
    // As taskConfirm opens it: stacked on the open dialog.
    await page.evaluate(() => { window.asked = modal({title: 'Close this tab?', stack: true, width: 440, body: '<p>Close it?</p>',
      actions: [{label: 'Close tab', onClick: () => { window.answered = true; }}]}); });
    const state = await page.evaluate(() => {
      const [popup, ask] = [...document.querySelectorAll('.overlay')];
      const box = ask.querySelector('.modal').getBoundingClientRect();
      const at = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
      return {popup: getComputedStyle(popup).zIndex, ask: getComputedStyle(ask).zIndex, onTop: !!at?.closest('.modal')?.textContent.includes('Close it?')};
    });
    assert.deepEqual(state, {popup: '10100', ask: '10110', onTop: true});
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
