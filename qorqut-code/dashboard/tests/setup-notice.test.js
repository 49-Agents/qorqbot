const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const read = file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8');

test('the notice stands above the welcome tour and the first-run screens, which leave it usable', () => {
  const layer = (file, selector) => Number(new RegExp(`\\${selector} \\{[^}]*z-index: ?(\\d+)`).exec(read(file))[1]);
  const notices = layer('css/connectors.css', '.setup-notices');
  for (const [file, selector] of [['css/onboarding.css', '.onboarding'], ['css/account-gate.css', '.account-gate'],
    ['css/agent-clients.css', '.ac-gate']])
    assert.ok(notices > layer(file, selector), selector);
  for (const file of ['js/account-gate.js', 'js/agent-clients.js'])
    assert.match(read(file), /el\.className !== 'setup-notices'/, file);
});
