'use strict';
// Real-browser check of a Table's row search (js/tables.js): the panel is drawn again with the rows found, under the typing.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const skip = !(chromium && fs.existsSync(executable)) && 'Local Playwright Chromium is unavailable';
const root = path.join(__dirname, '..');

test('typing goes on where it was after the rows found are drawn', {skip}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await browser.newPage();
    const errors = []; page.on('pageerror', error => errors.push(String(error)));
    await page.setContent('<main id="content"></main>');
    await page.evaluate(() => {
      window.esc = value => String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
      window.state = {scope: 'global', globalTab: 'tables', projects: []};
      window.NAV_SETTINGS_ICON = window.SVG_TPLUS = window.SVG_X = ''; window.aicon = () => ''; window.crmIsCrm = () => false;
      window.agentWorkspaceReportParent = () => {}; window._crmMount = null;
      window.coreData = answer => answer; window.queries = [];
      const table = {id: 't1', title: 'Invoices', revision: 1, row_count: 1, archived: false, append_only: false,
        columns: [{id: 'name', name: 'Name', type: 'text'}]};
      window.post = async (url, args) => {
        if (url.endsWith('/tables_get')) return {table};
        if (url.endsWith('/tables_rows_list')) { window.queries.push(args.query || ''); return {items: [{id: 'r1', position: 0, cells: {name: 'Invoice'}}], table_revision: 1, next_cursor: null}; }
        return {items: [table], next_cursor: null};
      };
    });
    for (const file of ['feedback', 'tables']) await page.addScriptTag({path: path.join(root, 'js', file + '.js')});
    await page.evaluate(async () => { await renderTables(document.querySelector('#content')); await dataOpenTable('t1'); });
    await page.locator('#data-row-query').click();
    await page.keyboard.type('inv');
    await page.waitForFunction(() => window.queries.at(-1) === 'inv');
    await page.waitForTimeout(50);
    await page.keyboard.type('oice');
    assert.equal(await page.locator('#data-row-query').inputValue(), 'invoice');
    await page.waitForFunction(() => window.queries.at(-1) === 'invoice');
    // A caret put back into the middle of the text stays there too.
    await page.waitForTimeout(50);
    for (let i = 0; i < 4; i++) await page.keyboard.press('ArrowLeft');
    await page.keyboard.type('-');
    await page.waitForFunction(() => window.queries.at(-1) === 'inv-oice');
    await page.waitForTimeout(50);
    await page.keyboard.type('x');
    assert.equal(await page.locator('#data-row-query').inputValue(), 'inv-xoice');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
