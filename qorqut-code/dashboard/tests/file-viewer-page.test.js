'use strict';
// node --test qorqut-code/dashboard/tests/file-viewer-page.test.js
// An HTML file runs as a real page in a sandboxed frame loaded from the server's page route; without that URL the inert copy stays.
const {test} = require('node:test'), assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../js/file-viewer.js'), 'utf8');
const start = source.indexOf('function frameNode(payload) {'), end = source.indexOf('// ------------------------------------------------------------ History');
const frame = (meta, payload) => {
  const context = {state: {meta}, h: (tag, attrs) => ({tag, attrs: {...attrs}, setAttribute(name, value) { this.attrs[name] = value; }})};
  vm.createContext(context);
  vm.runInContext(source.slice(start, end) + '\nthis.frameNode = frameNode;', context);
  return context.frameNode(payload);
};

test('an HTML file loads from the page route in a sandbox with scripts but no same origin and no top navigation', () => {
  const node = frame({urls: {page: '/api/root/files/page?path=a.html'}}, {frame_prefix: '<!doctype html>', text: '<p>x</p>'});
  assert.equal(node.attrs.src, '/api/root/files/page?path=a.html');
  assert.equal(node.attrs.srcdoc, undefined);
  const flags = node.attrs.sandbox.split(' ');
  assert.ok(flags.includes('allow-scripts'));
  for (const never of ['allow-same-origin', 'allow-top-navigation', 'allow-top-navigation-by-user-activation', 'allow-downloads']) assert.ok(!flags.includes(never), never);
});

test('without a page URL the inert copy is shown: no sandbox flags and the local images embedded', () => {
  const node = frame({urls: {}}, {frame_prefix: '<meta csp>', rendered: '<p>embedded</p>', text: '<p>x</p>'});
  assert.equal(node.attrs.sandbox, '');
  assert.equal(node.attrs.srcdoc, '<meta csp><p>embedded</p>');
  assert.equal(node.attrs.src, undefined);
});
