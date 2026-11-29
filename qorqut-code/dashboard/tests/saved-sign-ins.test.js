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

test('the section says plainly what protects the passwords and what does not', () => {
  assert.match(savedSignIns.STORED, /on this computer/);
  assert.match(savedSignIns.STORED, /a file only your user account can read/);
  assert.match(savedSignIns.STORED, /Agents never receive a password: Qorqbot types it into the page itself and hides it in the text agents read back/);
  // Only Claude Code agents have a rule against opening the file; saying "agents are blocked" would promise it for Codex too.
  assert.match(savedSignIns.STORED, /This is not a hard wall/);
  assert.match(savedSignIns.STORED, /a screenshot of the field/);
  assert.match(savedSignIns.STORED, /agents with full computer access such as Codex in Full Access mode, by opening the file/);
  assert.match(savedSignIns.STORED, /Claude Code agents are blocked from opening it in the usual ways/);
  assert.doesNotMatch(savedSignIns.STORED, /Agents are blocked/);
  assert.doesNotMatch(savedSignIns.STORED, /never see/);
  assert.match(savedSignIns.GOOGLE_HINT, /Gmail or any Google account, save google\.com/);
});

test('each row says the sign-in fills on its site and the site\'s subdomains', () => {
  const html = savedSignIns.listHtml({sign_ins: [{id: 'c'.repeat(32), site: 'google.com', username: 'ada'}]});
  assert.match(html, /Fills on google\.com and its subdomains/);
});

test('a site whose sign-in page is on another host is named, with what to save instead; others get no advice', () => {
  for (const typed of ['gmail.com', 'https://mail.google.com/mail/u/0/', 'www.gmail.com', 'googlemail.com', 'youtube.com']) {
    const advice = savedSignIns.siteAdvice(typed);
    assert.ok(advice, typed);
    assert.equal(advice.suggest, 'google.com');
    assert.match(advice.message, /accounts\.google\.com/);
    assert.match(advice.message, /Save google\.com instead/);
  }
  assert.match(savedSignIns.siteAdvice('gmail.com').message, /^Gmail signs in on Google’s page, accounts\.google\.com, so a sign-in saved for gmail\.com would never be filled there/);
  for (const typed of ['google.com', 'accounts.google.com', 'example.com', '', 'not a site', null]) assert.equal(savedSignIns.siteAdvice(typed), null, String(typed));
});
