'use strict';
// node --test dashboard/tests/*.test.js
const assert = require('node:assert/strict');
const { test } = require('node:test');

global.esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
const savedSignIns = require('../js/saved-sign-ins.js');

test('the site is the host of what the owner typed or pasted, as the server saves it', () => {
  for (const [given, site] of [['google.com', 'google.com'], ['Google.COM', 'google.com'], [' https://accounts.google.com/signin?x=1 ', 'accounts.google.com'],
    ['www.example.com:8443/login', 'example.com'], ['the-internet.herokuapp.com/login', 'the-internet.herokuapp.com'], ['http://example.org', 'example.org']]) {
    assert.equal(savedSignIns.siteOf(given), site, given);
  }
  for (const given of ['', '   ', 'localhost', 'com', 'ftp://example.com', 'javascript:alert(1)', 'user:pw@example.com', 'exa_mple.com', '-bad.com', null, undefined])
    assert.equal(savedSignIns.siteOf(given), '', String(given));
});

test('a new sign-in needs every field; an edit may leave the password empty to keep it', () => {
  const full = {site: 'google.com', username: 'ada@example.com', password: 'secret'};
  assert.deepEqual(savedSignIns.check(full), {});
  assert.deepEqual(Object.keys(savedSignIns.check({...full, password: ''})), ['password']);
  assert.deepEqual(savedSignIns.check({...full, password: ''}, true), {});
  assert.deepEqual(Object.keys(savedSignIns.check({site: 'nope', username: ' ', password: 'a\nb'})).sort(), ['password', 'site', 'username']);
  assert.deepEqual(Object.keys(savedSignIns.check({...full, password: 'x'.repeat(1025)})), ['password']);
  assert.deepEqual(Object.keys(savedSignIns.check({...full, username: 'a'.repeat(321)})), ['username']);
});

test('the list shows each site and username, escaped, and nothing else from the entry', () => {
  const html = savedSignIns.listHtml({sign_ins: [{id: 'a'.repeat(32), site: 'google.com', username: '<ada>@example.com', password: 'never-shown'}], unreadable: 0});
  assert.match(html, /google\.com/);
  assert.match(html, /&lt;ada&gt;@example\.com/);
  assert.doesNotMatch(html, /never-shown/);
  assert.match(html, /data-ssi-action="edit"/);
  assert.match(html, /data-ssi-action="delete"/);
});

test('deleting asks once in the row, and an empty or partly unreadable store says so', () => {
  const id = 'b'.repeat(32);
  const confirming = savedSignIns.listHtml({sign_ins: [{id, site: 'example.com', username: 'grace'}]}, id);
  assert.match(confirming, /Delete this sign-in\?/);
  assert.match(confirming, /data-ssi-action="confirm-delete"/);
  assert.match(confirming, /data-ssi-action="cancel-delete"/);
  assert.match(savedSignIns.listHtml({sign_ins: [], unreadable: 0}), /No sign-ins saved yet/);
  assert.match(savedSignIns.listHtml({sign_ins: [], unreadable: 2}), /2 saved sign-ins could not be read/);
  assert.match(savedSignIns.listHtml(null), /No sign-ins saved yet/);
});

test('the section says where passwords are kept and that agents never see them', () => {
  assert.match(savedSignIns.STORED, /on this computer/);
  assert.match(savedSignIns.STORED, /only your user account can read/);
  assert.match(savedSignIns.STORED, /agents never see them/);
});
