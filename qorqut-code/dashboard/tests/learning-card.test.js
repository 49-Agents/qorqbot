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
