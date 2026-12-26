// The tour ends with the first message in Chat, where Ordubashy connects the owner's tools; no step sends the owner to a terminal.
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

test('the tour goes from Focus straight to the first message in Chat', () => {
  for (const removed of ['connectors', 'connect-more', 'projects', 'signoffs', 'settings', 'privacy', 'connect-overview', 'browser-setup'])
    assert.ok(!tour.includes(`{id: '${removed}'`), removed);
  const ids = [...tour.matchAll(/\{id: '([a-z-]+)'/g)].map(match => match[1]);
  assert.equal(ids.at(-1), 'chat');
  assert.match(step('chat'), /hi, help me get set up/);
});

test('a first walkthrough types the hello and done sends it, only while the owner has never written to Ordubashy', () => {
  assert.match(step('chat'), /typed: '“hi, help me get set up” is typed in below. Press done to send it/);
  const hello = tour.slice(tour.indexOf('if (step.hello) {'), tour.indexOf('async function showStep'));
  assert.match(hello, /!replay && !written/);
  assert.match(hello, /onboardingPlan\.hasWritten\(chat\)/);
  assert.match(read('js/onboarding-plan.js'), /entry\.speaker === 'user'[^\n]*item\.origin === 'owner'/);
  assert.match(hello, /greet = assistant\.agent_id/);
  // Done sends it only when the box still holds the hello; anything the owner typed instead is left for them.
  assert.match(tour, /sendHello\(greet === assistant\.agent_id\)/);
  const send = tour.slice(tour.indexOf('async function sendHello'), tour.indexOf('// Esc:'));
  assert.match(send, /compose\(HELLO, send\)/);
  assert.match(send, /\[text, ''\]\.includes\(input\.value\.trim\(\)\)/);
  assert.match(send, /requestSubmit/);
  // Leaving the step forgets the pending hello.
  assert.match(tour, /const step = steps\[index\]; greet = null; unanswered = false;/);
});

test('the first step points at the chat and says where Settings is; no step points into a menu or at the retired ? button', () => {
  assert.match(step('assistant'), /Settings is the gear at the top right, or top left on a phone/);
  assert.match(step('assistant'), /again in Settings > About & privacy/);
  assert.match(read('js/settings.js'), /title: 'About & privacy'/);
  assert.match(tour, /target: \(\) => document\.querySelector\('\.global-agent-session'\)/);
  assert.doesNotMatch(tour, /menu: true|holdMenu|globalAgentNav|menu at the top left/);
  for (const file of ['js/onboarding.js', 'js/settings.js', 'js/global-agents.js']) assert.ok(!/\? button|bottom left/.test(read(file)), file);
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
