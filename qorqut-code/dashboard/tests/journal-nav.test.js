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

const north = {slug: 'north', id: '11111111-1111-4111-8111-111111111111'};
const south = {slug: 'south', id: '22222222-2222-4222-8222-222222222222'};
async function fixture(t, {rows = NOTES, selected = null, scope = '/root', focus = false, saveMs = 60000} = {}) {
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
    const state = {scope:'global', session:{is_owner:true}, projects:${JSON.stringify([north, south])}};
    let tView = 'globalNotes';
    const stored = new Map(), posts = [], requests = [];
    window.rows = ${JSON.stringify(rows)};
    const ls = (k,v) => v === undefined ? stored.get(k) : stored.set(k,v);
    // Pause one request while the test types into the real editor.
    const hold = (url, start) => {
      window.gate = {url, ...Promise.withResolvers()};
      if (start) window.pending = start();
    };
    const pause = url => {
      if (window.gate?.url !== url) return;
      if (gate.reads) return gate.reads.shift()?.promise;
      if (gate.started && !gate.repeat) return;
      gate.started = true;
      return gate.promise;
    };
    // The server's page order and its cursors: pinned first, then the newest edit, ties by id.
    window.order = () => {
      const by = (a, b) => Date.parse(b.updatedAt || 0) - Date.parse(a.updatedAt || 0) || String(a.id).localeCompare(String(b.id));
      return [...window.rows.filter(r => r.pinned).sort(by), ...window.rows.filter(r => !r.pinned).sort(by)];
    };
    const api = async url => {
      requests.push(url);
      const single = /\\/notes\\/([^/?]+)/.exec(url);
      if (single) {
        const row = structuredClone(window.rows.find(r => r.id === decodeURIComponent(single[1])));
        const reply = await pause(url);
        if (reply) return reply;
        if (!row) throw {error: 'Not found', httpStatus: 404};
        return row;
      }
      const query = new URLSearchParams(url.split('?')[1] || ''), order = window.order();
      const at = Number(query.get('cursor') || 0), limit = Number(query.get('limit') || 30);
      const snapshot = {items: order.slice(at, at + limit).map(r => structuredClone(r)),
        next_cursor: at + limit < order.length ? String(at + limit) : null, total: order.length};
      return await pause(url) ?? snapshot;
    };
    const post = async (url, body) => {
      posts.push({url, body});
      const target = window.rows;
      await pause(url);
      const single = /\\/notes\\/([^/]+)$/.exec(url);
      if (single) {
        if (window.refuseWrite) return {error: 'Conflict'};
        const row = target.find(r => r.id === decodeURIComponent(single[1]));
        if (!row) return {error: 'Not found'};
        const {expected_revision, expected_content_hash, target_project_id, ...fields} = body;
        const project = state.projects.find(p => url.startsWith('/project/' + p.slug + '/'));
        if (target_project_id !== project?.id || row.revision !== expected_revision || row.content_hash !== expected_content_hash)
          return {error: 'Conflict', httpStatus: 409};
        Object.assign(row, fields, {revision: (row.revision || 1) + 1});
        if (project) row.content_hash = project.slug + '-' + row.id + '-' + row.revision;
        else if ('content' in fields) row.content_hash = 'h' + row.revision;
        return structuredClone(row);
      }
      if (window.rejectCreate) return {error: 'Temporarily unavailable'};
      const made = {id: 'made-' + posts.length, title: body.title, content: '', revision: 1, content_hash: 'n',
        date: '2026-11-20', createdAt: '2026-11-20T12:00:00Z', updatedAt: '2026-11-20T12:00:00Z', pinned: false,
        statuses: {}, filerSubmissions: []};
      target.unshift(made);
      return structuredClone(made);
    };
    const notices = [], onChange = () => {}, modal = () => {};
    const ctxMenu = (x, y, items) => { window.menu = items; };
    const T_DAY=86400000, SJ_ZONE='UTC', tToday=()=>Date.parse('2026-11-20');
    const sjToday=()=> '2026-11-20', sjDate=s=>s.slice(0,10);
    const esc = s => String(s ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
    const ICO_PLUS='<svg viewBox="0 0 24 24"></svg>', ICO_UPLOAD='', ICO_PIN='', ICO_PENCIL='', SVG_TINBOX='', aicon=()=>'', agentGlyph=()=>'';
    const srcActive=()=>false, srcFilingLine=()=>'', workRelatedChips=()=>{}, newRequestId=()=>'r';
    window.requests = requests; window.posts = posts;
    window.openJournal = (sel, scope = '/root') => {
      if (sel) ls('nt:' + scope, sel);
      window.mount = journalMount(document.querySelector('#host'), {scope});
    };
  `});
  for (const file of ['js/feedback.js', 'js/writing.js', 'js/status-ball.js', 'js/lines-editor.js']) await page.addScriptTag({path: path.join(dashboard, file)});
  await page.evaluate(() => { window.say = (text, options = {}) => { notices.push(text); window.said = {text, ...options}; }; });
  // The pause before a save by itself is long here, so a test sees only the saves it asks for.
  const notes = fs.readFileSync(path.join(dashboard, 'js/notes.js'), 'utf8');
  assert.ok(notes.includes('NT_SAVE_MS = 1000'));
  await page.addScriptTag({content: notes.replace('NT_SAVE_MS = 1000', `NT_SAVE_MS = ${saveMs}`)});
  if (focus) await page.addScriptTag({path: path.join(dashboard, 'js/focus-journal.js')});
  await page.evaluate(([sel, scope]) => openJournal(sel, scope), [selected, scope]);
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

test('a failed create leaves the previous Journal page writable', browserOnly, async t => {
  const page = await fixture(t, {selected: 'plan'});
  await page.evaluate(async () => {
    window.rejectCreate = true;
    await ntCreateNew(true);
  });
  await page.locator('#ntdoc').fill('After a failed create');
  const result = await page.evaluate(async () => ({
    saved: await ntSaveNow(),
    stored: window.rows.find(row => row.id === 'plan').content,
    writes: window.posts.map(request => request.url),
  }));
  assert.equal(result.saved, true);
  assert.equal(result.stored, 'After a failed create');
  assert.deepEqual(result.writes, ['/root/notes', '/root/notes/plan']);
});

const stored = page => page.evaluate(() => rows.find(row => row.id === 'plan').content);

test('typing is saved by itself, and a word shows only while it is not', browserOnly, async t => {
  const page = await fixture(t, {selected: 'plan', saveMs: 600});
  const word = page.locator('#ntsavestate');
  assert.equal(await word.innerText(), '');
  await page.locator('#ntdoc').fill('Typed and left alone');
  assert.equal(await word.innerText(), 'Saving…');
  await page.waitForFunction(() => !mount.dirty());
  assert.equal(await stored(page), 'Typed and left alone');
  assert.equal(await word.innerText(), '');
  assert.equal(await page.evaluate(() => posts.length), 1);
});

test('hiding the page or leaving the Journal saves at once', browserOnly, async t => {
  const page = await fixture(t, {selected: 'plan'});
  await page.locator('#ntdoc').fill('Before the page is hidden');
  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', {value: true, configurable: true});
    document.dispatchEvent(new Event('visibilitychange'));
    delete document.hidden;
  });
  await page.waitForFunction(() => !mount.dirty());
  assert.equal(await stored(page), 'Before the page is hidden');
  await page.evaluate(() => document.body.insertAdjacentHTML('beforeend', '<input id="elsewhere">'));
  await page.locator('#ntdoc').click();
  await page.locator('#ntdoc').fill('Before the focus leaves');
  await page.evaluate(() => document.querySelector('#elsewhere').focus());
  await page.waitForFunction(() => !mount.dirty());
  assert.equal(await stored(page), 'Before the focus leaves');
});

test('closing the page asks only while something is unsaved', browserOnly, async t => {
  const page = await fixture(t, {selected: 'plan'});
  const asks = () => page.evaluate(() => !window.dispatchEvent(new Event('beforeunload', {cancelable: true})));
  assert.equal(await asks(), false);
  await page.locator('#ntdoc').fill('Half a thought');
  assert.equal(await asks(), true);
  await page.waitForFunction(() => !mount.dirty());   // and the save had begun with the question
  assert.equal(await stored(page), 'Half a thought');
  assert.equal(await asks(), false);
});

for (const keep of [true, false]) {
  test(`a page changed somewhere else is not overwritten; the owner keeps ${keep ? 'their text' : 'the other version'}`, browserOnly, async t => {
    const page = await fixture(t, {selected: 'plan'});
    await page.evaluate(() => {
      Object.assign(rows.find(row => row.id === 'plan'), {content: 'From elsewhere', revision: 2, content_hash: 'h2'});
    });
    await page.locator('#ntdoc').fill('Mine');
    assert.equal(await page.evaluate(() => ntSaveNow()), false);
    assert.equal(await stored(page), 'From elsewhere');
    assert.equal(await page.locator('#ntsavestate').innerText(), 'Not saved');
    await page.getByRole('button', {name: keep ? 'Keep my text' : 'Use the other version'}).click();
    await page.waitForFunction(() => ntEditState && !mount.dirty());
    assert.equal(await stored(page), keep ? 'Mine' : 'From elsewhere');
    assert.equal(await page.locator('#ntdoc').innerText(), keep ? 'Mine' : 'From elsewhere');
    assert.equal(await page.locator('#nterror').isVisible(), false);
  });
}

const waiting = page => page.waitForFunction(() => gate.started);
const resume = page => page.evaluate(() => { gate.resolve(); return pending; });
async function slowCreate(page, url = '/root/notes') {
  await page.evaluate(url => hold(url, () => ntCreateNew(true)), url);
  await waiting(page);
}
async function reopenPlan(page, text) {
  await page.evaluate(async () => { await mount.select('morning'); await mount.fetch(); await mount.select('plan'); });
  assert.equal(await page.locator('#ntdoc').innerText(), text);
}

for (const failure of ['returned error', 'rejection']) {
  for (const dirty of [false, true]) {
    test(`create ${failure} with a ${dirty ? 'dirty' : 'clean'} page preserves edits on save and reopen`, browserOnly, async t => {
      const page = await fixture(t, {selected: 'plan'});
      if (dirty) await page.locator('#ntdoc').fill('Before creating');
      await slowCreate(page);
      await page.evaluate(failure => {
        if (failure === 'rejection') gate.reject(new TypeError('Offline'));
        else { window.rejectCreate = true; gate.resolve(); }
        return pending;
      }, failure);
      await page.locator('#ntdoc').fill('Still on the plan');
      assert.equal(await page.evaluate(() => mount.dirty()), true);
      assert.equal(await page.evaluate(() => ntSaveNow()), true);
      const writes = await page.evaluate(() => posts.map(({url, body}) => [url, body.content, body.expected_revision]));
      assert.deepEqual(writes, [
        ...(dirty ? [['/root/notes/plan', 'Before creating', 1]] : []),
        ['/root/notes', undefined, undefined], ['/root/notes/plan', 'Still on the plan', dirty ? 2 : 1],
      ]);
      await reopenPlan(page, 'Still on the plan');
    });
  }
}

for (const [phase, url] of [['creation', '/root/notes'], ['list refresh', '/root/notes?limit=30']]) {
  test(`typing during ${phase} saves to the original page before opening the new title`, browserOnly, async t => {
    const page = await fixture(t, {selected: 'plan'});
    await page.locator('#ntdoc').fill('Before creating');
    await slowCreate(page, url);
    await page.locator('#ntdoc').fill('During creation');
    await resume(page);
    assert.equal(await page.locator('.ntrow.on').getAttribute('data-id'), 'made-2');
    assert.equal(await page.locator('.ntrow.on .ntrttl-in').count(), 1);
    assert.deepEqual(await page.evaluate(() => posts.map(({url, body}) => [url, body.content, body.expected_revision])), [
      ['/root/notes/plan', 'Before creating', 1], ['/root/notes', undefined, undefined], ['/root/notes/plan', 'During creation', 2],
    ]);
    await reopenPlan(page, 'During creation');
  });
}

for (const first of ['save', 'list']) {
  test(`a keyboard save survives a stale create refresh when the ${first} returns first`, browserOnly, async t => {
    const page = await fixture(t, {selected: 'plan'});
    await slowCreate(page, '/root/notes?limit=30');
    await page.locator('#ntdoc').fill('Saved during refresh');
    if (first === 'list') await page.evaluate(() => { window.list = gate; hold('/root/notes/plan'); });
    await page.locator('#ntdoc').press('Control+s');
    if (first === 'list') {
      await waiting(page);
      await page.evaluate(() => list.resolve());
      assert.equal(await page.evaluate(() => ntSel), 'plan', 'wait for the pending write');
    } else {
      await page.waitForFunction(() => !mount.dirty());
      assert.equal(await page.evaluate(() => rows.find(r => r.id === 'plan').content), 'Saved during refresh');
    }
    await resume(page);
    assert.equal(await page.evaluate(() => ntSel), 'made-1');
    await page.evaluate(() => mount.select('plan')); // Reopen directly from the refreshed list.
    const reopened = [await page.locator('#nttitle').inputValue(), await page.locator('#ntdoc').innerText()];
    await page.locator('#ntdoc').fill('Next edit');
    const next = await page.evaluate(async () => { await ntSaveNow(); return posts.at(-1); });
    assert.deepEqual([...reopened, next.url, next.body.expected_revision, next.body.expected_content_hash],
      ['The plan', 'Saved during refresh', '/root/notes/plan', 2, 'h2']);
  });
}

test('a failed late write blocks navigation and leaving until the original page is saved', browserOnly, async t => {
  const page = await fixture(t, {selected: 'plan'});
  await slowCreate(page);
  await page.locator('#ntdoc').fill('Keep for retry');
  await page.evaluate(() => { window.refuseWrite = true; });
  await resume(page);
  assert.equal(await page.locator('.ntrow.on').getAttribute('data-id'), 'plan');
  assert.equal(await page.locator('#ntdoc').innerText(), 'Keep for retry');
  assert.equal(await page.evaluate(() => mount.flush()), false);
  assert.equal(await page.evaluate(() => mount.dirty()), true);
  assert.equal(await page.evaluate(() => { window.refuseWrite = false; return mount.flush(); }), true);
  assert.equal(await page.evaluate(() => ntEditState), null, 'successful leave detaches the editor');
  assert.equal(await page.evaluate(() => rows.find(r => r.id === 'plan').content), 'Keep for retry');
});

test('Save cannot acknowledge an edit made during the write', browserOnly, async t => {
  const page = await fixture(t, {selected: 'plan'});
  await page.locator('#ntdoc').fill('First edit');
  await page.evaluate(() => hold('/root/notes/plan', () => ntSaveNow()));
  await waiting(page);
  await page.locator('#ntdoc').fill('Latest edit');
  assert.equal(await resume(page), false);
  assert.equal(await page.evaluate(() => mount.dirty()), true);
  assert.equal(await page.evaluate(() => ntSaveNow()), true);
  await reopenPlan(page, 'Latest edit');
});

for (const found of [true, false]) {
  test(`a slow page read saves late edits before opening ${found ? 'the selected page' : 'the missing-page fallback'}`, browserOnly, async t => {
    const page = await fixture(t, {selected: 'plan'});
    await page.evaluate(found => {
      if (found) rows.push({...rows[0], id: 'older', title: 'Older page'});
      hold('/root/notes/older', () => mount.select('older'));
    }, found);
    await waiting(page);
    await page.locator('#ntdoc').fill('While reading');
    await resume(page);
    assert.equal(await page.evaluate(() => ntSel), found ? 'older' : null);
    assert.equal(await page.evaluate(() => rows.find(r => r.id === 'plan').content), 'While reading');
    await reopenPlan(page, 'While reading');
  });
}

for (const id of ['morning', 'plan']) {
  test(`a delayed creation cannot replace ${id === 'plan' ? 'a reopened editor' : 'a newer selection'}`, browserOnly, async t => {
    const page = await fixture(t, {selected: 'plan'});
    await slowCreate(page);
    await page.evaluate(async id => { await mount.select('morning'); await mount.select(id); }, id);
    await page.locator('#ntdoc').fill('New editor');
    await resume(page);
    assert.equal(await page.locator('.ntrow.on').getAttribute('data-id'), id);
    assert.equal(await page.evaluate(() => mount.dirty()), true);
  });
}

for (const action of ['create', 'read']) {
  test(`a late ${action} cannot replace the editor after switching projects`, browserOnly, async t => {
    const page = await fixture(t, {selected: 'plan'});
    if (action === 'create') await slowCreate(page);
    else {
      await page.evaluate(() => hold('/root/notes/older', () => mount.select('older')));
      await waiting(page);
    }
    await page.evaluate(() => {
      mount.dispose();
      state.projects = [{slug: 'south', id: 'south-id'}];
      window.rows = [{...rows[0], id: 'plan', title: 'South', revision: 8, content_hash: 'south-hash'}];
      ls('nt:south', 'plan');
      window.mount = journalMount(document.querySelector('#host'), {scope: 'south'});
    });
    await page.locator('#ntdoc').fill('New project draft');
    await resume(page);
    assert.deepEqual(await page.evaluate(() => [ntSel, ntEditState.project, ntEditState.revision, ntEditState.content_hash,
      mount.dirty(), requests.filter(url => url.startsWith('/project/')).length]), ['plan', 'south', 8, 'south-hash', true, 1]);
    assert.equal(await page.locator('#ntdoc').innerText(), 'New project draft');
  });
}

test('pinning a different Journal page preserves the open page revision', browserOnly, async t => {
  const page = await fixture(t, {selected: 'plan'});
  await page.evaluate(() => ntTogglePin(ntById('morning')));
  await page.locator('#ntdoc').fill('After a pin');
  const requests = await page.evaluate(async () => {
    await ntSaveNow();
    return window.posts.map(({url, body}) => [url, body.expected_revision]);
  });
  assert.deepEqual(requests, [['/root/notes/morning', 1], ['/root/notes/plan', 1]]);
});

const projectRows = (slug, pinned = false) => NOTES.slice(0, 2).map(n => ({
  ...n, pinned: n.id === 'morning' && pinned, content_hash: `${slug}-${n.id}-1`,
}));
const openPlan = (t, pinned) => fixture(t, {selected: 'plan', scope: 'north', rows: projectRows('north', pinned)});
const projectWrite = (project, id, revision, fields) => ({
  url: `/project/${project.slug}/notes/${id}`,
  body: {target_project_id: project.id, expected_revision: revision, expected_content_hash: `${project.slug}-${id}-${revision}`, ...fields},
});

async function changeRow(page, action, {id = 'plan', title = 'Renamed', wait} = {}) {
  await page.evaluate(({action, id, title, wait}) => {
    const start = async () => {
      if (action !== 'rename') return ntTogglePin(ntById(id));
      ntStartRename(id);
      // The text has lost the focus to the row's field, as for an owner who types a name: that is not leaving the Journal.
      await new Promise(resolve => setTimeout(resolve, 20));
      document.querySelector('.ntrttl-in').value = title;
      return ntFinishRename(true);
    };
    if (!wait) return start();
    hold(wait === 'refresh' ? ntPageUrl(ntScope()) : ntEndpoint() + '/' + id, start);
  }, {action, id, title, wait});
  if (wait) await waiting(page);
}

async function savePlan(page, project, revision, title, content, success = true) {
  const result = await page.evaluate(async () => ({
    saved: await ntSaveNow(), request: posts.at(-1), dirty: mount.dirty(), stored: rows.find(r => r.id === 'plan').content,
  }));
  assert.deepEqual(result.request, projectWrite(project, 'plan', revision, {title, content, statuses: {}}));
  assert.equal(result.saved, success);
  assert.equal(result.dirty, !success);
  assert.equal(await page.locator('#ntdoc').innerText(), content);
  assert.equal(await page.locator('#nttitle').inputValue(), title);
  if (success) assert.equal(result.stored, content);
}

for (const action of ['pin', 'unpin', 'rename']) {
  test(`${action} on a different row preserves the open project's page, revision and hash`, browserOnly, async t => {
    const page = await openPlan(t, action === 'unpin');
    await changeRow(page, action, {id: 'morning'});
    await page.locator('#ntdoc').fill('For the plan');
    await savePlan(page, north, 1, 'The plan', 'For the plan');
    const fields = action === 'rename' ? {title: 'Renamed'} : {pinned: action === 'pin'};
    assert.deepEqual(await page.evaluate(() => posts[0]), projectWrite(north, 'morning', 1, fields));
    assert.equal(await page.evaluate(() => rows.find(r => r.id === 'morning').revision), 2);
  });
}

