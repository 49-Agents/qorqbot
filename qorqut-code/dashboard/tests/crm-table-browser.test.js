'use strict';
// Real-browser checks of what an owner typed in a CRM Table (js/tables-crm.js) and in its team discussion (js/crm.js).
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const skip = !(chromium && fs.existsSync(executable)) && 'Local Playwright Chromium is unavailable';
const root = path.join(__dirname, '..');

async function open(browser) {
  const page = await browser.newPage();
  const errors = []; page.on('pageerror', error => errors.push(String(error)));
  await page.setContent('<main id="host"></main>');
  await page.evaluate(() => {
    window.esc = value => String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    window.state = {session: {is_owner: false}, projects: []};
    window.newRequestId = (() => { let n = 0; return () => `key-${++n}`; })();
    window.coreData = answer => answer;
    window.uiFailure = error => error.message;
    window.accessLost = window.sourceGone = () => false;
    window.searchField = () => '<input type="search" data-crm-query>';
    window.taskShowsState = () => false; window.taskTypeIcon = () => ''; window.SVG_X = '';
    window.dataValue = value => value == null ? '' : String(value);
    window.dataParseCell = value => value;
    window.renderSafeLinks = window.sjDateTime = value => esc(value);
  });
  for (const file of ['feedback', 'crm', 'tables-crm']) await page.addScriptTag({path: path.join(root, 'js', file + '.js')});
  return {page, errors};
}

test('an edit that was saved stays on screen when the next one in the same Save fails', {skip}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await open(browser);
    await page.evaluate(() => {
      const table = {id: 't1', title: 'Leads', revision: 1, row_count: 2, columns: [{id: 'note', name: 'Note', type: 'text'}]};
      const stored = {e1: 'old one', e2: 'old two'};
      window.post = async (url, args) => {
        if (url.endsWith('/crm_entries_list')) return {table_revision: table.revision, next_cursor: null, items: Object.keys(stored).map(id =>
          ({id, record: {title: id}, record_ref: {id}, cells: {note: stored[id]}, local_cells: {note: stored[id]}}))};
        if (url.endsWith('/tables_get')) return {table: {...table}};
        if (args.entry_id === 'e2') throw new Error('The server is busy.');
        stored[args.entry_id] = args.changes.cells.note; table.revision += 1;
        return {table: {...table}};
      };
      window.mount = crmTableMount(document.querySelector('#host'), {project: null, table: {...table}, draftKey: 'k', drafts: new Map(), isActive: () => true});
    });
    const cell = id => page.locator(`tr[data-entry-id="${id}"] [data-column="note"]`);
    for (const id of ['e1', 'e2']) { await cell(id).locator('button').click(); await cell(id).locator('textarea').fill('new ' + id); }
    await page.click('[data-crm-save]');
    await page.locator('[data-crm-error]', {hasText: 'The server is busy.'}).waitFor();
    assert.equal(await cell('e1').textContent(), 'new e1');
    assert.equal(await cell('e2').locator('textarea').inputValue(), 'new e2');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a team message sent as the discussion closes is not left as a draft', {skip}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await open(browser);
    await page.evaluate(() => {
      window.post = async (url, args) => {
        if (!url.endsWith('/tables_comment')) return {messages: [], next_cursor: null};
        window.posted = args.text;
        await new Promise(resolve => { window.release = resolve; });
        return {};
      };
      window.mountThread = () => { window.thread = crmThreadMount(document.querySelector('#host'), {project: null, table: {id: 't1', columns: []}}); };
      mountThread();
    });
    await page.locator('#host textarea').fill('Called them today');
    await page.click('#host button[type=submit]');
    await page.waitForFunction(() => window.release);
    await page.evaluate(async () => { thread.dispose(); release(); await new Promise(done => setTimeout(done, 20)); mountThread(); });
    assert.equal(await page.evaluate(() => window.posted), 'Called them today');
    assert.equal(await page.locator('#host textarea').inputValue(), '');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
