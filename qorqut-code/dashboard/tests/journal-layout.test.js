'use strict';
// PLAYWRIGHT_MODULE=/path/to/playwright node --test tests/journal-layout.test.js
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
const NOTES = [
  note('morning', 'Morning pages', '2026-11-20T09:00:00Z'),
  note('plan', 'The plan', '2026-11-01T10:00:00Z', {pinned: true}),
  note('long', 'A very long page title that will not fit on one line of the narrow page list at all', '2026-11-12T10:00:00Z'),
  note('october', 'October notes', '2026-10-05T10:00:00Z'),
  note('old', 'Last winter', '2025-12-03T10:00:00Z'),
];

async function fixture(t, selected = 'morning') {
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
    const stored = new Map(), posts = [];
    window.rows = ${JSON.stringify(NOTES)};
    const ls = (k,v) => v === undefined ? stored.get(k) : stored.set(k,v);
    const api = async () => ({items: structuredClone(window.rows), next_cursor: null, total: window.rows.length});
    const post = async (url, body) => {
      posts.push({url, body});
      const made = {id:'new-page', title:body.title, content:'', revision:1, content_hash:'n', date:'2026-11-20',
        createdAt:'2026-11-20T12:00:00Z', updatedAt:'2026-11-20T12:00:00Z', pinned:false, statuses:{}, filerSubmissions:[]};
      window.rows = [made, ...window.rows];
      return made;
    };
    const toast = () => {}, onChange = () => {}, modal = () => {}, ctxMenu = () => {};
    const T_DAY=86400000, SJ_ZONE='UTC', tToday=()=>Date.parse('2026-11-20');
    const sjToday=()=> '2026-11-20', sjDate=s=>s.slice(0,10);
    const esc = s => String(s ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
    const ICO_PLUS='<svg viewBox="0 0 24 24"></svg>', ICO_UPLOAD='', ICO_PIN='', ICO_PENCIL='', SVG_TINBOX='', aicon=()=>'', agentGlyph=()=>'';
    const srcActive=()=>false, srcFilingLine=()=>'', workRelatedChips=()=>{}, newRequestId=()=>'r';
    window.posts = posts;
    window.openJournal = sel => { if (sel) ls('nt:/root', sel); window.mount=journalMount(document.querySelector('#host'),{scope:'/root'}); };
  `});
  for (const file of ['js/writing.js', 'js/status-ball.js', 'js/lines-editor.js', 'js/notes.js']) await page.addScriptTag({path: path.join(dashboard, file)});
  await page.evaluate(sel => openJournal(sel), selected);
  await page.waitForSelector('#ntdoc');
  return page;
}

test('page list rows are one line with a short date, grouped Pinned / This month / by month', browserOnly, async t => {
  const page = await fixture(t);
  const list = await page.evaluate(() => [...document.querySelectorAll('#ntlist > *')].map(el =>
    el.classList.contains('ntgroup') ? `# ${el.textContent}` : `${el.querySelector('.ntrttl').textContent} | ${el.querySelector('.ntrtime').textContent}`));
  assert.deepEqual(list, [
    '# Pinned', 'The plan | Nov 1',
    '# This month', 'Morning pages | 3h', 'A very long page title that will not fit on one line of the narrow page list at all | Nov 12',
    '# October', 'October notes | Oct 5',
    '# December 2025', 'Last winter | Dec 3',
  ]);
  // no preview line, no per-row pin icon, no left selection bar
  assert.equal(await page.locator('.ntr2, .ntrow .ntpt, .ntind').count(), 0);
  const rows = await page.locator('.ntrow').evaluateAll(els => els.map(el => el.getBoundingClientRect().height));
  rows.forEach(h => assert.ok(h >= 28 && h <= 36, `row height ${h}`));
  const long = await page.locator('.ntrow[data-id="long"] .ntrttl').evaluate(el => ({overflow: getComputedStyle(el).textOverflow, cut: el.scrollWidth > el.clientWidth}));
  assert.deepEqual(long, {overflow: 'ellipsis', cut: true});
  const on = await page.locator('.ntrow.on').evaluate(el => getComputedStyle(el).backgroundColor);
  assert.notEqual(on, 'rgba(0, 0, 0, 0)');
  // search still filters
  await page.locator('#ntsearch').fill('october');
  await page.waitForFunction(() => document.querySelectorAll('.ntrow').length === 1);
  assert.equal(await page.locator('.ntrow .ntrttl').innerText(), 'October notes');
});

test('the square + beside search creates a page through the same create path', browserOnly, async t => {
  const page = await fixture(t);
  const plus = page.getByRole('button', {name: 'New page', exact: true});
  assert.equal(await plus.getAttribute('title'), 'New page');
  assert.equal(await page.locator('.ntsidectrl').evaluate(el => [...el.children].map(c => c.id).join(',')), 'ntsearch,ntnew2');
  const box = await plus.boundingBox(), search = await page.locator('#ntsearch').boundingBox();
  // the design: a little wider than the old square, as tall as the search field it sits beside
  assert.equal(box.width, 44);
  assert.ok(Math.abs(box.height - search.height) < 0.5, `plus ${box.height} vs search ${search.height}`);
  assert.ok(search.width > box.width * 3, 'search fills the rest of the row');
  assert.equal(await page.locator('.ntsidectrl .btn').count(), 0);
  await plus.click();
  await page.waitForSelector('.ntrow.on[data-id="new-page"]');
  assert.deepEqual(await page.evaluate(() => posts.map(p => [p.url, p.body.title])), [['/root/notes', 'Daily']]);
});

test('the page is the plain lines body with only the navigation toggle above it', browserOnly, async t => {
  const page = await fixture(t, 'plan');
  const column = await page.evaluate(() => {
    const inner = document.querySelector('.ntedinner'), editor = document.querySelector('#nteditor');
    const a = inner.getBoundingClientRect(), b = editor.getBoundingClientRect(), cs = getComputedStyle(inner);
    return {max: cs.maxWidth, margin: `${cs.marginLeft} ${cs.marginRight}`, left: a.left - b.left, right: b.right - a.right,
      font: getComputedStyle(document.querySelector('#ntdoc')).fontSize,
      lineHeight: getComputedStyle(document.querySelector('#ntdoc')).lineHeight};
  });
  assert.equal(column.max, 'none');
  assert.equal(column.margin, '0px 0px');
  assert.ok(column.left < 20 && column.right < 20, `fills the width, not a centred column ${column.left} / ${column.right}`);
  // the old Focus notes metrics, not the 16px page text
  assert.equal(column.font, '14.5px');
  assert.equal(column.lineHeight, '25.375px');
  // the header keeps only the navigation toggle; the title, its controls, meta line, rule and key hint are hidden
  for (const selector of ['.nttitlein', '.ntedctrls', '.ntmeta', '.nthr', '.nteditorhint']) {
    assert.equal(await page.locator(selector).isVisible(), false, selector);
  }
  assert.equal(await page.locator('#ntnavtoggle').isVisible(), true);
  assert.equal(await page.locator('#ntnavtoggle').evaluate(el => el.closest('.ntedhead').firstElementChild === el), true);
});