test('pin, unpin and rename on the open page advance each subsequent write without losing a draft', browserOnly, async t => {
  const page = await openPlan(t);
  await page.locator('#ntdoc').fill('Draft before the pin');
  for (const action of ['pin', 'unpin', 'rename']) await changeRow(page, action);
  assert.deepEqual(await page.evaluate(() => posts), [
    projectWrite(north, 'plan', 1, {pinned: true}), projectWrite(north, 'plan', 2, {pinned: false}),
    projectWrite(north, 'plan', 3, {title: 'Renamed'}),
  ]);
  await savePlan(page, north, 4, 'Renamed', 'Draft before the pin');
});

for (const action of ['pin', 'rename']) {
  for (const stale of ['revision', 'hash']) {
    test(`${action} from a newer list keeps the editor's stale ${stale} so the draft conflicts`, browserOnly, async t => {
      const page = await openPlan(t);
      await page.locator('#ntdoc').fill('Uncommitted draft');
      await page.evaluate(async stale => {
        const remote = rows.find(r => r.id === 'plan');
        remote.content = 'Unseen text';
        if (stale === 'revision') remote.revision++;
        else remote.content_hash = 'different';
        await mount.fetch();
      }, stale);
      await changeRow(page, action);
      await savePlan(page, north, 1, 'The plan', 'Uncommitted draft', false);
      const remote = await page.evaluate(() => rows.find(r => r.id === 'plan'));
      assert.equal(remote.content, 'Unseen text');
      assert.equal(remote.revision, stale === 'revision' ? 3 : 2);
      assert.equal(action === 'rename' ? remote.title : remote.pinned, action === 'rename' ? 'Renamed' : true);
    });
  }

  for (const wait of ['write', 'refresh']) {
    test(`a delayed ${action} ${wait} cannot reach a different project with the same page ID`, browserOnly, async t => {
      const page = await openPlan(t);
      await changeRow(page, action, {wait});
      await page.evaluate(next => {
        mount.dispose();
        window.rows = next;
        openJournal('plan', 'south');
      }, projectRows('south'));
      await page.locator('#ntdoc').fill('South draft');
      const reads = await page.evaluate(() => requests.length);
      await resume(page);
      assert.equal(await page.evaluate(() => requests.length), reads, 'no follow-up fetch in the new project');
      assert.equal(await page.evaluate(() => mount.dirty()), true);
      await savePlan(page, south, 1, 'The plan', 'South draft');
    });

    test(`a delayed ${action} ${wait} cannot change a reopened editor for the same page`, browserOnly, async t => {
      const page = await openPlan(t);
      await changeRow(page, action, {wait});
      await page.evaluate(async wait => {
        await mount.select('morning');
        // A pending refresh already has a snapshot. Reopen from a more recent one.
        if (wait === 'refresh') {
          Object.assign(rows.find(r => r.id === 'plan'), {title: 'Latest', revision: 3, content_hash: 'north-plan-3'});
          await mount.fetch();
        }
        await mount.select('plan');
      }, wait);
      await page.locator('#ntdoc').fill('Second editor');
      const reads = await page.evaluate(() => requests.length);
      await resume(page);
      assert.equal(await page.evaluate(() => requests.length), reads);
      assert.equal(await page.evaluate(() => mount.dirty()), true);
      if (wait === 'write') {
        await savePlan(page, north, 1, 'The plan', 'Second editor', false);
        const remote = await page.evaluate(() => rows.find(r => r.id === 'plan'));
        assert.equal(remote.revision, 2);
        assert.equal(remote.content, 'One two three four.');
      } else {
        assert.equal(await page.locator('.ntrow.on .ntrttl').innerText(), 'Latest');
        await savePlan(page, north, 3, 'Latest', 'Second editor');
      }
    });
  }
}

