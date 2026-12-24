'use strict';
// PLAYWRIGHT_MODULE=/path/to/playwright node --test tests/journal-nav.test.js
// The Journal in the agent pane: plain body, no headline, a resizable navigation, in-place renaming and paged pages.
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
const LONG = 'A very long page title that will not fit on one line of the navigation at its narrowest width';
const NOTES = [
  note('morning', 'Morning pages', '2026-11-20T09:00:00Z'),
  note('plan', 'The plan', '2026-11-01T10:00:00Z', {pinned: true}),
  note('long', LONG, '2026-11-12T10:00:00Z'),
  note('october', 'October notes', '2026-10-05T10:00:00Z'),
  note('old', 'Last winter', '2025-12-03T10:00:00Z'),
];

async function fixture(t, {rows = NOTES, selected = null} = {}) {
  const page = await browser.newPage({viewport: {width: 1200, height: 800}});
  t.after(() => page.close());
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.clock.setFixedTime(new Date('2026-11-20T12:00:00Z'));
  await page.route('http://journal.test/**', route => route.fulfill({contentType: 'text/html', body:
    '<div class="agent-journal-host" id="host"></div>'}));
  await page.goto('http://journal.test/');
  for (const file of ['app.css', 'css/writing.css', 'css/status-ball.css', 'css/notes.css']) await page.addStyleTag({path: path.join(dashboard, file)});
  await page.addStyleTag({content: 'body{margin:0}#host{height:100vh;display:flex}#host>.tbody{flex:1}'});
  await page.addScriptTag({content: `
    const state = {scope:'global', session:{is_owner:true}, projects:[]};
    let tView = 'globalNotes';
    const stored = new Map(), posts = [], requests = [];
    window.rows = ${JSON.stringify(rows)};
    const ls = (k,v) => v === undefined ? stored.get(k) : stored.set(k,v);
    // The server's page order and its cursors: pinned first, then the newest edit, ties by id.
    window.order = () => {
      const by = (a, b) => Date.parse(b.updatedAt || 0) - Date.parse(a.updatedAt || 0) || String(a.id).localeCompare(String(b.id));
      return [...window.rows.filter(r => r.pinned).sort(by), ...window.rows.filter(r => !r.pinned).sort(by)];
    };
    const api = async url => {
      requests.push(url);
      const single = /\\/root\\/notes\\/([^/?]+)$/.exec(url);
      if (single) {
        const row = window.rows.find(r => r.id === decodeURIComponent(single[1]));
        if (!row) throw {error: 'Not found', httpStatus: 404};
        return structuredClone(row);
      }
      const query = new URLSearchParams(url.split('?')[1] || ''), order = window.order();
      const at = Number(query.get('cursor') || 0), limit = Number(query.get('limit') || 30);
      return {items: order.slice(at, at + limit).map(r => structuredClone(r)),
        next_cursor: at + limit < order.length ? String(at + limit) : null, total: order.length};
    };
    const post = async (url, body) => {
      posts.push({url, body});
      const single = /\\/root\\/notes\\/([^/]+)$/.exec(url);
      if (single) {
        const row = window.rows.find(r => r.id === decodeURIComponent(single[1]));
        if (!row) return {error: 'Not found'};
        const {expected_revision, expected_content_hash, ...fields} = body;   // the client's preconditions
        Object.assign(row, fields, {revision: (row.revision || 1) + 1});
        return structuredClone(row);
      }
      const made = {id: 'made-' + posts.length, title: body.title, content: '', revision: 1, content_hash: 'n',
        date: '2026-11-20', createdAt: '2026-11-20T12:00:00Z', updatedAt: '2026-11-20T12:00:00Z', pinned: false,
        statuses: {}, filerSubmissions: []};
      window.rows.unshift(made);
      return structuredClone(made);
    };
    const toast = () => {}, onChange = () => {}, modal = () => {}, ctxMenu = () => {};
    const T_DAY=86400000, SJ_ZONE='UTC', tToday=()=>Date.parse('2026-11-20');
    const sjToday=()=> '2026-11-20', sjDate=s=>s.slice(0,10);
    const esc = s => String(s ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
    const ICO_PLUS='<svg viewBox="0 0 24 24"></svg>', ICO_UPLOAD='', ICO_PIN='', ICO_PENCIL='', SVG_TINBOX='', aicon=()=>'', agentGlyph=()=>'';
    const srcActive=()=>false, srcFilingLine=()=>'', workRelatedChips=()=>{}, newRequestId=()=>'r';
    window.requests = requests; window.posts = posts;
    window.openJournal = sel => { if (sel) ls('nt:/root', sel); window.mount = journalMount(document.querySelector('#host'), {scope:'/root'}); };
  `});
  for (const file of ['js/writing.js', 'js/status-ball.js', 'js/lines-editor.js', 'js/notes.js']) await page.addScriptTag({path: path.join(dashboard, file)});
  await page.evaluate(sel => openJournal(sel), selected);
  await page.waitForSelector('#ntdoc');
  return page;
}

