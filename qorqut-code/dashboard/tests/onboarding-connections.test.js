// The tour explains how agents reach outside tools and ends with the first message in Chat; no step sends the owner to a terminal.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const read = file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8');
const tour = read('js/onboarding.js');
const step = id => {
  const start = tour.indexOf(`{id: '${id}'`);
  assert.ok(start >= 0, `${id} step missing`);
  return tour.slice(start, tour.indexOf('target:', start));
};

test('the overview comes right before the Settings steps and is a saved step', () => {
  assert.ok(tour.indexOf("{id: 'privacy'") < tour.indexOf("{id: 'connect-overview'"));
  assert.ok(tour.indexOf("{id: 'connect-overview'") < tour.indexOf("{id: 'browser-setup'"));
  const saved = read('../app/qorqut/onboarding_preferences.py');
  assert.ok(saved.indexOf('"connect-overview"') >= 0 && saved.indexOf('"connect-overview"') < saved.indexOf('"browser-setup"'));
});

test('the overview covers the browser and extensions, and both work with either agent', () => {
  const text = step('connect-overview');
  assert.match(text, /built into Qorqbot/);
  assert.match(text, /Works with both Claude Code and Codex/);
  assert.match(text, /<b>Extensions:<\/b>/);
  assert.match(text, /work with both Claude Code and Codex/);
  assert.match(text, /Start with treg/);
  assert.ok(!/Claude connectors|same Claude account|claude\.ai/.test(text));
});

test('the tour names where extensions are, then shows the browser, then ends in Chat with the first message', () => {
  for (const removed of ["{id: 'connectors'", "{id: 'connect-more'"]) assert.ok(!tour.includes(removed), removed);
  assert.match(step('connect-overview'), /Settings under Extensions/);
  assert.ok(tour.indexOf("{id: 'browser-setup'") < tour.indexOf("{id: 'chat'"));
  const ids = [...tour.matchAll(/\{id: '([a-z-]+)'/g)].map(match => match[1]);
  assert.equal(ids.at(-1), 'chat');
  assert.match(step('chat'), /hi, help me get set up/);
  assert.match(step('chat'), /Neither Claude Code nor Codex|neither is connected/);
});

test('a first walkthrough types the hello and done sends it, only while the owner has never written to Ordubashy', () => {
  assert.match(step('chat'), /typed: '“hi, help me get set up” is typed in below. Press done to send it/);
  const hello = tour.slice(tour.indexOf('if (step.hello) {'), tour.indexOf('async function showStep'));
  assert.match(hello, /!replay && !written/);
  assert.match(hello, /entry\.speaker === 'user'/);
  assert.match(hello, /item\.origin === 'owner'/);
  assert.match(hello, /greet = assistant\.agent_id/);
  // Done sends it only when the box still holds the hello; anything the owner typed instead is left for them.
  assert.match(tour, /sendHello\(greet === assistant\.agent_id\)/);
  const send = tour.slice(tour.indexOf('async function sendHello'), tour.indexOf('// Esc:'));
  assert.match(send, /\[HELLO, ''\]\.includes\(input\.value\.trim\(\)\)/);
  assert.match(send, /requestSubmit/);
  // Leaving the step forgets the pending hello.
  assert.match(tour, /const step = steps\[index\]; greet = null; unanswered = false;/);
});

test('steps that point into the agent menu hold it open, and no step mentions the retired ? button', () => {
  for (const id of ['assistant', 'settings']) assert.match(step(id), /menu: true/);
  assert.match(tour, /if \(step\.menu\) holdMenu\(true\)/);
  assert.match(read('js/global-agents.js'), /function globalAgentNavHold\(hold\)/);
  for (const file of ['js/onboarding.js', 'js/settings.js', 'js/global-agents.js']) assert.ok(!/\? button|bottom left/.test(read(file)), file);
});

test('the browser step points at the browser card together with its signed-in websites', () => {
  const panel = read('js/connectors.js');
  assert.match(tour, /target: \(\) => document\.querySelector\('\[data-cx-browser-area\]'\)/);
  const area = panel.indexOf('data-cx-browser-area');
  assert.ok(area >= 0 && area < panel.indexOf('data-cx-browser ') && panel.indexOf('data-cx-accounts') < panel.indexOf('</section></div>'));
});

test('extensions are shown open below the browser, and no Claude connector is offered', () => {
  const panel = read('js/connectors.js');
  assert.match(panel, /<section class="cx-extensions" data-cx-extensions>/);
  assert.ok(panel.indexOf('data-cx-browser ') < panel.indexOf('data-cx-extensions>'));
  // Gmail is named by Qorqbot's own Google card (an extension), not by a Claude connector.
  for (const removed of ['cx-direct', 'claude.ai', 'Claude connectors', 'Notion', 'Google Drive'])
    assert.ok(!panel.includes(removed), removed);
});

test('no tour step, Settings row or setup text sends the owner to a terminal or the folder-trust consent', () => {
  // The managed texts only: what the tour says when agents run in terminals sits between the terminals-begin and terminals-end marks.
  const managed = text => text.replace(/ *\/\/ terminals-begin[\s\S]*?\/\/ terminals-end\n/g, '');
  assert.ok(tour.includes('terminals-begin') && !managed(tour).includes('terminals'), 'the Terminals wording is fenced and nothing else mentions it');
  for (const file of ['js/onboarding.js', 'js/settings.js', 'js/agent-clients.js', 'js/agent-options.js', 'js/setup-notice.js'])
    assert.ok(!/terminal|type claude|type <code>|folder-trust|agentStart/i.test(managed(read(file)).replace(/#global-agent-chat/g, '')), file);
  for (const file of ['js/onboarding.js', 'js/onboarding-plan.js'])
    assert.ok(!/type claude|type <code>|folder-trust|agentStart|\u2014/i.test(read(file).replace(/#global-agent-chat/g, '')), file);
  // The typed-start script returns for the legacy Terminals mode; none of the managed-mode files above may use it.
  assert.ok(fs.existsSync(path.join(__dirname, '../js/agent-start.js')));
  assert.ok(!/agent-trust/.test(read('js/settings.js')));
});