for (const first of ['save', 'refresh']) {
  test(`an accepted rename reaches the next save when the ${first} finishes first`, browserOnly, async t => {
    const page = await openPlan(t);
    if (first === 'refresh') await page.locator('#ntdoc').fill('Draft during rename');
    await changeRow(page, 'rename', {wait: 'refresh'});
    assert.equal(await page.locator('.ntrow.on .ntrttl').innerText(), 'Renamed');
    assert.equal(await page.locator('#nttitle').inputValue(), 'Renamed');
    if (first === 'save') await page.locator('#ntdoc').fill('Draft during rename');
    if (first === 'refresh') {
      await page.evaluate(() => {
        window.list = gate;
        hold('/project/north/notes/plan');
        window.write = ntSaveNow();
      });
      await waiting(page);
      await page.evaluate(() => { list.resolve(); return pending; });
      assert.equal(await page.evaluate(() => { gate.resolve(); return write; }), true);
    } else {
      assert.equal(await page.evaluate(() => ntSaveNow()), true);
      await resume(page);
    }
    assert.deepEqual(await page.evaluate(() => posts.at(-1)),
      projectWrite(north, 'plan', 2, {title: 'Renamed', content: 'Draft during rename', statuses: {}}));
    assert.deepEqual(await page.evaluate(() => {
      const row = ntById('plan');
      return [row.title, row.revision, row.content_hash, row.content, mount.dirty()];
    }), ['Renamed', 3, 'north-plan-3', 'Draft during rename', false]);
    await page.locator('#ntdoc').fill('Follow-up');
    await savePlan(page, north, 3, 'Renamed', 'Follow-up');
    await reopenPlan(page, 'Follow-up');
  });
}

