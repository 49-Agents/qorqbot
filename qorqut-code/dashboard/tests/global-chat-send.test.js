'use strict';
// node --test dashboard/tests/*.test.js
// Runs the real `submit` of js/global-chat.js (cut out of the source) against fake session, catalog, view and network: no DOM,
// no server and no client program. It checks what a slash command does to the draft and the attachments.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const slashCommands = require('../js/slash-commands.js');
const agentTerminalView = require('../js/agent-terminal-view.js');
const agentRuntime = require('../js/agent-runtime.js');

const source = fs.readFileSync(path.join(__dirname, '../js/global-chat.js'), 'utf8');
const between = (from, to) => {
  const start = source.indexOf(from), end = source.indexOf(to, start);
  assert.ok(start >= 0 && end > start, `global-chat.js no longer contains ${from}`);
  return source.slice(start, end);
};
const submitSource = between('  const COMPACTION_PIN_RACE = ', '  function takeInput(item) {')
  + between('  async function submit(text) {', '  // A definitely undelivered input is resent');
const sessionActionsSource = between('  function clearSessionCommandDraft(scope, text) {', '  if (options.openTerminal)');
const refusalSource = between('const GLOBAL_CHAT_REFUSALS = new Set', 'const GLOBAL_CHAT_INPUT_LABEL');
const { GLOBAL_CHAT_REFUSALS, GLOBAL_CHAT_REFUSAL_TEXT } = new Function(`${refusalSource}; return {GLOBAL_CHAT_REFUSALS, GLOBAL_CHAT_REFUSAL_TEXT};`)();

const CODEX = [{name: '/compact', where: 'qorqbot'}, {name: '/clear', where: 'qorqbot'}, {name: '/new', where: 'chat'}, {name: '/review', where: 'chat'},
  {name: '/model', where: 'chat'}, {name: '/status', where: 'chat'}];
const CLAUDE = [{name: '/compact', where: 'qorqbot'}, {name: '/clear', where: 'qorqbot'}, {name: '/model', where: 'chat'}, {name: '/cost', where: 'chat'},
  {name: '/git:sync', where: 'chat', source: 'yours'}];
const SCOPE = 'agent-1\ncodex\nconversation-1';

// One composer holding `draft` and, by default, one attached file; it exercises the real send/session-command code without a browser or server.
function composer({session, catalog, draft, refuse = null, postRefuse = null, postError = null, terminals = false, attachments = true, confirmClear = false,
  compactResult = {started: true, waits_for_session: false}}) {
  const calls = {admitted: [], uploads: [], posts: [], banners: [], accepted: [], toasts: [], terminal: 0, loads: 0, confirmChecks: 0};
  const sends = new Map(), inflight = new Map(), drafts = new Map([[SCOPE, draft]]);
  const file = {key: 'file-1', file: {name: 'notes.txt'}};
  const files = new Map([[SCOPE, attachments ? [file] : []]]);
  const view = {draft, getDraft: () => view.draft, setDraft: value => { view.draft = value; }, scrollToBottom() {}};
  let currentPostError = postError;
  const names = ['composerScope', 'selectedFiles', 'canSend', 'session', 'slashCommands', 'commandCatalog', 'label', 'showBanner',
    'GLOBAL_CHAT_SENDS', 'GLOBAL_CHAT_INFLIGHT', 'GLOBAL_CHAT_DRAFTS', 'GLOBAL_CHAT_FILES', 'GLOBAL_CHAT_MAX', 'GLOBAL_CHAT_REFUSALS',
    'liveBinding', 'newRequestId', 'newestPosition', 'api', 'base', 'coreData', 'admit', 'globalChatAccept', 'post', 'agentRuntime',
    'live', 'view', 'takeInput', 'load', 'paintSession', 'refusalText', 'opening', 'options', 'toast', 'agentTerminalView',
    'conversationMenu', 'window'];
  let requestId = 0;
  const values = [SCOPE, () => files.get(SCOPE) || [], () => true, session, slashCommands, () => catalog, 'Ada',
    text => calls.banners.push(text), sends, inflight, drafts, files, 17000, GLOBAL_CHAT_REFUSALS,
    () => Object.hasOwn(session || {}, 'binding') ? session.binding : {binding_id: 'binding-0001'}, () => `request-${++requestId}`, () => 3,
    async (url, request) => { calls.uploads.push([url, request.headers['X-Chat-Binding']]); return {data: {reference: '[file saved]'}}; },
    '/root/agents/agent-1/chat', result => result.data,
    async (text, key, pin) => {
      calls.admitted.push([text, key, pin]);
      if (refuse) throw Object.assign(new Error('refused'), {code: refuse});
      return {input: {id: 'input-1', state: 'waiting', created_at: '2026-11-04T10:00:00Z'}};
    },
    (...args) => calls.accepted.push(args),
    async (url, body) => {
      calls.posts.push([url, {...body}]);
      if (postRefuse) throw Object.assign(new Error('refused'), {code: postRefuse});
      if (currentPostError) throw currentPostError;
      if (url.endsWith('/compact')) return {data: compactResult};
      return {data: {cleared: {id: 'clear-1', session: 'conversation-2'}}};
    },
    agentRuntime,
    () => true, view, () => {}, async () => { calls.loads++; }, () => {}, problem => GLOBAL_CHAT_REFUSAL_TEXT[problem.code] || "Couldn't send. Try again",
    {holds: () => false, busy: scope => inflight.has(scope), after: () => null, start: () => false, restore() {}, end() {}, pin: async () => null},
    {openTerminal: () => { calls.terminal += 1; }}, text => calls.toasts.push(text), terminals ? agentTerminalView : undefined,
    null, {confirm: message => { calls.confirmChecks++; calls.confirmMessages ||= []; calls.confirmMessages.push(message); return confirmClear; }}];
  const actions = new Function(...names, `let clearAttempt = null; ${sessionActionsSource} ${submitSource}; return {submit, runCompact, runClear};`)(...values);
  return {...actions, calls, sends, inflight, drafts, files, view, file, failPost(error) { currentPostError = error; }};
}

