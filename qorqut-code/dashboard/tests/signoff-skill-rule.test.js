'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) {}
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const source = fs.readFileSync(path.join(__dirname, '../js/signoffs.js'), 'utf8');
const escape = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

function renderer(operation = 'preference_set') {
  const common = source.slice(source.indexOf('function sgFrozenFields('), source.indexOf('// Short recipient text'));
  const start = source.indexOf('// Apply every hunk');
  const context = {window: {}, esc: escape, sgEqual: Object.is, sgTextBlock: escape};
  vm.createContext(context);
  vm.runInContext(`${common}\n${source.slice(start, source.indexOf('// A proposal may name', start))}`, context);
  return context.window.signoffMessageRenderer(operation);
}
function card(before, after, hunks, target = 'calendar', operation = 'preference_set') {
  const resource_type = operation === 'skill_rule_set' ? 'skill_rule' : 'preference';
  return renderer(operation).preview({changes: [{kind: 'text', resource: {resource_type, label:'Calendar', resource_id: JSON.stringify([target, null])},
    before, after, diff: ['--- a', '+++ a', ...hunks].join('\n')}]}, ['Applies from the next message.']);
}
const edit = ['@@ -1,2 +1,2 @@', ' Keep <b>.', '-One line.', '+Two lines.'];

test('preference and historical rule cards mark the complete skill text', () => {
  for (const operation of ['preference_set', 'skill_rule_set']) {
    const {ok, html} = card('Keep <b>.\nOne line.\n', 'Keep <b>.\nTwo lines.\n', edit, 'calendar', operation);
    assert.equal(ok, true);
    assert.match(html, /Keep &lt;b&gt;/);
    assert.match(html, /sg-diff-line del.*One line\./);
    assert.match(html, /sg-diff-line add.*Two lines\./);
    assert.match(html, /Applies from the next message\./);
  }
  assert.equal(card('', 'New.\n', ['@@ -0,0 +1 @@', '+New.']).ok, true);
  assert.equal(card('Old.\n', '', ['@@ -1 +0,0 @@', '-Old.']).ok, true);
});

test('separate hunks preserve unchanged text and reject missing or forged changes', () => {
  const before = 'one\ntwo\nthree\nfour\nfive\nsix\nseven\n';
  const after = 'ONE\ntwo\nthree\nfour\nfive\nsix\nSEVEN\n';
  const hunks = ['@@ -1,2 +1,2 @@', '-one', '+ONE', ' two', '@@ -6,2 +6,2 @@', ' six', '-seven', '+SEVEN'];
  const result = card(before, after, hunks, 'all');
  assert.equal(result.ok, true);
  assert.match(result.html, /Preferences for all agents/);
  assert.match(result.html, /…/);
  assert.equal(card(before, after.replace('four', 'hidden'), hunks, 'all').ok, false);
  assert.equal(card(before, after, hunks.slice(0, -1), 'all').ok, false);
  assert.equal(card(before, after, hunks.map(line => line === ' six' ? ' wrong' : line), 'all').ok, false);
  assert.equal(card(before, after, ['@@ -99 +99 @@', '-one', '+ONE'], 'all').ok, false);
});

test('preference cards render in Chrome at desktop and phone widths', {skip: !available && 'Chrome unavailable'}, async () => {
  const browser = await chromium.launch({headless:true, executablePath:executable});
  try {
    const longBefore = Array.from({length:40}, (_, i) => `Preference line ${i + 1}`).join('\n') + '\n';
    const longAfter = longBefore.replace('Preference line 1\n', 'Updated first preference\n').replace('Preference line 40\n', 'Updated last preference\n');
    const cases = {
      new: card('', 'New preference.\n', ['@@ -0,0 +1 @@', '+New preference.']),
      edit: card('Keep <b>.\nOne line.\n', 'Keep <b>.\nTwo lines.\n', edit),
      remove: card('Old preference.\n', '', ['@@ -1 +0,0 @@', '-Old preference.']),
      all: card(longBefore, longAfter, ['@@ -1,3 +1,3 @@', '-Preference line 1', '+Updated first preference', ' Preference line 2', ' Preference line 3',
        '@@ -38,3 +38,3 @@', ' Preference line 38', ' Preference line 39', '-Preference line 40', '+Updated last preference'], 'all'),
    };
    for (const width of [1200, 390]) {
      const page = await browser.newPage({viewport:{width, height:800}});
      await page.setContent('<main></main>');
      for (const css of ['app.css', 'css/signoffs.css', 'css/theme-light.css']) await page.addStyleTag({path:path.join(__dirname, '..', css)});
      for (const [name, result] of Object.entries(cases)) {
        assert.equal(result.ok, true);
        await page.locator('main').evaluate((el, html) => { el.innerHTML = html; }, result.html);
        assert.equal(await page.locator('.sg-diff').count(), 1);
        if (process.env.PREFERENCES_SHOTS) await page.screenshot({path:path.join(process.env.PREFERENCES_SHOTS, `preference-${name}-${width}.png`)});
      }
      await page.close();
    }
  } finally { await browser.close(); }
});