const settle = page => page.waitForTimeout(300);
const width = page => page.locator('#ntside').evaluate(el => Math.round(el.getBoundingClientRect().width));
const rows = page => page.locator('#ntlist .ntrow').count();
async function dragSplit(page, dx) {
  const box = await page.locator('.ntsplit').boundingBox();
  await page.mouse.move(box.x + 3, box.y + 40);
  await page.mouse.down();
  await page.mouse.move(box.x + 3 + dx, box.y + 40, {steps: 4});
  await page.mouse.up();
}

test('the body is the plain lines surface and the header keeps only the navigation toggle', browserOnly, async t => {
  const page = await fixture(t, {selected: 'plan'});
  const read = () => page.evaluate(() => {
    const inner = document.querySelector('.ntedinner'), editor = document.querySelector('#nteditor');
    const a = inner.getBoundingClientRect(), b = editor.getBoundingClientRect(), cs = getComputedStyle(inner);
    return {max: cs.maxWidth, margin: `${cs.marginLeft} ${cs.marginRight}`, left: Math.round(a.left - b.left), right: Math.round(b.right - a.right),
      pad: [cs.paddingTop, cs.paddingRight, cs.paddingBottom, cs.paddingLeft], font: getComputedStyle(document.querySelector('#ntdoc')).fontSize,
      hidden: ['.nttitlein', '.ntedctrls', '#ntmeta', '.nthr', '.nteditorhint'].map(selector => {
        const el = document.querySelector(selector); return !el || !el.offsetParent; })};
  });
  const shown = await read();
  assert.deepEqual(shown.hidden, [true, true, true, true, true], 'everything but the navigation toggle is hidden');
  assert.equal(shown.max, 'none');
  assert.equal(shown.margin, '0px 0px');
  assert.ok(shown.left < 20 && shown.right < 20, `fills the width ${shown.left} / ${shown.right}`);
  assert.deepEqual(shown.pad, ['10px', '12px', '72px', '12px']);
  assert.equal(shown.font, '14.5px');
  // the toggle is the only thing at the top, top-left
  const toggle = await page.locator('#ntnavtoggle').boundingBox(), editor = await page.locator('#nteditor').boundingBox();
  assert.equal(await page.locator('#ntnavtoggle').isVisible(), true);
  assert.ok(toggle.x - editor.x < 40 && toggle.y - editor.y < 20, `top left ${toggle.x - editor.x}/${toggle.y - editor.y}`);
  // and the same with the navigation hidden: the body fills the whole width, still not centred
  await page.locator('#ntnavtoggle').click();
  assert.equal(await page.locator('#ntside').isVisible(), false);
  const hidden = await read();
  assert.equal(hidden.max, 'none');
  assert.equal(hidden.margin, '0px 0px');
  assert.ok(hidden.left < 20 && hidden.right < 20, `fills the width ${hidden.left} / ${hidden.right}`);
});

