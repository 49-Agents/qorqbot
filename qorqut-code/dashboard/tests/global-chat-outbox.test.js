'use strict';
// node --test dashboard/tests/global-chat-outbox.test.js
// The owner's message is in the conversation the moment it is sent, whatever the session is doing: asleep (the opening bubble),
// ready, working, or still waiting for the message that opens it (the outbox). The pending bubble is replaced by the accepted one,
// is never shown twice, goes back to the composer on a refusal, and stays marked with Retry and Edit when the outcome is unknown
// (js/global-chat.js `outbox`, `outboxBubbles`, `submit`, `deliver`, `retryUnsent`, `editUnsent`).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const slashCommands = require('../js/slash-commands.js');
const agentRuntime = require('../js/agent-runtime.js');

const source = fs.readFileSync(path.join(__dirname, '../js/global-chat.js'), 'utf8');
const between = (from, to) => {
  const start = source.indexOf(from), end = source.indexOf(to, start);
  assert.ok(start >= 0 && end > start, `global-chat.js no longer contains ${from}`);
  return source.slice(start, end);
};
const submitSource = between('  async function submit(text) {', '  // A definitely undelivered input is resent');
const openingSource = between('  const opening = {', '  let freshChoice = null;');
const bubbleSource = between('  function openingBubble() {', '  function presentReceipts');
const stateSource = between('const GLOBAL_CHAT_INPUT_STATE = {', '// The expanded text');
const refusalSource = between('const GLOBAL_CHAT_REFUSALS = new Set', 'const GLOBAL_CHAT_INPUT_LABEL');
const { GLOBAL_CHAT_REFUSALS } = new Function(`${refusalSource}; return {GLOBAL_CHAT_REFUSALS};`)();
const states = new Function(`${stateSource}; return GLOBAL_CHAT_INPUT_STATE;`)();
const globalChatText = text => String(text ?? '').replace(/\r\n/g, '\n').trimEnd();

const BINDING = {binding_id: 'binding-1', provider: 'claude', conversation_id: 'c'};
const ready = {provider: 'claude', can_send: true, binding: BINDING, state: 'live', managed: {open: true, off: false, phase: 'idle'}};
const working = {...ready, managed: {open: true, off: false, phase: 'running'}};
const asleep = {provider: 'claude', can_send: true, binding: null, state: 'offline', managed: {open: false, off: false, phase: 'idle'}};
const SCOPE = 'agent-1\nclaude\nc';

