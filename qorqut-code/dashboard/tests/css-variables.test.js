'use strict';
// node --test qorqut-code/dashboard/tests/css-variables.test.js
// A style that uses a colour or size nobody defines is silently dropped by the browser: a missing border, a missing background.
const {test} = require('node:test'), assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path');
const root = path.join(__dirname, '..');
const files = ['app.css', ...fs.readdirSync(path.join(root, 'css')).filter(name => name.endsWith('.css') && name !== 'xterm.css').map(name => `css/${name}`)];
const scripts = ['index.html', ...fs.readdirSync(path.join(root, 'js')).filter(name => name.endsWith('.js') && name !== 'xterm.js').map(name => `js/${name}`)];
const read = name => fs.readFileSync(path.join(root, name), 'utf8');
test('every custom property used without a fallback is defined somewhere', () => {
  const defined = new Set();
  for (const name of [...files, ...scripts]) for (const [, styled, scripted] of read(name).matchAll(/(--[a-z0-9-]+)\s*:|['"`](--[a-z0-9-]+)['"`]/gi)) defined.add(styled || scripted);
  const missing = [];
  for (const name of files) for (const [, property] of read(name).replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/var\(\s*(--[a-z0-9-]+)\s*\)/gi)) if (!defined.has(property)) missing.push(`${name}: ${property}`);
  assert.deepEqual([...new Set(missing)], []);
});