test('the navigation is 280px and resizable, the + is wider, and nothing wraps at the minimum width', browserOnly, async t => {
  const page = await fixture(t, {selected: 'plan'});
  assert.equal(await width(page), 280);
  const plus = await page.getByRole('button', {name: 'New page', exact: true}).boundingBox();
  const search = await page.locator('#ntsearch').boundingBox();
  assert.equal(plus.width, 44);
  assert.ok(Math.abs(plus.height - search.height) < 0.5, `same height ${plus.height} / ${search.height}`);
  assert.ok(search.width > plus.width * 3, 'the search field fills the rest of the row');
  assert.equal(await page.locator('.ntsplit').count(), 1);
  assert.equal(await page.locator('.ntsplit').getAttribute('aria-valuemin'), '240');
  assert.equal(await page.locator('.ntsplit').getAttribute('role'), 'separator');
  // wider, then narrower (clamped at 240), then past the maximum (clamped to min(520, 60% of the pane))
  await dragSplit(page, 100);
  assert.equal(await width(page), 380);
  await dragSplit(page, -400);
  assert.equal(await width(page), 240);
  await dragSplit(page, 1000);
  assert.equal(await width(page), 520);
  await dragSplit(page, -1000);
  assert.equal(await width(page), 240);
  // one line per row, one line for the search row, the group labels and the footer, at that width
  const shape = await page.evaluate(() => {
    const rowEls = [...document.querySelectorAll('#ntlist .ntrow')];
    const control = document.querySelector('.ntsidectrl');
    const searchEl = document.querySelector('#ntsearch');
    return {heights: rowEls.map(el => Math.round(el.getBoundingClientRect().height)),
      control: Math.round(control.getBoundingClientRect().height), search: Math.round(searchEl.getBoundingClientRect().height),
      labels: [...document.querySelectorAll('.ntgroup')].map(el => getComputedStyle(el).whiteSpace),
      titleOverflow: rowEls.map(el => getComputedStyle(el.querySelector('.ntrttl')).textOverflow),
      foot: getComputedStyle(document.querySelector('#ntfoot')).whiteSpace};
  });
  shape.heights.forEach(height => assert.ok(height <= 34, `row height ${height}`));
  assert.ok(shape.control <= shape.search + 20, `the search row stays one line: ${shape.control}`);
  assert.ok(shape.labels.every(value => value === 'nowrap'), shape.labels.join());
  assert.ok(shape.titleOverflow.every(value => value === 'ellipsis'), 'a long title is cut, never wrapped');
  assert.equal(shape.foot, 'nowrap');
  const cut = await page.locator('.ntrow[data-id="long"] .ntrttl').evaluate(el => el.scrollWidth > el.clientWidth);
  assert.equal(cut, true, 'the long title is cut inside the narrow navigation');
  // the width survives a remount, and a double-click on the handle puts it back to the default
  await page.evaluate(() => { mount.dispose(); openJournal(); });
  await page.waitForSelector('#ntdoc');
  assert.equal(await width(page), 240);
  await page.locator('.ntsplit').dblclick();
  await page.waitForFunction(() => Math.round(document.querySelector('#ntside').getBoundingClientRect().width) === 280);
});