// One composer for `session` holding `draft`; `admit(text, key, pin)` is the server.
function chat({session = ready, admit, draft = 'hello', scope = SCOPE}) {
  const calls = {admitted: [], banners: [], accepted: []};
  const opened = new Map(), sends = new Map(), inflight = new Map(), drafts = new Map([[scope, draft]]), fileStore = new Map();
  const entries = new Map(), inputs = [], outboxStore = new Map();
  const view = {draft, getDraft: () => view.draft, setDraft: v => { view.draft = v; }, scrollToBottom() {}};
  let ids = 0;
  const make = new Function('GLOBAL_CHAT_OPENING', 'GLOBAL_CHAT_INFLIGHT', 'agentId', 'agentRuntime', 'session', 'composerScope', 'GLOBAL_CHAT_DRAFTS', 'view', 'live',
    'coreData', 'api', 'stateUrl', 'reads', 'globalChatText', 'entries', 'inputs', 'GLOBAL_CHAT_INPUT_STATE', 'GLOBAL_CHAT_OUTBOX', 'newRequestId', 'newestPosition',
    'ownerChat', 'canSend', 'label', 'GLOBAL_CHAT_ECHO_SLACK',
    `${stateSource.replace('const GLOBAL_CHAT_INPUT_STATE', 'const UNUSED')}; ${openingSource}; ${bubbleSource}; return {opening, outbox, openingBubble, outboxBubbles};`);
  const parts = make(opened, inflight, 'agent-1', agentRuntime, session, scope, drafts, view, () => true, r => r.data, async () => ({data: {session: {binding: null}}}),
    () => '/state', {signal: null}, globalChatText, entries, inputs, states, outboxStore, () => `id-${++ids}`, () => 3,
    item => item.origin === 'owner' && item.input_type === 'chat', () => true, 'Ada', 2000);
  const names = ['composerScope', 'selectedFiles', 'canSend', 'session', 'slashCommands', 'commandCatalog', 'label', 'showBanner', 'GLOBAL_CHAT_SENDS', 'GLOBAL_CHAT_INFLIGHT',
    'GLOBAL_CHAT_DRAFTS', 'GLOBAL_CHAT_FILES', 'GLOBAL_CHAT_MAX', 'GLOBAL_CHAT_REFUSALS', 'liveBinding', 'newRequestId', 'newestPosition', 'api', 'base', 'coreData', 'admit',
    'globalChatAccept', 'live', 'view', 'takeInput', 'load', 'paintSession', 'refusalText', 'opening', 'agentRuntime', 'outbox'];
  let requests = 0;
  const made = new Function(...names, `${submitSource}; return {submit, retryUnsent, editUnsent};`)(scope, () => fileStore.get(scope) || [], () => true, session, slashCommands,
    () => [], 'Ada', t => calls.banners.push(t), sends, inflight, drafts, fileStore, 17000, GLOBAL_CHAT_REFUSALS, () => session.binding, () => `request-${++requests}`, () => 3,
    async () => ({}), '/chat', r => r.data,
    async (text, key, pin) => { calls.admitted.push([text, key, pin]); return admit(text, key, pin); },
    (...a) => calls.accepted.push(a), () => true, view, () => {}, () => {}, () => {}, p => p.code, parts.opening, agentRuntime, parts.outbox);
  // What the conversation shows of the owner's own messages on their way, as the owner sees them.
  const shown = () => [...parts.openingBubble(), ...parts.outboxBubbles()].map(row => [row.model.text, row.model.stateLabel, ...row.model.actions.map(action => action.label)]);
  return {...parts, ...made, calls, view, drafts, entries, inputs, sends, opened, outboxStore, shown};
}
const later = () => new Promise(resolve => setImmediate(resolve));
const accepted = (id = 'input-1') => ({input: {id, state: 'waiting', created_at: new Date().toISOString()}});
const held = () => { let release, fail; const promise = new Promise((resolve, reject) => { release = () => resolve(accepted()); fail = problem => reject(problem); }); return {promise, release: () => release(), fail: p => fail(p)}; };
const lost = () => Object.assign(new Error('network'), {code: undefined});

test('a message to a ready or working session is in the conversation at once, before the server answers, and the composer is empty', async () => {
  for (const session of [ready, working]) {
    const server = held();
    const c = chat({session, admit: () => server.promise});
    const sending = c.submit('hello');
    assert.deepEqual(c.shown(), [['hello', 'Sending…']], 'shown in the same turn as Send, before any request settles');
    assert.equal(c.view.getDraft(), '');
    assert.equal(c.drafts.has(SCOPE), false);
    assert.deepEqual(c.calls.admitted, [['hello', 'request-1', 'binding-1']], 'a ready session is still pinned');
    server.release(); await sending;
    // The accepted bubble takes over in the same step: the pending one is gone, so the message is never shown twice.
    assert.deepEqual(c.shown(), []);
    assert.equal(c.calls.accepted.length, 1);
    assert.equal(c.calls.accepted[0][1], 'hello');
  }
});

test('while the request is out, only the server’s receipt carrying this request’s own key hides the pending bubble', async () => {
  const server = held();
  const c = chat({admit: () => server.promise});
  const sending = c.submit('hello');
  c.entries.set('a1', {id: 'a1', speaker: 'agent', text: 'hello', position: 9, timestamp: new Date().toISOString()});
  c.entries.set('u1', {id: 'u1', speaker: 'user', text: 'hello', position: 10, timestamp: new Date().toISOString()});
  assert.equal(c.shown().length, 1, 'a transcript entry with the same words carries no key: it may be another message');
  c.inputs.push({id: 'input-0', origin: 'owner', input_type: 'chat', body: 'hello', idempotency_key: 'request-0', state: 'waiting', created_at: new Date().toISOString()});
  assert.equal(c.shown().length, 1, 'an input with the same words and another key is another message');
  c.inputs.push({id: 'input-1', origin: 'owner', input_type: 'chat', body: 'hello', idempotency_key: 'request-1', state: 'waiting', created_at: new Date().toISOString()});
  assert.deepEqual(c.shown(), [], 'the server lists this very request: its receipt is the one shown');
  server.release(); await sending;
});