test('an older rename refresh cannot undo a later title or its save preconditions', browserOnly, async t => {
  const page = await openPlan(t);
  await changeRow(page, 'rename', {wait: 'refresh'});
  await changeRow(page, 'rename', {title: 'Later title'});
  await page.locator('#ntdoc').fill('New draft');
  await resume(page);
  assert.equal(await page.locator('.ntrow.on .ntrttl').innerText(), 'Later title');
  await savePlan(page, north, 3, 'Later title', 'New draft');
});

test('Focus retains a saved Journal page across projects while the next list reads are pending', browserOnly, async t => {
  const page = await fixture(t, {selected: 'plan', focus: true});
  await page.locator('#ntdoc').fill('Confirmed edit');
  assert.equal(await page.evaluate(() => ntSaveNow()), true);
  await page.evaluate(next => {
    mount.dispose();
    window.rootRows = rows;
    window.rows = next;
    openJournal('plan', 'south');
  }, projectRows('south'));
  await page.waitForSelector('#ntdoc');
  assert.equal(await page.evaluate(() => ntEditState.project), 'south');
  await page.evaluate(() => {
    mount.dispose();
    window.rows = rootRows;
    const host = document.querySelector('#host');
    host.classList.add('agfocus-notes');
    localStorage.setItem('qorqbot.notesCarried.test', '1');
    hold('/root/notes?limit=30');
    gate.repeat = true; // Both the Journal mount and Focus request a fresh list.
    window.closeFocus = focusJournal.mount({view: 'focus', focusMount: host, agentId: 'test'}, document.body);
  });
  await waiting(page);
  assert.deepEqual(await page.evaluate(() => [ntScope(), ntSel, document.querySelector('#ntdoc').innerText,
    ntEditState.revision, ntEditState.content_hash]), ['/root', 'plan', 'Confirmed edit', 2, 'h2']);
  await page.locator('#ntdoc').fill('Next edit in Focus');
  assert.equal(await page.evaluate(() => ntSaveNow()), true);
  assert.deepEqual(await page.evaluate(() => posts.at(-1)), {url: '/root/notes/plan',
    body: {title: 'The plan', content: 'Next edit in Focus', statuses: {}, expected_revision: 2, expected_content_hash: 'h2'}});
  await page.evaluate(() => { closeFocus(); gate.resolve(); });
});

async function checkOpenPage(page, scope, row) {
  const {id, content, title, revision, content_hash} = row;
  assert.equal(await page.locator('#ntdoc').innerText(), content);
  assert.equal(await page.locator('#nttitle').inputValue(), title);
  assert.equal(await page.locator('.ntrow.on .ntrttl').innerText(), title || 'Untitled');
  assert.deepEqual(await page.evaluate(() => {
    const s = ntEditState;
    return [ntScope(), ntSel, s.project, s.id, s.revision, s.content_hash, s.dirty, s.saving,
      ntById(ntSel), rows.find(r => r.id === ntSel)];
  }), [scope, id, scope, id, revision, content_hash, false, false, row, row]);
}

async function saveFromPage(page, project, row, content) {
  await page.locator('#ntdoc').fill(content);
  return saveDraft(page, project, row, content);
}

async function saveDraft(page, project, row, content) {
  const {id, title, revision, content_hash} = row;
  await page.locator('#ntdoc').press('Control+s');
  await page.waitForFunction(() => !ntEditState.saving);
  const fields = {title, content, statuses: {}};
  assert.deepEqual(await page.evaluate(() => posts.at(-1)), project ? projectWrite(project, id, revision, fields) : {
    url: '/root/notes/' + id, body: {expected_revision: revision, expected_content_hash: content_hash, ...fields},
  });
  const saved = {...row, content, revision: revision + 1,
    content_hash: project ? `${project.slug}-${id}-${revision + 1}` : 'h' + (revision + 1)};
  await checkOpenPage(page, project?.slug || '/root', saved);
  return saved;
}

// Both the Journal mount and Focus take a snapshot on entry. Release them separately
// while the editor stays mounted, allowing other reads and saves to finish in between.
async function focusWithHeldReads(page, saved) {
  await page.evaluate(next => {
    mount.dispose();
    window.rootRows = rows;
    window.rows = next;
    openJournal('plan', 'south');
  }, projectRows('south'));
  await page.waitForFunction(() => ntEditState?.project === 'south');
  await page.evaluate(() => {
    mount.dispose();
    window.rows = rootRows;
    const host = document.querySelector('#host');
    host.classList.add('agfocus-notes');
    localStorage.setItem('qorqbot.notesCarried.test', '1');
    hold('/root/notes?limit=30');
    window.entry = [Promise.withResolvers(), Promise.withResolvers()];
    gate.reads = entry.slice();
    window.closeFocus = focusJournal.mount({view: 'focus', focusMount: host, agentId: 'test'}, document.body);
  });
  await page.waitForFunction(() => !gate.reads.length);
  await checkOpenPage(page, '/root', saved);
}
const releaseEntry = (page, index) => page.evaluate(i => entry[i].resolve(), index);