const codexManaged = {provider: 'codex', transport: 'managed', can_send: true};
const claudeManaged = {provider: 'claude', transport: 'managed', can_send: true};

test('ordinary messages and non-session commands use the messages endpoint', async () => {
  for (const [session, catalog, draft] of [[codexManaged, CODEX, '/tmp/foo'], [codexManaged, CODEX, 'hello /compact'],
    [codexManaged, CODEX, '/unknown'], [codexManaged, CODEX, 'plain words'],
    [codexManaged, CODEX, '/new keep this']]) {
    const chat = composer({session, catalog, draft});
    await chat.submit(draft);
    assert.deepEqual(chat.calls.banners, ['']);
    assert.equal(chat.calls.uploads.length, 1, draft);
    assert.deepEqual(chat.calls.admitted, [[`${draft}\n\n[file saved]`, 'request-1', 'binding-0001']], draft);
    assert.equal(chat.view.getDraft(), '', draft);
    assert.equal(chat.files.has(SCOPE), false, draft);
  }
});

test('before the catalog has loaded a different command is sent and its backend refusal keeps the draft', async () => {
  const chat = composer({session: codexManaged, catalog: null, draft: '/model', refuse: 'managed_command'});
  await chat.submit('/model');
  assert.equal(chat.calls.admitted.length, 1);
  assert.deepEqual(chat.calls.banners, [GLOBAL_CHAT_REFUSAL_TEXT.managed_command]);
  assert.equal(GLOBAL_CHAT_REFUSAL_TEXT.managed_command, 'This command isn’t available when Qorqbot runs the agent.');
  assert.doesNotMatch(GLOBAL_CHAT_REFUSAL_TEXT.managed_command, /terminal/i);
  assert.ok(GLOBAL_CHAT_REFUSALS.has('managed_command'));
  assert.equal(chat.view.getDraft(), '/model');
  assert.equal(chat.drafts.get(SCOPE), '/model');
  assert.deepEqual(chat.files.get(SCOPE), [chat.file]);
  assert.equal(chat.sends.size, 0);
});

test('a menu command is sent like any message: the composer opens nothing, whatever the catalog lists', async () => {
  for (const [draft, session, catalog] of [['/model sonnet', claudeManaged, CLAUDE], ['/model', claudeManaged, CLAUDE], ['/cost', claudeManaged, CLAUDE],
    ['/model gpt-6', codexManaged, CODEX]]) {
    const chat = composer({session, catalog, draft});
    await chat.submit(draft);
    assert.equal(chat.calls.admitted.length, 1, draft);
    assert.equal(chat.calls.banners.filter(Boolean).length, 0, draft);
    assert.equal(chat.calls.accepted[0][4], true, `${draft} is remembered as a command`);
  }
});