test('a lost response for a request the server did accept ends the marked bubble once the server lists its key', async () => {
  const c = chat({admit: async () => { throw lost(); }});
  await c.submit('hello');
  assert.deepEqual(c.shown(), [['hello', 'Couldn’t send', 'Retry', 'Edit']]);
  c.inputs.push({id: 'input-1', origin: 'owner', input_type: 'chat', body: 'hello', idempotency_key: 'request-1', state: 'waiting', created_at: new Date().toISOString()});
  assert.deepEqual(c.shown(), []);
  assert.equal(c.outbox.list().length, 0);
});

test('the same words sent again within seconds stay on screen while sending and after a lost response', async () => {
  const server = held();
  const c = chat({admit: () => server.promise, draft: 'ok'});
  // The first "ok" was accepted a moment ago: the server lists it and the transcript holds it.
  c.inputs.push({id: 'input-0', origin: 'owner', input_type: 'chat', body: 'ok', idempotency_key: 'request-0', created_at: new Date().toISOString()});
  c.entries.set('u0', {id: 'u0', speaker: 'user', position: 5, text: 'ok', timestamp: new Date().toISOString()});
  const sending = c.submit('ok');
  assert.deepEqual(c.shown(), [['ok', 'Sending…']]);
  server.fail(lost()); await sending.catch(() => {}); await later();
  assert.deepEqual(c.shown(), [['ok', 'Couldn’t send', 'Retry', 'Edit']], 'never lost: not in the composer, so it must be on screen');
});

test('a short message is not hidden by an earlier, longer one that starts with the same words', async () => {
  const server = held();
  const c = chat({admit: () => server.promise, draft: 'hi'});
  c.entries.set('e1', {speaker: 'user', position: 5, text: 'hi there, can you check the report', timestamp: new Date().toISOString()});
  const sending = c.submit('hi');
  assert.deepEqual(c.shown(), [['hi', 'Sending…']]);
  server.fail(lost()); await sending.catch(() => {}); await later();
  assert.deepEqual(c.shown(), [['hi', 'Couldn’t send', 'Retry', 'Edit']]);
});