for (const [before, first] of [['no refresh', 0], ['an unchanged list', 1], ['pinning B', 0], ['renaming A', 1]]) {
  test(`Focus keeps both confirmed edits after ${before} and two late entry reads`, browserOnly, async t => {
    // B already sorts first, so pinning it doesn't change the order on refresh.
    let plan = {...NOTES[1], pinned: false};
    const page = await fixture(t, {selected: 'plan', rows: [NOTES[0], plan], focus: true});
    if (before === 'an unchanged list') assert.equal(await page.evaluate(() => mount.fetch()), false);
    if (before === 'pinning B') await changeRow(page, 'pin', {id: 'morning'});
    if (before === 'renaming A') {
      await changeRow(page, 'rename');
      plan = {...plan, title: 'Renamed', revision: 2};
    }
    const root = await saveFromPage(page, null, plan, 'Saved before switching');
    await focusWithHeldReads(page, root);
    const focused = await saveFromPage(page, null, root, 'Saved inside Focus');
    for (const index of [first, 1 - first]) {
      await releaseEntry(page, index);
      await checkOpenPage(page, '/root', focused);
    }
    await saveFromPage(page, null, focused, 'After both reads');
  });
}

for (const first of ['remote', 'entry']) {
  test(`Focus preserves the remote row and conflicts on a private draft with the ${first} read first`, browserOnly, async t => {
    const page = await fixture(t, {selected: 'plan', focus: true});
    const root = await saveFromPage(page, null, NOTES[1], 'First save');
    await focusWithHeldReads(page, root);
    const saved = await saveFromPage(page, null, root, 'Second save');
    await page.locator('#ntdoc').fill('Private draft');
    const remote = {...saved, title: 'Remote title', content: 'Remote text', revision: 4, content_hash: 'h4'};
    const readRemote = () => page.evaluate(row => {
      Object.assign(rows.find(r => r.id === row.id), row);
      return ntFetch();
    }, remote);
    if (first === 'remote') await readRemote();
    await releaseEntry(page, 0);
    await releaseEntry(page, 1);
    if (first === 'entry') await readRemote();
    assert.equal(await page.evaluate(() => ntSaveNow()), false);
    assert.deepEqual(await page.evaluate(() => posts.at(-1)), {url: '/root/notes/plan',
      body: {title: 'The plan', content: 'Private draft', statuses: {}, expected_revision: 3, expected_content_hash: 'h3'}});
    assert.equal(await page.locator('#ntdoc').innerText(), 'Private draft');
    assert.equal(await page.locator('#nttitle').inputValue(), 'The plan');
    assert.deepEqual(await page.evaluate(() => [ntSel, ntEditState.project, ntEditState.revision, ntEditState.content_hash,
      ntEditState.dirty, ntById('plan'), rows.find(r => r.id === 'plan')]), ['plan', '/root', 3, 'h3', true, remote, remote]);
  });
}

for (const {project, id, action, stale} of [
  {id: 'plan', action: 'rename'},
  {id: 'morning', action: 'rename'},
  {project: north, id: 'morning', action: 'pin'},
  {project: north, id: 'plan', action: 'rename', stale: true},
]) {
  for (const first of ['sidebar', 'creation']) {
    test(`create and ${action} ${stale ? 'newer ' : ''}${id} with the ${first} list first`, browserOnly, async t => {
      const scope = project?.slug || '/root';
      const initial = project ? projectRows(scope) : NOTES.slice(0, 2);
      initial[0] = {...initial[0], revision: 4, content_hash: scope + '-morning-4'};
      const page = await fixture(t, {selected: 'plan', scope, rows: initial});
      await slowCreate(page, project ? `/project/north/notes?limit=30&target_project_id=${north.id}` : '/root/notes?limit=30');
      await page.evaluate(() => { window.creation = {gate, pending}; });
      let base = initial.find(r => r.id === id);
      if (stale) {
        base = {...base, content: 'Unseen contribution', revision: 2, content_hash: 'north-plan-2'};
        await page.evaluate(row => { Object.assign(rows.find(r => r.id === row.id), row); return mount.fetch(); }, base);
      }
      await changeRow(page, action, {id, wait: 'refresh'});
      const fields = action === 'pin' ? {pinned: true} : {title: 'Renamed'};
      const confirmed = {...base, ...fields, revision: base.revision + 1,
        content_hash: project ? `north-${id}-${base.revision + 1}` : base.content_hash};
      assert.deepEqual(await page.evaluate(() => posts.at(-1)), project ? projectWrite(project, id, base.revision, fields) : {
        url: '/root/notes/' + id, body: {expected_revision: base.revision, expected_content_hash: base.content_hash, ...fields},
      });
      assert.deepEqual(await page.evaluate(id => ntById(id), id), confirmed);
      if (stale) {
        assert.equal(await page.locator('#ntdoc').innerText(), initial[1].content);
        assert.deepEqual(await page.evaluate(() => [ntEditState.revision, ntEditState.content_hash]), [1, 'north-plan-1']);
      }
      if (first === 'sidebar') await resume(page);
      await page.evaluate(() => { creation.gate.resolve(); return creation.pending; });
      if (first === 'creation') await resume(page);
      assert.equal(await page.locator('.ntrow.on').getAttribute('data-id'), 'made-1');
      await page.locator('.ntrttl-in').press('Escape');
      assert.deepEqual(await page.evaluate(id => ntById(id), id), confirmed);
      await page.locator(`.ntrow[data-id="${id}"] .ntrttl`).click();
      await checkOpenPage(page, scope, confirmed);
      await saveFromPage(page, project, confirmed, 'After reopening');
    });
  }
}

test('an overlapping sidebar refresh keeps a newer remote row alongside a later local save', browserOnly, async t => {
  const page = await openPlan(t);
  const [morning, plan] = projectRows('north');
  const remote = {...morning, content: 'Remote text', revision: 2, content_hash: 'north-morning-2'};
  await page.evaluate(row => Object.assign(rows[0], row), remote);
  await changeRow(page, 'rename', {wait: 'refresh'});
  const renamed = {...plan, title: 'Renamed', revision: 2, content_hash: 'north-plan-2'};
  const saved = await saveFromPage(page, north, renamed, 'Local save');
  await resume(page);
  await checkOpenPage(page, 'north', saved);
  await page.evaluate(() => mount.select('morning'));
  await checkOpenPage(page, 'north', remote);
  await saveFromPage(page, north, remote, 'Edited after reading');
});

test('an older list cannot restore a removed row or roll back a hash-only change', browserOnly, async t => {
  const page = await openPlan(t);
  await page.evaluate(() => hold(ntPageUrl('north'), () => mount.fetch()));
  await waiting(page);
  await page.locator('#ntdoc').fill('Private draft');
  await page.evaluate(() => {
    rows.splice(0, 1);
    Object.assign(rows[0], {content: 'Changed outside Journal', content_hash: 'external'});
    return mount.fetch();
  });
  await resume(page);
  await savePlan(page, north, 1, 'The plan', 'Private draft', false);
  assert.deepEqual(await page.evaluate(() => [ntNotes, ntTotal, ntNext]), [
    [{...projectRows('north')[1], content: 'Changed outside Journal', content_hash: 'external'}], 1, null]);
});

test('a denied list still clears the cache after a local save', browserOnly, async t => {
  const page = await openPlan(t);
  await changeRow(page, 'pin', {id: 'morning', wait: 'refresh'});
  await saveFromPage(page, north, projectRows('north')[1], 'Saved while waiting');
  await assert.rejects(page.evaluate(() => {
    gate.resolve({httpStatus: 403, error: 'Access denied'});
    return pending;
  }), /Access denied/);
  assert.deepEqual(await page.evaluate(() => [ntNotes, ntLoadedScope, ntTotal, ntLoadedPages, ntNext]), [[], null, null, 0, null]);
});

const pins = Array.from({length: 29}, (_, i) => note('pin' + i, 'Pinned ' + i, '2025-10-10T10:00:00Z', {pinned: true}));