test('a double-click renames the row in place: Enter saves, Escape cancels, leaving the field saves', browserOnly, async t => {
  const page = await fixture(t, {selected: 'morning'});
  const patches = () => page.evaluate(() => posts.filter(p => /\/root\/notes\/[^/]+$/.test(p.url)).map(p => p.body));
  await page.locator('.ntrow[data-id="plan"]').dblclick();
  const opened = await page.locator('.ntrttl-in').evaluate(el => ({value: el.value, start: el.selectionStart, end: el.selectionEnd,
    focused: document.activeElement === el, font: getComputedStyle(el).fontSize}));
  assert.deepEqual(opened, {value: 'The plan', start: 0, end: 8, focused: true, font: '13px'});
  // a re-paint of the list must not destroy the field being typed in
  await page.evaluate(() => ntPatchSidebar());
  assert.equal(await page.locator('.ntrttl-in').evaluate(el => el.value + ':' + (document.activeElement === el)), 'The plan:true');
  await page.locator('.ntrttl-in').fill('Renamed plan');
  await page.locator('.ntrttl-in').press('Enter');
  await page.waitForFunction(() => [...document.querySelectorAll('.ntrow .ntrttl')].some(el => el.textContent === 'Renamed plan'));
  assert.deepEqual(await patches(), [{title: 'Renamed plan', expected_revision: 1, expected_content_hash: 'h'}]);
  assert.equal(await page.locator('.ntrttl-in').count(), 0);
  assert.equal(await page.locator('#nttitle').inputValue(), 'Renamed plan', 'the page title follows the rename');
  // Escape drops the typed title and saves nothing
  await page.locator('.ntrow[data-id="plan"]').dblclick();
  await page.locator('.ntrttl-in').fill('Discarded');
  await page.locator('.ntrttl-in').press('Escape');
  assert.equal(await page.locator('.ntrttl-in').count(), 0);
  assert.equal(await page.locator('.ntrow[data-id="plan"] .ntrttl').innerText(), 'Renamed plan');
  assert.equal((await patches()).length, 1);
  // leaving the field saves the typed title; an empty one is saved as it is and reads "Untitled"
  await page.locator('.ntrow[data-id="plan"]').dblclick();
  await page.locator('.ntrttl-in').fill('Saved by leaving');
  await page.locator('#ntdoc').click();
  await page.waitForFunction(() => [...document.querySelectorAll('.ntrow .ntrttl')].some(el => el.textContent === 'Saved by leaving'));
  assert.equal((await patches()).length, 2);
  await page.locator('.ntrow[data-id="plan"]').dblclick();
  await page.locator('.ntrttl-in').fill('');
  await page.locator('.ntrttl-in').press('Enter');
  await page.waitForFunction(() => document.querySelector('.ntrow[data-id="plan"] .ntrttl')?.textContent === 'Untitled');
  assert.deepEqual((await patches())[2], {title: '', expected_revision: 3, expected_content_hash: 'h'});
});

test('the + creates a page and opens its row for renaming, then the caret goes into the body', browserOnly, async t => {
  const page = await fixture(t, {selected: 'morning'});
  await page.getByRole('button', {name: 'New page', exact: true}).click();
  await page.waitForSelector('.ntrttl-in');
  const made = await page.locator('.ntrow.on .ntrttl-in').evaluate(el => ({value: el.value, focused: document.activeElement === el,
    start: el.selectionStart, end: el.selectionEnd}));
  assert.deepEqual(made, {value: 'Daily', focused: true, start: 0, end: 5});
  await page.locator('.ntrttl-in').fill('Fresh page');
  await page.locator('.ntrttl-in').press('Enter');
  await page.waitForFunction(() => [...document.querySelectorAll('.ntrow .ntrttl')].some(el => el.textContent === 'Fresh page'));
  assert.deepEqual(await page.evaluate(() => posts.filter(p => /\/root\/notes\/[^/]+$/.test(p.url)).map(p => p.body.title)), ['Fresh page']);
  await page.waitForFunction(() => document.activeElement?.id === 'ntdoc');
});

test('the navigation pages: the first page, the next one on scroll, and the server’s total', browserOnly, async t => {
  const rows75 = Array.from({length: 75}, (_, index) => note(`n${index}`, index === 74 ? 'Needle in the last page' : `Page ${index}`,
    new Date(Date.parse('2026-11-20T12:00:00Z') - index * 3600000).toISOString()));
  rows75.push(note('pinned', 'A pinned page', '2026-01-01T00:00:00Z', {pinned: true}));
  const page = await fixture(t, {rows: rows75, selected: 'n0'});
  assert.equal(await rows(page), 30, 'only the first page is read');
  assert.match(await page.evaluate(() => requests[0]), /limit=30/);
  assert.equal(await page.locator('#ntfoot').innerText(), '76 pages');
  // scrolling near the bottom reads the next page, with no row twice
  await page.evaluate(() => { const list = document.querySelector('#ntlist'); list.scrollTop = list.scrollHeight; });
  await page.waitForFunction(() => document.querySelectorAll('#ntlist .ntrow').length > 30);
  assert.equal(await rows(page), 60);
  assert.equal(await page.evaluate(() => { const ids = [...document.querySelectorAll('#ntlist .ntrow')].map(el => el.dataset.id);
    return ids.length === new Set(ids).size; }), true);
  assert.equal(await page.locator('#ntfoot').innerText(), '76 pages');
  // a match in an older page is found: the search reads the remaining pages itself
  await page.locator('#ntsearch').fill('Needle');
  await page.waitForFunction(() => document.querySelectorAll('#ntlist .ntrow').length === 1);
  assert.equal(await page.locator('#ntlist .ntrow .ntrttl').innerText(), 'Needle in the last page');
  assert.ok((await page.evaluate(() => requests.filter(url => /cursor=/.test(url)).length)) >= 2);
  // clearing the search stops the reading and keeps what is loaded
  await page.locator('#ntsearch').fill('');
  await page.waitForFunction(() => document.querySelectorAll('#ntlist .ntrow').length > 1);
  assert.equal(await rows(page), 76);
});

