'use strict';
// The Context filing client and model row (js/context-filing.js). node --test tests/context-filing.test.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const filing = require('../js/context-filing.js');

const view = (over = {}) => ({client: null, model: null, effective_client: 'claude', effective_model: 'claude-sonnet-5-5',
  model_default: true, model_fits: true, coordinator_client: 'claude', automatic_client: 'claude',
  clients: {claude: {ready: true}, codex: {ready: true}}, defaults: {claude: 'claude-sonnet-5-5', codex: 'gpt-6.1-terra'},
  suggestions: {claude: ['claude-sonnet-5-5', 'claude-opus-5-5'], codex: ['gpt-6.1-terra', 'gpt-6-astra']}, fixed: null, ...over});
const failure = (code, httpStatus = 400, message = '') => Object.assign(new Error(message), {code, httpStatus});

test('each field becomes the request body the server expects; empty clears', () => {
  assert.deepEqual(filing.body('client', 'codex'), {body: {client: 'codex'}});
  assert.deepEqual(filing.body('client', ''), {body: {client: null}});
  assert.deepEqual(filing.body('model', ' gpt-6.1-terra '), {body: {model: 'gpt-6.1-terra'}});
  assert.deepEqual(filing.body('model', ''), {body: {model: null}});
  assert.ok(filing.body('client', 'gemini').error);
  assert.ok(filing.body('model', '-bad').error);
  assert.ok(filing.body('model', 'has space').error);
  assert.ok(filing.body('model', 'a'.repeat(101)).error);
  assert.ok(filing.body('effort', 'max').error);
});

test('Automatic is the default and names the client it files with; the defaults are Sonnet 5.5 and GPT-6.1 Terra', () => {
  const automatic = filing.rowModel(view());
  assert.equal(automatic.client, '');
  assert.equal(automatic.choices[0].label, 'Automatic (Claude Code)');
  assert.deepEqual(automatic.choices.map(c => c.value), ['', 'claude', 'codex']);
  assert.equal(automatic.placeholder, 'claude-sonnet-5-5');
  assert.match(automatic.notice, /Files with Claude Code, claude-sonnet-5-5\./);
  const codex = filing.rowModel(view({automatic_client: 'codex', effective_client: 'codex', effective_model: 'gpt-6.1-terra'}));
  assert.equal(codex.choices[0].label, 'Automatic (Codex)');
  assert.equal(codex.placeholder, 'gpt-6.1-terra');
  assert.deepEqual(codex.suggestions, ['gpt-6.1-terra', 'gpt-6-astra']);
  assert.deepEqual(filing.DEFAULTS, {claude: 'claude-sonnet-5-5', codex: 'gpt-6.1-terra'});
});

test('a client that is not connected says so and offers the other one', () => {
  const model = filing.rowModel(view({client: 'codex', effective_client: 'codex', effective_model: 'gpt-6.1-terra',
    clients: {claude: {ready: true}, codex: {ready: false}}}));
  assert.equal(model.client, 'codex');
  assert.equal(model.choices[2].label, 'Codex (not connected)');
  assert.match(model.notice, /^Codex isn’t connected yet, so nothing can be filed into Context\. Connect it under Claude Code and Codex above, or choose Claude Code\.$/);
});

test('a model of the other client is shown as the default with the reason', () => {
  const stale = filing.rowModel(view({client: 'claude', model: 'gpt-6-luna', model_fits: false}));
  assert.equal(stale.model, '');
  assert.match(stale.notice, /“gpt-6-luna” is not a Claude Code model, so Claude Code files with claude-sonnet-5-5/);
  assert.equal(filing.rowModel(view({client: 'claude', model: 'claude-opus-5-5', effective_model: 'claude-opus-5-5'})).model, 'claude-opus-5-5');
});

test('an explicit service configuration is named as what decides', () => {
  const fixed = filing.rowModel(view({fixed: {client: 'codex', model: 'gpt-6-astra'}}));
  assert.equal(fixed.fixed, true);
  assert.match(fixed.notice, /own Context configuration \(Codex, gpt-6-astra\)/);
});

test('the controller sends only changed fields and keeps the server view', async () => {
  const writes = [];
  let current = view();
  const ctl = filing.controller({read: async () => current, write: async change => { writes.push(change); current = view({...current, ...change}); return current; }});
  await ctl.load();
  assert.equal(ctl.state.loading, false);
  assert.equal(await ctl.change('client', ''), true);
  assert.deepEqual(writes, []);
  assert.equal(await ctl.change('client', 'codex'), true);
  assert.deepEqual(writes, [{client: 'codex'}]);
  assert.equal(ctl.state.saved, true);
  assert.equal(await ctl.change('model', 'nope nope'), false);
  assert.match(ctl.state.error, /letters, digits/);
});

test('a refusal reads in the server\'s own words, and a missing route says the version lacks it', async () => {
  const error = failure('validation_error', 422, 'gpt-6-luna is a Codex model, and Context filing uses Claude Code. Choose a Claude Code model, or leave it on default.');
  assert.match(filing.refusal(error, 'model'), /^gpt-6-luna is a Codex model, and Context filing uses Claude Code/);
  const ctl = filing.controller({read: async () => { throw failure('not_found', 404); }});
  await ctl.load();
  assert.equal(ctl.state.missing, true);
});

test('the route is the owner Context filing route, mounted in Settings right under the agents\' rows', () => {
  const source = fs.readFileSync(path.join(__dirname, '../js/context-filing.js'), 'utf8');
  assert.match(source, /const ROUTE = '\/root\/context-filing'/);
  assert.match(source, /api\(ROUTE\)/); assert.match(source, /post\(ROUTE, change\)/);
  const settings = fs.readFileSync(path.join(__dirname, '../js/settings.js'), 'utf8');
  assert.match(settings, /<div data-agent-options><\/div>\s*<div class="ao-list" data-context-filing><\/div>/);
  assert.match(settings, /contextFiling\.mount\(host\)/);
  assert.match(settings, /role === 'learning-applier' \? 2/);
  const index = fs.readFileSync(path.join(__dirname, '../index.html'), 'utf8');
  assert.ok(index.indexOf('/js/context-filing.js') > index.indexOf('/js/agent-options.js'));
});
