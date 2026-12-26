'use strict';
// The open card on the Learning page (js/learning.js). node --test tests/learning-card.test.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const NOTICE = 'Your approval could not be completed. This learning is still open. Please approve or reject it again.';
const context = vm.createContext({COLORS: {}, AICONS: {}, esc: value => String(value ?? '')});
vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'js', 'learning.js'), 'utf8'), context);
const card = over => context.lnCardHtml({id: 'l1', bucket: 'context', tag: 'rule', scope: 'global', origin_scope: 'global',
  state: 'open', text: 'A rule', ...over}, []);

test('an open learning says when its approval could not be completed, and both decisions stay', () => {
  const failed = card({intake_failed: {state: 'conflicted', at: '2026-12-14T00:00:00.000000Z'}});
  assert.ok(failed.includes(NOTICE));
  assert.ok(failed.indexOf(NOTICE) < failed.indexOf('data-act="reject"'));
  assert.ok(failed.includes('data-act="approve"'));
  const ordinary = card();
  assert.ok(!ordinary.includes(NOTICE));
  assert.ok(ordinary.includes('data-act="reject"') && ordinary.includes('data-act="approve"'));
});

let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const skip = !(chromium && fs.existsSync(executable)) && 'Local Playwright Chromium is unavailable';

test('a note goes on being typed when the decision on another card is saved', {skip}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await browser.newPage();
    const errors = []; page.on('pageerror', error => errors.push(String(error)));
    await page.setContent('<main id="ctxview"></main>');
    await page.evaluate(() => {
      window.$ = selector => document.querySelector(selector);
      window.esc = value => String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
      window.state = {scope: 'project', project: 'demo', ctx: '_learning'};
      window.COLORS = {}; window.AICONS = {}; window.ls = () => null; window.toast = window.notify = () => {}; window.newRequestId = () => 'key';
      const items = ['one', 'two'].map(id => ({id, text: id, tag: 'fact', bucket: 'context', scope: 'project', origin_scope: 'project'}));
      window.api = async () => ({items});
      window.post = (url, body) => new Promise(resolve => { window.finish = () => resolve({item: {id: 'one', state: body.state, decision: {state: body.state}}}); });
    });
    await page.addScriptTag({path: path.join(__dirname, '../js/learning.js')});
    await page.evaluate(() => openLearning());
    await page.click('.lncard[data-id="one"] [data-act="approve"]');
    await page.click('.lncard[data-id="two"] .mkt');
    await page.keyboard.type('Not for ');
    await page.waitForFunction(() => window.finish);
    await page.evaluate(() => finish());
    await page.locator('.lndone .lncard[data-id="one"]').waitFor();
    await page.keyboard.type('this project');
    assert.equal(await page.locator('.lncard[data-id="two"] .lnnote').inputValue(), 'Not for this project');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