// A pin moves the open page to position 31. Hold its individual reads after
// the first 30 rows land, while the cached editor still accepts keyboard saves.
async function offPageSave(t, project) {
  const scope = project?.slug || '/root';
  const [morning, plan] = project ? projectRows(scope) : NOTES;
  const page = await fixture(t, {scope, selected: 'morning', focus: !project, rows: [morning, {...plan, pinned: false}, ...pins]});
  const first = await saveFromPage(page, project, morning, 'Before the pin');
  const pinned = {...plan, pinned: true, revision: 2, content_hash: project ? 'north-plan-2' : 'plan-2'};
  await page.evaluate(row => Object.assign(rows[1], row), pinned);
  if (!project) await focusWithHeldReads(page, first);
  const url = project ? '/project/north/notes/morning?target_project_id=' + project.id : '/root/notes/morning';
  await page.evaluate(({url, scope}) => {
    hold(url);
    gate.repeat = true;
    window.lookup = gate;
    if (scope === '/root') entry.forEach(read => read.resolve());
    else openJournal('morning', scope);
  }, {url, scope});
  await page.waitForFunction(n => requests.filter(u => u === lookup.url).length === n, project ? 1 : 2);
  assert.deepEqual(await page.evaluate(() => {
    lookup.repeat = false;
    return [ntScope(), ntSel, ntEditState.revision, ntNotes.length, ntTotal, ntNext, ntLoadedPages,
      ntNotes.every((r, i) => r.id === order()[i].id)];
  }), [scope, 'morning', 2, 30, 31, '30', 1, true]);
  const content = 'Saved during lookup';
  await page.locator('#ntdoc').fill(content);
  await page.locator('#ntdoc').press('Control+s');
  const saved = {...first, content, revision: 3, content_hash: project ? 'north-morning-3' : 'h3'};
  assert.deepEqual(await page.evaluate(() => [ntEditState.revision, ntEditState.content_hash, ntEditState.dirty, rows[0]]),
    [3, saved.content_hash, false, saved]);
  return {page, scope, saved, pinned};
}
const releaseLookup = page => page.evaluate(() => lookup.resolve());

async function checkDraftConflict(page, project, saved, remote) {
  await page.locator('#ntdoc').press('Control+s');
  const fields = {title: saved.title, content: 'Private draft', statuses: {}};
  assert.deepEqual(await page.evaluate(() => posts.at(-1)), project ? projectWrite(project, 'morning', saved.revision, fields) : {
    url: '/root/notes/morning', body: {expected_revision: saved.revision, expected_content_hash: saved.content_hash, ...fields},
  });
  assert.deepEqual(await page.evaluate(() => [ntSel, document.querySelector('#ntdoc').innerText,
    document.querySelector('#nttitle').value, ntEditState.revision, ntEditState.content_hash, ntEditState.dirty,
    !!ntEditState.error, ntById('morning'), rows[0]]),
    ['morning', 'Private draft', saved.title, saved.revision, saved.content_hash, true, true, remote, remote]);
}

for (const project of [null, north]) {
  const label = project ? 'project Notes' : 'Focus';
  test(`off-page save in ${label} survives entry replies and paging`, browserOnly, async t => {
    const {page, scope, saved} = await offPageSave(t, project);
    await releaseLookup(page);
    await checkOpenPage(page, scope, saved);
    await saveFromPage(page, project, saved, 'Next edit');
    const paging = () => page.evaluate(() => [ntTotal, ntNext, ntLoadedPages, ntNotes.length,
      ntNotes.map(n => n.id).sort(), rows.map(n => n.id).sort()]);
    const [total, cursor, loaded, count, ids, all] = await paging();
    assert.deepEqual([total, cursor, loaded, count, ids], [31, '30', 1, 31, all]);
    await page.evaluate(() => ntLoadMore());
    assert.deepEqual(await paging(), [31, null, 2, 31, all, all]);
    assert.equal(await rows(page), 31);
  });

  test(`off-page save in ${label} survives a switch, a draft and a save on the other page`, browserOnly, async t => {
    const {page, scope, saved, pinned} = await offPageSave(t, project);
    await page.locator('.ntrow[data-id="plan"] .ntrttl').click();
    await page.locator('#ntdoc').fill('Plan draft');
    await page.evaluate(() => { window.planEditor = ntEditor; });
    await releaseLookup(page);
    assert.deepEqual(await page.evaluate(() => [ntEditor === planEditor, ntSel, ntEditState.dirty,
      document.querySelector('#ntdoc').innerText, ntEditState.revision, ntEditState.content_hash]),
      [true, 'plan', true, 'Plan draft', 2, pinned.content_hash]);
    await saveFromPage(page, project, pinned, 'Plan draft');
    await page.evaluate(() => ntSelect('morning'));
    await checkOpenPage(page, scope, saved);
    await saveFromPage(page, project, saved, 'After reopening');
  });

  for (const first of ['older', 'newer']) {
    test(`off-page conflict in ${label} keeps the draft and remote row when the ${first} reply lands first`, browserOnly, async t => {
      const {page, saved} = await offPageSave(t, project);
      await page.locator('#ntdoc').fill('Private draft');
      const remote = {...saved, title: 'Remote title', content: 'Remote text', revision: 4,
        content_hash: project ? 'north-morning-4' : 'h4'};
      await page.evaluate(row => {
        Object.assign(rows[0], row);
        hold(lookup.url, () => ntFetch());
      }, remote);
      await waiting(page);
      if (first === 'older') await releaseLookup(page);
      await resume(page);
      if (first === 'newer') await releaseLookup(page);
      await checkDraftConflict(page, project, saved, remote);
    });
  }
}

for (const reopen of [true, false]) {
  test(`off-page row updated by the next cursor ${reopen ? 'opens at the new version' : 'keeps a live draft on its original base'}`, browserOnly, async t => {
    const [morning, plan] = projectRows('north');
    const page = await fixture(t, {scope: 'north', selected: 'morning', rows: [morning, {...plan, pinned: true}, ...pins]});
    const saved = await saveFromPage(page, north, morning, 'Confirmed edit');
    if (!reopen) await page.locator('#ntdoc').fill('Private draft');
    const remote = {...saved, title: 'Remote title', content: 'Remote text', revision: 3, content_hash: 'north-morning-3'};
    const order = await page.evaluate(() => ntNotes.map(n => n.id));
    await page.evaluate(row => { Object.assign(rows[0], row); return ntLoadMore(); }, remote);
    assert.deepEqual(await page.evaluate(() => [requests.at(-1), ntNotes.map(n => n.id), ntSel, ntTotal, ntNext, ntLoadedPages]),
      [`/project/north/notes?limit=30&target_project_id=${north.id}&cursor=30`, order, 'morning', 31, null, 2]);
    if (!reopen) return checkDraftConflict(page, north, saved, remote);
    await page.evaluate(async () => { await mount.select('plan'); await mount.select('morning'); });
    await checkOpenPage(page, 'north', remote);
    await saveFromPage(page, north, remote, 'After paging');
  });
}

test('off-page entry cannot repaint a different editor for the same page', browserOnly, async t => {
  const {page, saved} = await offPageSave(t, north);
  await page.evaluate(async () => {
    await mount.select('plan');
    await mount.select('morning');
    window.reopened = ntEditor;
  });
  await releaseLookup(page);
  assert.equal(await page.evaluate(() => ntEditor === reopened), true);
  await saveFromPage(page, north, saved, 'Reopened editor');
});

test('off-page entry cannot populate another project after its mount is retired', browserOnly, async t => {
  const {page} = await offPageSave(t, north);
  const next = projectRows('south');
  await page.evaluate(next => { window.rows = next; openJournal('morning', 'south'); }, next);
  await page.waitForFunction(() => ntEditState?.project === 'south');
  await releaseLookup(page);
  await checkOpenPage(page, 'south', next[0]);
  await saveFromPage(page, south, next[0], 'South only');
});

test('off-page entry cannot repopulate the list after access is denied', browserOnly, async t => {
  const {page} = await offPageSave(t, north);
  await assert.rejects(page.evaluate(() => {
    hold(ntPageUrl('north'), () => mount.fetch());
    gate.resolve({httpStatus: 403, error: 'Access denied'});
    return pending;
  }), /Access denied/);
  await releaseLookup(page);
  assert.deepEqual(await page.evaluate(() => [ntNotes, ntLoadedScope, ntNext, ntTotal, ntLoadedPages]), [[], null, null, null, 0]);
});