test('an unknown outcome keeps the message on screen, marked, with Retry and Edit; Retry sends the same request again', async () => {
  let fail = true;
  const c = chat({admit: async () => { if (fail) throw lost(); return accepted(); }});
  await c.submit('hello');
  assert.deepEqual(c.shown(), [['hello', 'Couldn’t send', 'Retry', 'Edit']]);
  assert.equal(c.view.getDraft(), '', 'the text is not in the composer and in the conversation at once');
  assert.match(c.calls.banners.at(-1), /Couldn't confirm/);
  c.view.setDraft('something else');                  // typing meanwhile does not change what Retry sends
  fail = false;
  const [record] = c.outbox.list();
  await c.retryUnsent(record.id);
  assert.deepEqual(c.calls.admitted, [['hello', 'request-1', 'binding-1'], ['hello', 'request-1', 'binding-1']], 'the same key and pin: never a second message');
  assert.deepEqual(c.shown(), []);
  assert.equal(c.calls.accepted.length, 1);
  assert.equal(c.view.getDraft(), 'something else');
});

test('Retry shows the message as sending again at once, and a second unknown outcome marks it again', async () => {
  const server = held();
  let first = true;
  const c = chat({admit: () => { if (first) { first = false; return Promise.reject(lost()); } return server.promise; }});
  await c.submit('hello');
  const retrying = c.retryUnsent(c.outbox.list()[0].id);
  assert.deepEqual(c.shown(), [['hello', 'Sending…']]);
  server.fail(lost()); await retrying;
  assert.deepEqual(c.shown(), [['hello', 'Couldn’t send', 'Retry', 'Edit']]);
});

test('Edit takes the marked message out of the conversation and puts its text back in the composer, ahead of what was typed', async () => {
  const c = chat({admit: async () => { throw lost(); }});
  await c.submit('hello');
  c.view.setDraft('and also');
  c.editUnsent(c.outbox.list()[0].id);
  assert.deepEqual(c.shown(), []);
  assert.equal(c.view.getDraft(), 'hello\nand also');
});

test('a refusal stores nothing: the bubble goes and the text is back in the composer with the reason', async () => {
  const c = chat({admit: async () => { throw Object.assign(new Error('x'), {code: 'terminal_changed'}); }});
  await c.submit('hello');
  assert.deepEqual(c.shown(), []);
  assert.equal(c.view.getDraft(), 'hello');
  assert.equal(c.calls.banners.at(-1), 'terminal_changed');
  assert.equal(c.sends.has(SCOPE), false, 'a refused request is dropped: the next Send is a new message');
});

test('a message sent while the opening one is still being confirmed is shown at once, and is sent after it', async () => {
  const session = {...asleep, managed: {...asleep.managed}};
  const server = held();
  const c = chat({session, scope: 'agent-1\nmanaged', admit: text => text === 'hello' ? server.promise : accepted('input-2')});
  const first = c.submit('hello');
  await later();
  session.managed.open = true;                       // the session runs; the opening message is not confirmed yet
  c.view.setDraft('and also');
  const second = c.submit('and also');
  assert.deepEqual(c.shown(), [['hello', 'Sending…'], ['and also', 'Sending…']], 'both are on screen, in the order they were sent');
  assert.equal(c.view.getDraft(), '');
  assert.deepEqual(c.calls.admitted.map(item => item[0]), ['hello'], 'the second still waits for the first');
  server.release(); await first; await second;
  assert.deepEqual(c.calls.admitted.map(item => item[0]), ['hello', 'and also']);
  assert.deepEqual(c.shown(), []);
  assert.equal(c.calls.accepted.length, 2);
});

test('an opening message whose outcome is unknown stays marked with Retry, and Retry opens with the same request', async () => {
  let fail = true;
  const c = chat({session: asleep, scope: 'agent-1\nmanaged', admit: async () => { if (fail) throw lost(); return accepted(); }});
  await c.submit('hello');
  assert.deepEqual(c.shown(), [['hello', 'Couldn’t send', 'Retry', 'Edit']], 'the opening bubble became the marked one, not a second copy');
  assert.equal(c.view.getDraft(), '');
  fail = false;
  await c.retryUnsent(c.outbox.list()[0].id);
  assert.deepEqual(c.calls.admitted, [['hello', 'request-1', null], ['hello', 'request-1', null]]);
  assert.deepEqual(c.shown(), []);
});

test('the session line is painted from the bubbles already on screen, so "Starting <agent>…" shows from the moment of sending', () => {
  const paint = between('  function paint(patch = {}, scroll', '  const paintEntries');
  const bubbles = paint.indexOf('presentInputs()'), summary = paint.indexOf('sessionSummary()'), hint = paint.indexOf('emptyState()');
  assert.ok(bubbles > 0 && bubbles < summary && bubbles < hint, 'the bubbles (hasLocal) are known before the line and the empty state are chosen');
  assert.match(paint, /workingTag\.hidden = !\(working \|\| expecting\)/, 'a message to a ready session shows the dots before the turn is reported');
  const css = fs.readFileSync(path.join(__dirname, '../css/chat-view.css'), 'utf8');
  assert.match(css, /\.gchat-state\[data-state="unsent"\][^{]*\{ color: var\(--danger\)/);
});

test('the pending bubble’s actions are wired: Retry and Edit reach the outbox', () => {
  const handler = between('    onPendingAction: (action, id) => {', '  });');
  assert.match(handler, /action === 'retry'\) void retryUnsent\(id\)/);
  assert.match(handler, /action === 'edit'\) editUnsent\(id\)/);
});