test('/compact sends its trimmed note to the compact endpoint and never to messages', async () => {
  const chat = composer({session: codexManaged, catalog: CODEX, draft: '/compact keep x', attachments: false});
  await chat.submit('/compact keep x');
  assert.deepEqual(chat.calls.posts, [['/root/agents/agent-1/chat/compact', {expected_binding: 'binding-0001', note: 'keep x'}]]);
  assert.deepEqual(chat.calls.admitted, []);
  assert.deepEqual(chat.calls.uploads, []);
  assert.deepEqual(chat.calls.banners, ['Compacting: Ada is filing its handoff, then continues in a fresh conversation.']);
  assert.equal(chat.calls.loads, 1);
  assert.equal(chat.view.getDraft(), '');
  assert.equal(chat.drafts.has(SCOPE), false);
});

test('bare /compact omits note, and a waiting session gets the wake-up wording', async () => {
  const chat = composer({session: {...codexManaged, binding: null}, catalog: CODEX, draft: '/compact', attachments: false,
    compactResult: {started: true, waits_for_session: true}});
  await chat.submit('/compact');
  assert.deepEqual(chat.calls.posts, [['/root/agents/agent-1/chat/compact', {}]]);
  assert.deepEqual(chat.calls.banners, ['Ada compacts its conversation when it wakes.']);
  assert.deepEqual(chat.calls.admitted, []);
});

test('/clear waits for confirmation, then posts once and clears the draft only after success', async () => {
  const declined = composer({session: codexManaged, catalog: CODEX, draft: '/clear', attachments: false, confirmClear: false});
  await declined.submit('/clear');
  assert.equal(declined.calls.confirmChecks, 1);
  assert.deepEqual(declined.calls.confirmMessages, ['Clear Ada’s conversation? Nothing from it is carried over.']);
  assert.deepEqual(declined.calls.posts, []);
  assert.equal(declined.view.getDraft(), '/clear');

  const confirmed = composer({session: codexManaged, catalog: CODEX, draft: '/clear', attachments: false, confirmClear: true});
  await confirmed.submit('/clear');
  assert.deepEqual(confirmed.calls.posts, [['/root/agents/agent-1/chat/clear', {idempotency_key: 'request-1', expected_binding: 'binding-0001'}]]);
  assert.deepEqual(confirmed.calls.admitted, []);
  assert.deepEqual(confirmed.calls.banners, ['Conversation cleared.']);
  assert.equal(confirmed.view.getDraft(), '');
  assert.equal(confirmed.calls.loads, 1);
});

test('a clear retry reuses its idempotency key after an unknown outcome, then a new action gets a fresh key', async () => {
  const chat = composer({session: codexManaged, catalog: CODEX, draft: '', attachments: false, postError: new Error('connection lost')});
  await assert.rejects(chat.runClear(), /connection lost/);
  const firstKey = chat.calls.posts[0][1].idempotency_key;
  chat.failPost(null);
  await chat.runClear();
  assert.equal(chat.calls.posts[1][1].idempotency_key, firstKey);
  await chat.runClear();
  assert.notEqual(chat.calls.posts[2][1].idempotency_key, firstKey);

  const starting = composer({session: codexManaged, catalog: CODEX, draft: '', attachments: false, postRefuse: 'open_timeout'});
  await assert.rejects(starting.runClear());
  await assert.rejects(starting.runClear());
  assert.equal(starting.calls.posts[0][1].idempotency_key, starting.calls.posts[1][1].idempotency_key);
});

test('attachments refuse either session command without uploading or dropping the draft', async () => {
  for (const text of ['/compact keep x', '/clear']) {
    const chat = composer({session: codexManaged, catalog: CODEX, draft: text, attachments: true, confirmClear: true});
    await chat.submit(text);
    const command = text.startsWith('/compact') ? '/compact' : '/clear';
    assert.deepEqual(chat.calls.banners, [`Remove the attachments to run ${command}.`]);
    assert.deepEqual(chat.calls.posts, []);
    assert.deepEqual(chat.calls.uploads, []);
    assert.deepEqual(chat.files.get(SCOPE), [chat.file]);
    assert.equal(chat.view.getDraft(), text);
  }
});

