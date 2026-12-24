'use strict';
// The Overseer's delta proposals show where each change lands: core, a plugin or an extension, with its id.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const vm = require('node:vm');

function tag() {
  const source = fs.readFileSync(path.join(__dirname, '..', 'js', 'overseer.js'), 'utf8');
  const body = source.slice(source.indexOf('  const targetText = '), source.indexOf('  // The owner\'s check of a rule an agent filed'));
  const context = {e: s => String(s ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]))};
  vm.createContext(context);
  vm.runInContext(`(()=>{${body}\nthis.api={targetText,targetHtml};})()`, context);
  return context.api;
}

test('a delta proposal shows its target as a small tag: the kind, and the id of a plugin or extension', () => {
  const {targetText, targetHtml} = tag();
  for (const [row, text] of [[{target_kind: 'core', target_name: null}, 'core'],
                             [{target_kind: 'plugin', target_name: 'email-management'}, 'plugin · email-management'],
                             [{target_kind: 'extension', target_name: 'whatsapp'}, 'extension · whatsapp']]) {
    assert.equal(targetText(row), text);
    assert.equal(targetHtml(row), `<span class="overseer-target" data-target-kind="${row.target_kind}">${text}</span>`);
  }
});

test('a proposal filed before targets existed shows no tag, and a name is escaped', () => {
  const {targetText, targetHtml} = tag();
  for (const row of [{target_kind: null, target_name: null}, {}]) {
    assert.equal(targetText(row), '');
    assert.equal(targetHtml(row), '');
  }
  assert.match(targetHtml({target_kind: 'plugin', target_name: '<b>x</b>'}), /plugin · &lt;b&gt;x&lt;\/b&gt;/);
  assert.doesNotMatch(targetHtml({target_kind: 'plugin', target_name: '<b>x</b>'}), /<b>/);
});
