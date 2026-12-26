'use strict';
// PLAYWRIGHT_MODULE=/path/to/playwright node --test tests/focus-journal.test.js
// The Focus notes area is the Journal's pages: the old per-pane text is carried over once as a pinned "Notes" page, which opens by default.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test, before, after} = require('node:test');
let chromium;
try { ({chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const browserOnly = {skip: !available && 'Local Playwright Chromium is unavailable'};
const dashboard = path.resolve(__dirname, '..');
let browser;
before(async () => { if (available) browser = await chromium.launch({headless: true, executablePath: executable}); });
after(async () => { await browser?.close(); });

const note = (id, title, updatedAt, extra = {}) => ({id, title, content: 'One two three four.', revision: 1, content_hash: 'h',
  date: updatedAt.slice(0, 10), createdAt: updatedAt, updatedAt, pinned: false, statuses: {}, filerSubmissions: [], ...extra});

async function fixture(t, {rows = [], layouts = {}, carried = [], hold = false, context = null} = {}) {
  const page = await (context || browser).newPage({viewport: {width: 900, height: 700}});
  t.after(() => page.close());
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.clock.setFixedTime(new Date('2026-11-20T12:00:00Z'));
  await page.route('http://focus.test/**', route => route.fulfill({contentType: 'text/html', body:
    '<div class="agfocus" id="board"><section class="agfocus-notes" id="notes"></section></div>'}));
  await page.goto('http://focus.test/');
  for (const file of ['app.css', 'css/writing.css', 'css/status-ball.css', 'css/notes.css', 'css/agent-focus.css']) await page.addStyleTag({path: path.join(dashboard, file)});
  await page.addStyleTag({content: 'body{margin:0}#board{height:100vh;display:flex;flex-direction:column}'});
  await page.addScriptTag({content: `
    const state = {scope:'global', session:{is_owner:true}, projects:[]};
    let tView = 'globalNotes';
    const stored = new Map(), posts = [];
    window.rows = ${JSON.stringify(rows)}; window.hold = ${hold}; window.layouts = ${JSON.stringify(layouts)};
    const ls = (k,v) => v === undefined ? stored.get(k) : stored.set(k,v);
    const coreData = x => x;
    let api = async url => {
      if (window.hold && !/focus-layout/.test(url)) await new Promise(() => {});   // a server that never answers
      const layout = /\\/root\\/agents\\/([^/]+)\\/focus-layout$/.exec(url);
      if (layout) return structuredClone(window.layouts[layout[1]] || {revision: 0, blocks: [], statuses: {}});
      return {items: structuredClone(window.rows), next_cursor: null, total: window.rows.length};
    };
    const post = async (url, body) => {
      posts.push({url, body});
      const id = /\\/root\\/notes\\/([^/]+)$/.exec(url)?.[1];
      if (id) { const row = window.rows.find(r => r.id === id); Object.assign(row, body, {revision: row.revision + 1}); return structuredClone(row); }
      const made = {id:'made-' + posts.length, title:body.title, content:body.content || '', revision:1, content_hash:'n', date:'2026-11-20',
        createdAt:'2026-11-20T12:00:00Z', updatedAt:'2026-11-20T12:00:00Z', pinned:!!body.pinned, statuses:{}, filerSubmissions:[]};
      window.rows = [made, ...window.rows];
      return made;
    };
    const onChange = () => {}, modal = () => {}, ctxMenu = (x, y, list) => { window.lastMenu = list; };
    const T_DAY=86400000, SJ_ZONE='UTC', tToday=()=>Date.parse('2026-11-20');
    const sjToday=()=> '2026-11-20', sjDate=s=>s.slice(0,10);
    const esc = s => String(s ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
    const ICO_PLUS='<svg viewBox="0 0 24 24"></svg>', ICO_UPLOAD='', ICO_PIN='', ICO_PENCIL='', SVG_TINBOX='', aicon=()=>'', agentGlyph=()=>'';
    const srcActive=()=>false, srcFilingLine=()=>'', workRelatedChips=()=>{}, newRequestId=()=>'r';
    for (const id of ${JSON.stringify(carried)}) localStorage.setItem('qorqbot.notesCarried.' + id, '1');
    window.posts = posts;
    window.openNotes = agentId => {
      window.pane = {agentId, workspaceRole: agentId === 'la' ? 'learning-applier' : 'ordubashy', view: 'focus', focusMount: document.querySelector('#board')};
      window.dispose = focusJournal.mount(window.pane, document.querySelector('#board'));
    };
  `});
  for (const file of ['js/feedback.js', 'js/writing.js', 'js/status-ball.js', 'js/lines-editor.js', 'js/notes.js', 'js/focus-journal.js']) await page.addScriptTag({path: path.join(dashboard, file)});
  return page;
}
const settle = page => page.waitForTimeout(250);
const creates = page => page.evaluate(() => posts.filter(p => p.url === '/root/notes').map(p => p.body));

test('the old text is carried over once as a pinned page called Notes, which opens by default', browserOnly, async t => {
  const page = await fixture(t, {rows: [note('other', 'Other page', '2026-11-01T10:00:00Z')],
    layouts: {ord: {revision: 3, blocks: [{id: 'b', text: 'Call Edgar\n- send the contract\n- book flights'}], statuses: {'send the contract': 'done'}}}});
  await page.evaluate(() => openNotes('ord'));
  await page.waitForSelector('#ntdoc');
  await settle(page);
  assert.deepEqual(await creates(page), [{title: 'Notes', content: 'Call Edgar\n- send the contract\n- book flights', pinned: true}]);
  const patched = await page.evaluate(() => posts.filter(p => /\/root\/notes\/made/.test(p.url)).map(p => p.body.statuses));
  assert.deepEqual(patched[0], {'send the contract': 'done'});
  assert.equal(await page.locator('.nttitlein').inputValue(), 'Notes', 'the pinned Notes page is the one open');
  assert.match(await page.locator('#ntdoc').innerText(), /Call Edgar/);
  assert.equal(await page.evaluate(() => localStorage.getItem('qorqbot.notesCarried.ord')), '1');
  // Opening again copies nothing more.
  await page.evaluate(() => { dispose(); openNotes('ord'); });
  await page.waitForSelector('#ntdoc'); await settle(page);
  assert.equal((await creates(page)).length, 1);
});

test('an empty, sample or already carried text creates no page; a page already called Notes is not copied again', browserOnly, async t => {
  const sample = await fixture(t, {layouts: {ord: {revision: 1, blocks: [{id: 'b', text: 'Your notes here'}], statuses: {}}}});
  await sample.evaluate(() => openNotes('ord')); await settle(sample);
  assert.deepEqual(await creates(sample), []);
  assert.equal(await sample.evaluate(() => localStorage.getItem('qorqbot.notesCarried.ord')), '1');
  const done = await fixture(t, {rows: [note('n', 'Notes', '2026-11-19T10:00:00Z', {pinned: true})], carried: ['ord'],
    layouts: {ord: {revision: 3, blocks: [{id: 'b', text: 'Something'}], statuses: {}}}});
  await done.evaluate(() => openNotes('ord')); await done.waitForSelector('#ntdoc'); await settle(done);
  assert.deepEqual(await creates(done), []);
  assert.equal(await done.locator('.nttitlein').inputValue(), 'Notes');
});

test('another agent’s text becomes "Notes · <role>" beside the first, pinned', browserOnly, async t => {
  const page = await fixture(t, {rows: [note('n', 'Notes', '2026-11-19T10:00:00Z', {pinned: true})],
    layouts: {la: {revision: 2, blocks: [{id: 'b', text: 'Learning applier reminders'}], statuses: {}}}});
  await page.evaluate(() => openNotes('la')); await settle(page);
  assert.deepEqual(await creates(page), [{title: 'Notes · Learning applier', content: 'Learning applier reminders', pinned: true}]);
});

test('the page the owner was on is kept, and the shared pages show in every pane', browserOnly, async t => {
  const page = await fixture(t, {carried: ['ord'], rows: [note('n', 'Notes', '2026-11-19T10:00:00Z', {pinned: true}), note('plan', 'The plan', '2026-11-18T10:00:00Z')]});
  await page.evaluate(() => { ls('nt:/root', 'plan'); openNotes('ord'); });
  await page.waitForSelector('#ntdoc'); await settle(page);
  assert.equal(await page.locator('.nttitlein').inputValue(), 'The plan');
  await page.evaluate(() => { dispose(); openNotes('la'); });
  await page.waitForSelector('#ntdoc'); await settle(page);
  assert.equal(await page.locator('.nttitlein').inputValue(), 'The plan', 'the same pages in another agent’s pane');
});

test('the Notes area has no "Add to Context" button, in the page header or the page menu', browserOnly, async t => {
  const page = await fixture(t, {carried: ['ord'], rows: [note('n', 'Notes', '2026-11-19T10:00:00Z', {pinned: true})]});
  await page.evaluate(() => openNotes('ord'));
  await page.waitForSelector('#ntdoc'); await settle(page);
  assert.equal(await page.locator('#ntupload').isVisible().catch(() => false), false);
  const label = await page.evaluate(() => {
    ntCtxMenu(10, 10, 'n'); return (window.lastMenu || []).map(i => i.label);
  });
  assert.ok(label.includes('Rename') && !label.includes('Add to Context'), label.join());
});

test('a list that lands while the pane is on another view does not leave "Loading notes" up', browserOnly, async t => {
  const page = await fixture(t, {carried: ['ord'], rows: [note('n', 'Notes', '2026-11-19T10:00:00Z', {pinned: true})]});
  await page.evaluate(() => { openNotes('ord'); pane.view = 'chat'; });      // the pane left Focus before the reply came
  await settle(page);
  await page.evaluate(() => { pane.view = 'focus'; return focusJournal.load(pane); });
  await page.waitForSelector('#ntdoc', {timeout: 3000});
  assert.equal(await page.locator('.nt-loading').count(), 0);
});

test('the kept notes list paints at once while the server is slow, and a fresh list is kept for next time', browserOnly, async t => {
  const context = await browser.newContext(); t.after(() => context.close());
  const rows = [note('n', 'Notes', '2026-11-19T10:00:00Z', {pinned: true, content: 'Kept text'})];
  const first = await fixture(t, {carried: ['ord'], rows, context});
  await first.evaluate(() => openNotes('ord'));
  await first.waitForSelector('#ntdoc'); await first.waitForTimeout(900);   // written to IndexedDB after 500 ms
  // A later load in the same browser, with a server that never answers the notes list.
  const second = await fixture(t, {carried: ['ord'], rows: [], hold: true, context});
  await second.evaluate(() => openNotes('ord'));   // mounted before the kept copy is read: painted when it is
  await second.waitForSelector('#ntdoc', {timeout: 3000});
  assert.equal(await second.locator('.nttitlein').inputValue(), 'Notes');
  assert.equal(await second.locator('.nt-loading').count(), 0);
});

test('a page saved while its text left the screen shows that text after a reload, not the kept copy', browserOnly, async t => {
  const context = await browser.newContext(); t.after(() => context.close());
  const page = text => [note('n', 'Daily', '2026-11-19T10:00:00Z', {pinned: true, content: text, revision: text ? 2 : 1})];
  const first = await fixture(t, {carried: ['ord'], rows: page(''), context});
  await first.evaluate(() => openNotes('ord'));
  await first.waitForSelector('#ntdoc'); await first.waitForTimeout(900);   // the empty page is the kept copy
  const second = await fixture(t, {carried: ['ord'], rows: page('Typed just before'), context});
  await second.evaluate(() => {
    // Opening reads the list twice; here the later read answers first, so the earlier one finds nothing new.
    const read = api; let lists = 0;
    api = async url => { if (!/focus-layout/.test(url)) await new Promise(done => setTimeout(done, lists++ ? 60 : 160)); return read(url); };
    openNotes('ord');
  });
  await settle(second);
  assert.match(await second.locator('#ntdoc').innerText(), /Typed just before/);
});