test('catalog-unknown managed commands use the exact-name fallback; a catalog-unknown terminal still sends normally', async () => {
  for (const [text, confirm] of [['/compact keep x', false], ['/clear', true]]) {
    const chat = composer({session: codexManaged, catalog: null, draft: text, attachments: false, confirmClear: confirm});
    await chat.submit(text);
    assert.equal(chat.calls.admitted.length, 0, text);
    assert.equal(chat.calls.posts[0][0].endsWith(text.startsWith('/compact') ? '/compact' : '/clear'), true, text);
  }
  const terminal = composer({session: claudeTerminal, catalog: null, draft: '/compact', attachments: false, terminals: true});
  await terminal.submit('/compact');
  assert.equal(terminal.calls.posts.length, 0);
  assert.equal(terminal.calls.admitted.length, 1);
  assert.equal(terminal.calls.admitted[0][0], '/compact');
});

test('the contract refusal texts are shown and failed commands keep their drafts', async () => {
  assert.deepEqual([GLOBAL_CHAT_REFUSAL_TEXT.session_command, GLOBAL_CHAT_REFUSAL_TEXT.compaction_off, GLOBAL_CHAT_REFUSAL_TEXT.compaction_running], [
    'Use /compact or /clear from the composer; it isn’t sent to the agent.',
    'Qorqbot’s compaction is turned off on this installation.',
    'A compaction is under way. Try again when it finishes.',
  ]);
  for (const code of ['session_command', 'compaction_off', 'compaction_running']) assert.ok(GLOBAL_CHAT_REFUSALS.has(code), code);
  const compact = composer({session: codexManaged, catalog: CODEX, draft: '/compact note', attachments: false, postRefuse: 'compaction_off'});
  await compact.submit('/compact note');
  assert.deepEqual(compact.calls.banners, [GLOBAL_CHAT_REFUSAL_TEXT.compaction_off]);
  assert.equal(compact.view.getDraft(), '/compact note');
  const clear = composer({session: codexManaged, catalog: CODEX, draft: '/clear', attachments: false, confirmClear: true, postRefuse: 'compaction_running'});
  await clear.submit('/clear');
  assert.deepEqual(clear.calls.banners, [GLOBAL_CHAT_REFUSAL_TEXT.compaction_running]);
  assert.equal(clear.view.getDraft(), '/clear');
});

// Terminals mode: a terminal agent has a Terminal to finish a menu command in.
const claudeTerminal = {provider: 'claude', execution: 'terminal', state: 'live', can_send: true, launch_commands: ['claude']};

test('on a terminal agent a command that opens a menu is sent, and the Terminal opens after it', async () => {
  const catalog = agentTerminalView.catalog([{name: '/model', where: 'unavailable'}, {name: '/cost', where: 'unavailable'}, ...CLAUDE.filter(item => item.where === 'chat')]);
  for (const [draft, opens] of [['/model', true], ['/model sonnet', false], ['/cost', true], ['/compact', false], ['plain words', false]]) {
    const chat = composer({session: claudeTerminal, catalog, draft, terminals: true});
    await chat.submit(draft);
    assert.equal(chat.calls.admitted.length, 1, draft);
    assert.equal(chat.calls.banners.filter(Boolean).length, 0, `${draft} is not refused`);
    assert.equal(chat.calls.terminal, opens ? 1 : 0, draft);
    assert.equal(chat.calls.toasts.length, opens ? 1 : 0, draft);
    if (opens) assert.match(chat.calls.toasts[0], /^Finish \/(model|cost) in Ada’s Terminal\.$/);
  }
});

test('a managed agent never opens a Terminal, even when the module is present', async () => {
  for (const draft of ['/model', '/cost', '/compact']) {
    const chat = composer({session: claudeManaged, catalog: [{name: '/model', where: 'terminal'}, {name: '/cost', where: 'terminal'}, {name: '/compact', where: 'chat'}], draft, terminals: true});
    await chat.submit(draft);
    assert.equal(chat.calls.admitted.length, 1, draft);
    assert.equal(chat.calls.terminal, 0, draft);
    assert.deepEqual(chat.calls.toasts, [], draft);
  }
});

test('a terminal agent that is not running refuses with the terminal sentence and reloads', async () => {
  const chat = composer({session: claudeTerminal, catalog: [], draft: 'hello', refuse: 'terminal_offline', terminals: true});
  await chat.submit('hello');
  assert.ok(GLOBAL_CHAT_REFUSALS.has('terminal_offline'));
  assert.equal(chat.sends.size, 0, 'a refusal stores nothing, so its request is dropped');
  assert.equal(chat.view.getDraft(), 'hello');
});