for (const status of [404, 403]) {
  for (const first of ['success', 'failure']) {
    test(`off-page lookup respects a newer ${status} with the ${first} first and allows a fresh read`, browserOnly, async t => {
      const page = await openPlan(t);
      await page.locator('#ntdoc').fill('Plan draft');
      await page.evaluate(() => {
        rows.push({...rows[0], id: 'older', title: 'Old title'});
        const url = ntEndpoint() + '/older?target_project_id=' + ntProjectId('north');
        hold(url, () => ntEnsurePage('older'));
        window.lookup = gate;
        window.earlier = pending;
        hold(url, () => ntEnsurePage('older'));
      });
      await waiting(page);
      if (first === 'success') await releaseLookup(page);
      assert.equal(await page.evaluate(code => {
        const reply = {httpStatus: code, error: code === 404 ? 'Not found' : 'Access denied'};
        if (code === 404) gate.reject(reply);
        else gate.resolve(reply);
        return pending;
      }, status), false);
      if (first === 'failure') await releaseLookup(page);
      assert.deepEqual(await page.evaluate(async () => {
        await earlier;
        return [!!ntById('older'), ntSel, ntEditState.dirty, document.querySelector('#ntdoc').innerText];
      }), [false, 'plan', true, 'Plan draft']);
      await saveFromPage(page, north, projectRows('north')[1], 'Plan draft');
      await page.evaluate(() => { rows[2].title = 'Available again'; return mount.select('older'); });
      assert.equal(await page.locator('#nttitle').inputValue(), 'Available again');
    });
  }
}

test('off-page lookup still accepts a successful reply after a temporary network failure', browserOnly, async t => {
  const page = await openPlan(t);
  assert.deepEqual(await page.evaluate(async () => {
    rows.push({...rows[0], id: 'older'});
    const url = ntEndpoint() + '/older?target_project_id=' + ntProjectId('north');
    hold(url);
    const first = ntEnsurePage('older'), earlier = gate;
    hold(url);
    const retry = ntEnsurePage('older');
    gate.reject(new TypeError('Offline'));
    const failed = await retry;
    earlier.resolve();
    return [failed, await first, ntById('older')?.id];
  }), [false, true, 'older']);
});

async function draftOnPlan(page) {
  await page.evaluate(async () => { await mount.select('plan'); window.planEditor = ntEditor; });
  await page.locator('#ntdoc').fill('Unrelated draft');
}

async function savePlanDraft(page, plan) {
  assert.deepEqual(await page.evaluate(() => [ntEditor === planEditor, ntSel, ntEditState.id, ntEditState.project,
    ntEditState.revision, ntEditState.content_hash, ntEditState.dirty, !!ntEditState.error,
    document.querySelector('#nttitle').value, document.querySelector('#ntdoc').innerText]),
    [true, 'plan', 'plan', 'north', plan.revision, plan.content_hash, true, false, plan.title, 'Unrelated draft']);
  await saveDraft(page, north, plan, 'Unrelated draft');
}

// Pinning the plan remotely moves morning to position 31. Hold a successful
// lookup, remove morning, then hold a second lookup while the selection changes.
async function pendingMorningReads(t) {
  const [morning, initial] = projectRows('north');
  const plan = {...initial, pinned: true, revision: 2, content_hash: 'north-plan-2'};
  const page = await fixture(t, {scope: 'north', selected: 'morning', rows: [morning, initial, ...pins]});
  const url = '/project/north/notes/morning?target_project_id=' + north.id;
  await page.evaluate(({plan, url}) => {
    Object.assign(rows[1], plan);
    hold(url, () => mount.fetch());
  }, {plan, url});
  await waiting(page);
  await page.evaluate(() => {
    window.earlier = {gate, pending};
    rows.shift();
    hold(gate.url, () => mount.fetch());
  });
  await waiting(page);
  await draftOnPlan(page);
  return {page, plan, url, restored: {...morning, title: 'Available again', content: 'Authorized text',
    revision: 3, content_hash: 'north-morning-3'}};
}

for (const status of [403, 404]) {
  for (const first of ['success', 'denial']) {
    test(`Journal response ${status} after a refresh omitting morning with the ${first} first`, browserOnly, async t => {
      const {page, plan, url, restored} = await pendingMorningReads(t);
      const list = '/project/north/notes?limit=30&target_project_id=' + north.id;
      assert.deepEqual(await page.evaluate(async () => {
        await mount.fetch();
        return [requests.slice(-5), ntNotes.length, ntTotal, ntNext, !!ntById('morning'), !!ntById('plan')];
      }), [[list, url, list, url, list], 30, 30, null, false, true]);
      const cached = await page.evaluate(async ({status, first}) => {
        const success = async () => { earlier.gate.resolve(); await earlier.pending; };
        if (first === 'success') await success();
        // A missing row throws 404 in the fixture. Access denial is a returned error.
        gate.resolve(status === 403 ? {httpStatus: 403, error: 'Access denied'} : undefined);
        await pending;
        if (first === 'denial') await success();
        return !!ntById('morning');
      }, {status, first});
      await savePlanDraft(page, plan);
      const unavailable = await page.evaluate(async () => {
        gate.repeat = true;
        await mount.select('morning');
        gate.repeat = false;
        return [ntSel, !!document.querySelector('#ntdoc'), requests.filter(u => u === gate.url).length];
      });
      await page.evaluate(async row => {
        await mount.select('plan');
        rows.unshift(row);
        await mount.fetch();
        await mount.select('morning');
      }, restored);
      await checkOpenPage(page, 'north', restored);
      await saveFromPage(page, north, restored, 'After recovery');
      t.diagnostic(JSON.stringify({cached, unavailable, ...await page.evaluate(() => ({requests, posts}))}));
      assert.deepEqual([cached, unavailable], [false, [null, false, 3]]);
      assert.deepEqual(await page.evaluate(() => requests.slice(-3)), [url, list, url]);
    });
  }
}

test('Journal response keeps a newer list row despite an older lookup denial', browserOnly, async t => {
  const {page, plan, restored} = await pendingMorningReads(t);
  const confirmed = {...restored, pinned: true};
  await page.evaluate(async row => {
    rows.unshift(row);
    await mount.fetch();
    earlier.gate.resolve();
    await earlier.pending;
    gate.resolve({httpStatus: 403, error: 'Access denied'});
    await pending;
  }, confirmed);
  await savePlanDraft(page, plan);
  assert.deepEqual(await page.evaluate(() => ntById('morning')), confirmed);
  await page.evaluate(() => mount.select('morning'));
  await checkOpenPage(page, 'north', confirmed);
  await saveFromPage(page, north, confirmed, 'After confirmation');
});

const morningGroup = page => page.evaluate(() => {
  let label = document.querySelector('.ntrow[data-id="morning"]');
  while (label && !label.classList.contains('ntgroup')) label = label.previousElementSibling;
  return label?.textContent || null;
});

const rejectPin = page => page.evaluate(async () => {
  window.refuseWrite = true;
  gate.resolve();
  await pending;
  window.refuseWrite = false;
  return {row: ntById('morning'), notices};
});

