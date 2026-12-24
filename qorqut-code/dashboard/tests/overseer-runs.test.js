'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('finished skipped runs show the reason safely', () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'js', 'overseer.js'), 'utf8');
  const line = source.slice(source.indexOf('      const line = r =>'), source.indexOf('\n      const schedule', source.indexOf('      const line = r =>')));
  const context = {RUN_STATES: {done: 'finished'}, when: x => x, e: s => String(s).replace(/</g, '&lt;')};
  vm.createContext(context);
  vm.runInContext(`${line}\nthis.line = line;`, context);
  assert.match(context.line({workflow: 'experience extraction', state: 'done', scheduled_for: 'today', result: {skipped: 'no open flares'}}), /finished.*\nskipped: no open flares/);
  assert.match(context.line({workflow: 'x', state: 'done', scheduled_for: 'today', result: {skipped: '<unsafe>'}}), /skipped: &lt;unsafe>/);
});