test('a refresh after a rename keeps the list the owner scrolled to', browserOnly, async t => {
  const rows90 = Array.from({length: 90}, (_, index) => note(`n${index}`, `Page ${index}`,
    new Date(Date.parse('2026-11-20T12:00:00Z') - index * 3600000).toISOString()));
  const page = await fixture(t, {rows: rows90, selected: 'n0'});
  await page.evaluate(() => { const list = document.querySelector('#ntlist'); list.scrollTop = list.scrollHeight; });
  await page.waitForFunction(() => document.querySelectorAll('#ntlist .ntrow').length === 60);
  // away from the bottom, so the rename itself does not ask for a third page
  await page.evaluate(() => { document.querySelector('#ntlist').scrollTop = 0; });
  await page.waitForTimeout(100);
  await page.locator('.ntrow[data-id="n1"]').dblclick();
  await page.locator('.ntrttl-in').fill('Renamed while scrolled');
  await page.locator('.ntrttl-in').press('Enter');
  await page.waitForFunction(() => [...document.querySelectorAll('.ntrow .ntrttl')].some(el => el.textContent === 'Renamed while scrolled'));
  assert.equal(await rows(page), 60, 'the refresh reloads the pages that were already scrolled to');
});

test('the remembered page outside the first page is read by id and opened', browserOnly, async t => {
  const rows45 = Array.from({length: 45}, (_, index) => note(`n${index}`, `Page ${index}`,
    new Date(Date.parse('2026-11-20T12:00:00Z') - index * 3600000).toISOString()));
  const page = await fixture(t, {rows: rows45, selected: 'n44'});
  assert.equal(await page.evaluate(() => requests.some(url => /\/root\/notes\/n44$/.test(url))), true);
  assert.equal(await page.locator('.ntrow.on').getAttribute('data-id'), 'n44');
  assert.equal(await page.locator('#nttitle').inputValue(), 'Page 44');
  assert.match(await page.locator('#ntdoc').innerText(), /One two three four/);
});
test('the navigation button stays in view when a long page is scrolled, and still collapses the navigation', browserOnly, async t => {
  const long = note('longpage', 'Long page', '2026-11-21T10:00:00Z', {pinned: true, content: Array.from({length: 120}, (_, i) => 'Line number ' + i).join('\n')});
  const page = await fixture(t, {rows: [long, ...NOTES], selected: 'longpage'});
  await page.evaluate(() => { document.querySelector('#nteditor').scrollTop = 1500; });
  await settle(page);
  const box = await page.locator('#ntnavtoggle').boundingBox(), editor = await page.locator('#nteditor').boundingBox();
  assert.ok(box.y >= editor.y - 1 && box.y < editor.y + 60, `the button is at the top of the page area (${box.y} vs ${editor.y})`);
  await page.locator('#ntnavtoggle').click();
  assert.equal(await width(page), 0, 'the navigation collapses from a scrolled page');
});

test('with the navigation hidden the text sits at the left edge and no stray border is left', browserOnly, async t => {
  const page = await fixture(t, {selected: 'plan'});
  await page.locator('#ntnavtoggle').click(); await settle(page);
  const m = await page.evaluate(() => { const e = document.querySelector('#nteditor'), d = document.querySelector('#ntdoc').getBoundingClientRect(), h = document.querySelector('#host').getBoundingClientRect();
    return {border: getComputedStyle(e).borderLeftWidth, left: Math.round(d.left - h.left)}; });
  assert.equal(m.border, '0px');
  assert.ok(m.left <= 14, `text starts at the left edge (${m.left}px)`);
});
