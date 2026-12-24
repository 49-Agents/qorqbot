'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../js/signoffs.js'), 'utf8');
const escape = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

function renderer() {
  const common = source.slice(source.indexOf('function sgFrozenFields('), source.indexOf('// Short recipient text'));
  const start = source.indexOf("registerSignoffRenderer('skill_rule_set'");
  const context = {window: {}, esc: escape, sgEqual: Object.is, sgTextBlock: escape};
  vm.createContext(context);
  vm.runInContext(`${common}\n${source.slice(start, source.indexOf('\n});', start) + 4)}`, context);
  return context.window.signoffMessageRenderer('skill_rule_set');
}
const card = (before, after, lines) => renderer().preview({changes: [{kind: 'text', resource: {resource_type: 'skill_rule', label: 'Calendar'},
  before, after, diff: ['--- a', '+++ a', '@@ -1 +1 @@', ...lines].join('\n')}]}, ['Applies from the next message.']);

test('a rule change marks its added and removed lines and keeps the others', () => {
  const {ok, html} = card('Keep <b>.\nOne line.\n', 'Keep <b>.\nTwo lines.\n', [' Keep <b>.', '-One line.', '+Two lines.']);
  assert.equal(ok, true);
  assert.match(html, /<div class="sg-diff-line"><span class="sg-diff-mark"><\/span><span>Keep &lt;b&gt;\.<\/span>/);
  assert.match(html, /sg-diff-line del.*One line\./);
  assert.match(html, /sg-diff-line add.*Two lines\./);
  assert.match(html, /Applies from the next message\./);
  assert.equal(card('', 'New.\n', ['+New.']).ok, true);
  assert.equal(card('Old.\n', '', ['-Old.']).ok, true);
});

test('a card whose marked lines are not the exact text cannot be approved', () => {
  assert.equal(card('Old.\n', 'New.\nHidden.\n', ['-Old.', '+New.']).ok, false);
  assert.equal(card('Old.\n', 'New.\n', []).ok, false);
});