for (const [action, scenario, notice] of [
  ['pin', 'visible row', 'Couldn’t pin Morning pages. Try again.'],
  ['unpin', 'visible row', 'Couldn’t unpin Morning pages. Try again.'],
  ['pin', 'refreshed title', 'Couldn’t pin <Today> & tomorrow. Try again.'],
  ['unpin', 'empty title', 'Couldn’t unpin the page. Try again.'],
  ['pin', 'filtered row'],
  ['pin', 'newer accepted pin'],
  ['pin', 'server-confirmed pin'],
]) {
  test(`Journal response to a rejected ${action} after switching pages (${scenario})`, browserOnly, async t => {
    const [initial, base] = projectRows('north', action === 'unpin');
    const plan = {...base, revision: 4, content_hash: 'north-plan-4'};
    if (scenario === 'empty title') initial.title = '';
    const page = await fixture(t, {scope: 'north', selected: 'morning', rows: [initial, plan]});
    await changeRow(page, action, {id: 'morning', wait: 'write'});
    assert.equal(await morningGroup(page), initial.pinned ? 'This month' : 'Pinned');
    await draftOnPlan(page);
    let current = initial;
    if (scenario === 'refreshed title' || scenario === 'server-confirmed pin') {
      const fields = scenario === 'refreshed title' ? {title: '<Today> & tomorrow'} : {pinned: true};
      current = {...initial, ...fields, revision: 2, content_hash: 'north-morning-2'};
      await page.evaluate(async row => { Object.assign(rows[0], row); await mount.fetch(); ntPatchSidebar(); }, current);
    } else if (scenario === 'newer accepted pin') {
      await page.evaluate(() => mount.fetch());
      await changeRow(page, 'pin', {id: 'morning'});
      current = {...initial, pinned: true, revision: 2, content_hash: 'north-morning-2'};
    } else if (scenario === 'filtered row') {
      await page.locator('#ntsearch').fill('The plan');
      await page.waitForSelector('.ntrow[data-id="morning"]', {state: 'detached'});
    }
    const result = await rejectPin(page);
    const group = await morningGroup(page);
    await savePlanDraft(page, plan);
    if (scenario === 'filtered row') {
      await page.locator('#ntsearch').fill('');
      await page.waitForSelector('.ntrow[data-id="morning"]');
    }
    await page.evaluate(() => mount.select('morning'));
    const reopened = await page.evaluate(() => ntById('morning'));
    await saveFromPage(page, north, current, 'After reopening');
    const posts = await page.evaluate(() => window.posts);
    t.diagnostic(JSON.stringify({group, notices: result.notices, posts}));
    assert.deepEqual(posts[0], projectWrite(north, 'morning', 1, {pinned: !initial.pinned}));
    assert.deepEqual(result.row, current);
    assert.deepEqual(reopened, current);
    assert.equal(group, scenario === 'filtered row' ? null : current.pinned ? 'Pinned' : 'This month');
    assert.deepEqual(result.notices, notice ? [notice] : []);
  });
}

for (const project of [north, south]) {
  test(`Journal response to a rejected pin stays silent after remounting in ${project.slug}`, browserOnly, async t => {
    const page = await openPlan(t);
    await changeRow(page, 'pin', {id: 'morning', wait: 'write'});
    const next = projectRows(project.slug, true);
    await page.evaluate(({next, scope}) => {
      mount.dispose();
      window.rows = next;
      openJournal('plan', scope);
    }, {next, scope: project.slug});
    await page.waitForFunction(scope => ntEditState?.project === scope, project.slug);
    assert.deepEqual(await rejectPin(page), {row: next[0], notices: []});
    assert.equal(await morningGroup(page), 'Pinned');
    await saveFromPage(page, project, next[1], 'After remount');
  });
}

test('Journal response to a rejected pin leaves a newer pending toggle alone', browserOnly, async t => {
  const [morning, plan] = projectRows('north');
  const page = await fixture(t, {scope: 'north', selected: 'morning', rows: [morning, plan]});
  await changeRow(page, 'pin', {id: 'morning', wait: 'write'});
  await draftOnPlan(page);
  await page.evaluate(() => { window.earlier = {gate, pending}; });
  await changeRow(page, 'unpin', {id: 'morning', wait: 'write'});
  assert.deepEqual(await page.evaluate(async () => {
    earlier.gate.reject(new TypeError('Offline'));
    await earlier.pending;
    return [ntById('morning').pinned, notices];
  }), [false, []]);
  await resume(page);
  await savePlanDraft(page, plan);
  await page.evaluate(() => mount.select('morning'));
  await saveFromPage(page, north, {...morning, revision: 2, content_hash: 'north-morning-2'}, 'After unpin');
});

test('Journal response to a rejected pin on the open page names it and leaves the saved text alone', browserOnly, async t => {
  const page = await openPlan(t);
  await changeRow(page, 'pin', {wait: 'write'});
  await rejectPin(page);
  assert.deepEqual(await page.evaluate(() => [ntById('plan').pinned, notices, !!ntEditState.error]),
    [false, ['Couldn’t pin The plan. Try again.'], false]);
});

// Invoke the action offered by the row menu. Each held write has its own reply.
async function toggleMorning(page, wait = false) {
  await page.locator('.ntrow[data-id="morning"] .ntrttl').click({button: 'right'});
  return page.evaluate(async wait => {
    const {label, onClick} = window.menu.find(item => ['Pin', 'Unpin'].includes(item.label));
    window.menu = null;
    if (wait) {
      hold('/project/north/notes/morning', onClick);
      window.toggles ??= {};
      window.toggles[label] = {gate, pending};
    } else await onClick();
    return label;
  }, wait);
}

for (const [first, last] of [['Pin', 'Unpin'], ['Unpin', 'Pin']]) {
  for (const order of [[first, last], [last, first]]) for (const acceptPin of [false, true]) {
    test(`Journal toggle ${first} then ${last}, ${order[0]} replies first, ${acceptPin ? 'pin accepted' : 'both rejected'}`, browserOnly, async t => {
      const [initial, base] = projectRows('north', first === 'Unpin');
      const plan = {...base, revision: 4, content_hash: 'north-plan-4'};
      const page = await fixture(t, {scope: 'north', selected: 'morning', rows: [initial, plan]});
      const group = pinned => pinned ? 'Pinned' : 'This month';
      for (const action of [first, last]) {
        assert.equal(await toggleMorning(page, true), action);
        assert.equal(await morningGroup(page), group(action === 'Pin'));
      }
      await draftOnPlan(page);
      const replies = [];
      for (const action of order) {
        const result = await page.evaluate(async ({action, acceptPin}) => {
          const {gate, pending} = toggles[action];
          window.refuseWrite = !(acceptPin && action === 'Pin');
          gate.resolve();
          await pending;
          window.refuseWrite = false;
          return {row: ntById('morning'), stored: rows[0], notices};
        }, {action, acceptPin});
        replies.push({action, group: await morningGroup(page), ...result});
      }
      await savePlanDraft(page, plan);
      const afterSave = await morningGroup(page);
      const next = await toggleMorning(page);
      const result = await page.evaluate(() => ({posts, stored: rows[0], row: ntById('morning')}));
      t.diagnostic(JSON.stringify({replies, afterSave, next, ...result}));

      if (order[0] === first) {
        assert.equal(replies[0].group, group(last === 'Pin'), 'keep the later intent while pending');
        assert.deepEqual(replies[0].notices, []);
      }
      const confirmed = acceptPin ? {...initial, pinned: true, revision: 2, content_hash: 'north-morning-2'} : initial;
      const notice = `Couldn’t ${last.toLowerCase()} Morning pages. Try again.`;
      assert.deepEqual(replies[1].notices, acceptPin && last === 'Pin' ? [] : [notice]);
      assert.deepEqual([replies[1].row, replies[1].stored], [confirmed, confirmed]);
      assert.deepEqual([replies[1].group, afterSave, next],
        [group(confirmed.pinned), group(confirmed.pinned), confirmed.pinned ? 'Unpin' : 'Pin']);
      assert.deepEqual(result.posts, [
        projectWrite(north, 'morning', 1, {pinned: !initial.pinned}),
        projectWrite(north, 'morning', 1, {pinned: initial.pinned}),
        projectWrite(north, 'plan', 4, {title: plan.title, content: 'Unrelated draft', statuses: {}}),
        projectWrite(north, 'morning', confirmed.revision, {pinned: !confirmed.pinned}),
      ]);
      assert.deepEqual(result.row, result.stored);
      assert.equal(result.stored.pinned, !confirmed.pinned);
    });
  }
}
