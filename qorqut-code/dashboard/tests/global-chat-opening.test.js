'use strict';
// node --test dashboard/tests/global-chat-opening.test.js
// The owner's message to a sleeping or off agent: it is in the conversation at once, comes back to the composer when the open fails,
// is never shown twice, and a file sent to a sleeping agent goes the same way (js/global-chat.js `opening`, `openingBubble`, `submit`).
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
const compactionAttemptSource = between('  const COMPACTION_PIN_RACE =', '  function takeInput(item)');
const openingSource = between('  const opening = {', '  let freshChoice = null;');
const bubbleSource = between('  function openingBubble(delivered) {', '  function presentReceipts');
const stateSource = between('const GLOBAL_CHAT_INPUT_STATE = {', '// The expanded text');
const entrySource = between('  const presentEntry = entry =>', '  const isAgentMessage');
const line = pattern => source.match(pattern)[0];
// The delivered inputs a stream event or a reload reads (`inputs`), and the receipts built from them: the pending bubble has to give way
// to the row of the same request key.
const receiptsSource = [line(/^const GLOBAL_CHAT_ECHO_SLACK = .*;$/m), line(/^const globalChatText = .*;$/m),
  between('const globalChatKey = ', 'function globalChatReadable'), between('const GLOBAL_CHAT_INPUT_LABEL = ', 'const globalChatBase'),
  between('  function inputVisible(item, noticeIds) {', '  // ---- session status')].join('\n');
const globalChatText = text => String(text ?? '').replace(/\r\n/g, '\n').trimEnd();

const asleep = {provider: 'claude', can_send: true, binding: null, state: 'offline', managed: {open: false, off: false, phase: 'idle'}};
const off = {...asleep, managed: {open: false, off: true, phase: 'idle'}};
const SCOPE = 'agent-1\nmanaged';

function chat({session = asleep, files = [], admit, upload, binding = 'binding-9999', stateCompaction = null,
  acceptedMemory = new Map(), heldMemory = new Map(), draft = 'hello'}) {
  const calls = {admitted: [], uploads: [], stateReads: 0, banners: [], accepted: []};
  const opened = new Map(), sends = new Map(), inflight = new Map(), drafts = new Map([[SCOPE, draft]]), fileStore = new Map([[SCOPE, files]]);
  const entries = new Map();
  const accepted = acceptedMemory, hidden = new Set(), resends = new Map();
  const view = {draft, getDraft: () => view.draft, setDraft: v => { view.draft = v; }, scrollToBottom() {}};
  const state = {composerScope: SCOPE, session};
  const make = new Function('GLOBAL_CHAT_OPENING', 'GLOBAL_CHAT_INFLIGHT', 'agentId', 'agentRuntime', 'session', 'composerScope', 'GLOBAL_CHAT_DRAFTS', 'view', 'live', 'coreData', 'api', 'stateUrl', 'reads',
    'globalChatText', 'entries', 'GLOBAL_CHAT_INPUT_STATE',
    `${stateSource.replace('const GLOBAL_CHAT_INPUT_STATE', 'const UNUSED')}; ${openingSource}; ${bubbleSource}; return {opening, openingBubble};`);
  const receipts = new Function('GLOBAL_CHAT_ACCEPTED', 'GLOBAL_CHAT_HIDDEN', 'GLOBAL_CHAT_RESENDS', 'GLOBAL_CHAT_OPENING', 'GLOBAL_CHAT_HELD', 'agentId', 'label', 'entries', 'initialSession',
    `${receiptsSource}
    let session = initialSession, conversation = null, inputs = [], held = [], shownInputs = [], hasLocal = false;
    const canSend = () => !!session?.can_send || session?.compaction != null;
    const viewedKey = () => globalChatKey(conversation);
    const liveBinding = () => session?.binding || null;
    const viewingLive = () => !!liveBinding() && globalChatKey(liveBinding()) === viewedKey();
    return {presentInputs, openingBubble, setInputs(list) { inputs = list; }, setHeld(list) { held = list; list.forEach(rememberHeld); }, setConversation(next) { conversation = next; },
      takeHeld(item) { rememberHeld(item); held = [item, ...held.filter(old => old.id !== item.id && old.idempotency_key !== item.idempotency_key)]; },
      takeInput(item) { inputs = [item, ...inputs.filter(old => old.id !== item.id)]; }};`);
  const bubbleParts = receipts(accepted, hidden, resends, opened, heldMemory, 'agent-1', 'Ada', entries, session);
  const api = async (url, request) => {
    if (request?.method === 'POST') {
      calls.uploads.push({url, headers: request.headers});
      return {data: upload ? upload(url, request) : {reference: '[file saved]'}};
    }
    calls.stateReads++;
    return {data: {session: {binding: binding ? {binding_id: binding} : null, ...(stateCompaction ? {compaction: stateCompaction} : {})}}};
  };
  const states = new Function(`${stateSource}; return GLOBAL_CHAT_INPUT_STATE;`)();
  const parts = make(opened, inflight, 'agent-1', agentRuntime, session, SCOPE, drafts, view, () => true, r => r.data, api, () => '/state', {signal: null}, globalChatText, entries, states);
  const names = ['composerScope', 'selectedFiles', 'canSend', 'session', 'slashCommands', 'commandCatalog', 'label', 'showBanner', 'GLOBAL_CHAT_SENDS', 'GLOBAL_CHAT_INFLIGHT',
    'GLOBAL_CHAT_DRAFTS', 'GLOBAL_CHAT_FILES', 'GLOBAL_CHAT_MAX', 'GLOBAL_CHAT_REFUSALS', 'liveBinding', 'newRequestId', 'newestPosition', 'api', 'base', 'stateUrl', 'reads', 'coreData', 'admit',
    'globalChatAccept', 'live', 'view', 'takeInput', 'takeHeld', 'load', 'paintSession', 'refusalText', 'opening', 'agentRuntime'];
  const submit = new Function(...names, `${compactionAttemptSource}; ${submitSource}; return submit;`)(SCOPE, () => fileStore.get(SCOPE) || [], () => true, session, slashCommands, () => [], 'Ada',
    t => calls.banners.push(t), sends, inflight, drafts, fileStore, 17000, new Set(['session_closed', 'open_timeout', 'driver_unavailable']), () => null, () => 'request-1', () => 3, api, '/chat', () => '/state', {signal: null}, r => r.data,
    async (text, key, pin) => { calls.admitted.push([text, key, pin]); return admit(text, key, pin); },
    (...a) => calls.accepted.push(a), () => true, view, item => bubbleParts.takeInput(item), item => bubbleParts.takeHeld(item),
    () => {}, () => {}, p => p.code, parts.opening, agentRuntime);
  return {...parts, ...bubbleParts, submit, calls, view, drafts, entries, sends, opened, heldMemory, state};
}
const later = () => new Promise(resolve => setImmediate(resolve));
const ok = async () => ({input: {id: 'input-1', state: 'waiting', created_at: '2026-11-19T10:00:00Z'}});
// A delivered owner input as the state page returns it (`native_chat/store.py:input_view`): the request key is what makes it the same message.
const CONVERSATION = {provider: 'claude', conversation_id: 'conversation-1'};
const inputRow = (state, text = 'hello', key = 'request-1') => ({id: 'input-1', kind: 'input', sequence: 9, origin: 'owner', input_type: 'chat', state, body: text,
  idempotency_key: key, binding: CONVERSATION, created_at: '2026-12-12T01:29:00Z'});

test('a message to a sleeping or off agent is a pending bubble at once, the composer is empty meanwhile, and it turns into the accepted bubble', async () => {
  for (const session of [asleep, off]) {
    let release;
    const c = chat({session, admit: () => new Promise(resolve => { release = () => resolve(ok()); })});
    const sending = c.submit('hello');
    await later();
    assert.equal(c.opened.has('agent-1'), true);
    assert.equal(c.view.getDraft(), '', 'the composer is cleared, not filled twice');
    const [bubble] = c.openingBubble();
    assert.equal(bubble.model.text, 'hello');
    assert.equal(bubble.model.speaker, 'user');
    assert.equal(bubble.model.state, 'submitting');
    assert.equal(bubble.model.stateLabel, 'Sending…');
    assert.equal(c.openingBubble().length, 1);
    release(); await sending;
    assert.equal(c.opened.has('agent-1'), false);
    assert.deepEqual(c.openingBubble(), []);
    assert.equal(c.calls.accepted.length, 1);
    assert.deepEqual(c.calls.banners, ['']);
    assert.equal(c.view.getDraft(), '');
  }
});

test('a failed open puts the message back in the composer with the refusal, and nothing stays shown', async () => {
  const c = chat({admit: async () => { throw Object.assign(new Error('x'), {code: 'driver_unavailable'}); }});
  await c.submit('hello');
  assert.equal(c.view.getDraft(), 'hello');
  assert.equal(c.drafts.get(SCOPE), 'hello');
  assert.deepEqual(c.openingBubble(), []);
  assert.equal(c.opened.size, 0);
  assert.match(c.calls.banners.at(-1), /driver_unavailable|Couldn|Claude/);
  assert.equal(c.calls.accepted.length, 0);
});

test('a "still starting" refusal also restores the text and keeps the request key for the retry', async () => {
  const c = chat({admit: async () => { throw Object.assign(new Error('x'), {code: 'open_timeout', keepAttempt: true}); }});
  await c.submit('hello');
  assert.equal(c.view.getDraft(), 'hello');
  assert.equal(c.sends.get(SCOPE).key, 'request-1');
});

test('text typed while the session opens is kept, with the failed text ahead of it', async () => {
  let fail;
  const c = chat({admit: () => new Promise((_, reject) => { fail = () => reject(Object.assign(new Error('x'), {code: 'driver_unavailable'})); })});
  const sending = c.submit('hello');
  await later();
  c.view.setDraft('and also');
  fail(); await sending;
  assert.equal(c.view.getDraft(), 'hello\nand also');
});

test('once the session runs, the composer is free while the opening message is still being confirmed, and what is sent then goes after it', async () => {
  const session = {...asleep, managed: {...asleep.managed}};
  let release;
  const c = chat({session, admit: text => text === 'hello' ? new Promise(resolve => { release = () => resolve(ok()); }) : ok()});
  const first = c.submit('hello');
  await later();
  assert.equal(c.opening.holds(), true, 'while the session is still closed, the composer waits');
  await c.submit('too early');
  assert.deepEqual(c.calls.admitted.map(item => item[0]), ['hello'], 'nothing is sent while the session is still starting');
  session.managed.open = true;
  assert.equal(c.opening.holds(), false);
  assert.equal(c.opening.busy(SCOPE), false, 'the opening request no longer holds Send once the session runs');
  c.view.setDraft('and also');
  const second = c.submit('and also');
  await later();
  assert.deepEqual(c.calls.admitted.map(item => item[0]), ['hello'], 'the second message waits for the first');
  assert.equal(c.opening.busy(SCOPE), true, 'a third send waits too');
  release(); await first; await second;
  assert.deepEqual(c.calls.admitted.map(item => item[0]), ['hello', 'and also']);
  assert.equal(c.opened.size, 0);
  assert.equal(c.opening.busy(SCOPE), false);
  assert.equal(c.view.getDraft(), '');
});

test('when the opening message fails after the session came up, the message that waited for it is not sent and both texts are back', async () => {
  const session = {...asleep, managed: {...asleep.managed}};
  let fail;
  const c = chat({session, admit: text => text === 'hello'
    ? new Promise((_, reject) => { fail = () => reject(Object.assign(new Error('x'), {code: 'driver_unavailable'})); }) : ok()});
  const first = c.submit('hello');
  await later();
  session.managed.open = true;
  c.view.setDraft('and also');
  const second = c.submit('and also');
  await later();
  fail(); await first; await second;
  assert.deepEqual(c.calls.admitted.map(item => item[0]), ['hello']);
  assert.equal(c.view.getDraft(), 'hello\nand also');
  assert.equal(c.opening.busy(SCOPE), false);
});

test('the bubble is hidden the moment the transcript already holds the message, so it is never shown twice', async () => {
  let release;
  const c = chat({admit: () => new Promise(resolve => { release = () => resolve(ok()); })});
  const sending = c.submit('hello');
  await later();
  assert.equal(c.openingBubble().length, 1);
  c.entries.set('e1', {id: 'e1', speaker: 'agent', text: 'hello', position: 9, timestamp: new Date().toISOString()});
  assert.equal(c.openingBubble().length, 1, 'an agent entry with the same text is not the owner’s message');
  c.entries.set('e0', {id: 'e0', speaker: 'user', text: 'hello', position: 2, timestamp: new Date().toISOString()});
  assert.equal(c.openingBubble().length, 1, 'an older owner entry is not this message');
  c.entries.set('e2', {id: 'e2', speaker: 'user', text: 'hello', position: 10, timestamp: new Date().toISOString()});
  assert.equal(c.openingBubble().length, 0);
  release(); await sending;
});

// The input record can reach the page before the POST answer does (the server was slow, or the browser lost the answer): the stream
// event reads the state page, whose `inputs` already hold the delivered row. The row and the pending bubble are one message.
test('a slow send is one bubble: the delivered input row replaces the pending bubble while the answer is still on its way', async () => {
  const session = {...asleep, managed: {...asleep.managed}};
  let release;
  const c = chat({session, admit: () => new Promise(resolve => { release = () => resolve({input: inputRow('waiting')}); })});
  const sending = c.submit('hello');
  await later();
  assert.deepEqual(c.presentInputs().map(row => [row.key, row.stateLabel]), [['opening-agent-1', 'Sending…']]);
  // The session comes up, and the state read the stream event starts brings the row of the same request key.
  session.managed.open = true;
  c.setConversation(CONVERSATION);
  c.setInputs([inputRow('submitting')]);
  assert.deepEqual(c.presentInputs().map(row => row.key), ['input-1'], 'one message, one bubble');
  release(); await sending;
  assert.deepEqual(c.presentInputs().map(row => row.key), ['input-1'], 'the answer that arrives later adds no second bubble');
});

test('a retry after an unconfirmed send keeps its key and stays one bubble: the delivered row is already on screen', async () => {
  const session = {...asleep, managed: {...asleep.managed}};
  const attempts = [];
  const c = chat({session, admit: () => new Promise((resolve, reject) => attempts.push({resolve, reject}))});
  const first = c.submit('hello');
  await later();
  assert.equal(c.sends.get(SCOPE).key, 'request-1');
  // The server did take the message: its row stands in the closed session's conversation while the answer is lost.
  c.setConversation(CONVERSATION);
  c.setInputs([inputRow('waiting')]);
  attempts[0].reject(new Error('connection lost'));
  await first;
  assert.equal(c.calls.banners.at(-1), "Couldn't confirm that your message arrived.");
  assert.equal(c.view.getDraft(), 'hello', 'the text is back, so the owner sends the same message again');
  const second = c.submit('hello');
  await later();
  assert.deepEqual(c.calls.admitted.map(item => item[1]), ['request-1', 'request-1'], 'the retry is the same request');
  assert.deepEqual(c.presentInputs().map(row => row.key), ['input-1'], 'and it adds no second bubble');
  attempts[1].resolve({input: inputRow('waiting')});
  await second;
  assert.deepEqual(c.presentInputs().map(row => row.key), ['input-1']);
});

test('a message to an open session shows no opening bubble and keeps its draft until it is accepted', async () => {
  const live = {...asleep, binding: {binding_id: 'binding-1', provider: 'claude', conversation_id: 'c'}, state: 'live', managed: {open: true, off: false, phase: 'idle'}};
  let release;
  const c = chat({session: live, admit: () => new Promise(resolve => { release = () => resolve(ok()); })});
  const sending = c.submit('hello');
  await later();
  assert.equal(c.opened.size, 0);
  assert.deepEqual(c.openingBubble(), []);
  release(); await sending;
});

test('a file for a sleeping agent is uploaded without a binding, the session that came up is read, and the message is pinned to it', async () => {
  const file = {key: 'file-1', file: {name: 'notes.txt'}};
  const c = chat({files: [file], draft: 'see this', admit: ok});
  await c.submit('see this');
  assert.equal(c.calls.uploads.length, 1);
  assert.equal('X-Chat-Binding' in c.calls.uploads[0].headers, false);
  assert.deepEqual(c.calls.admitted, [['see this\n\n[file saved]', 'request-1', 'binding-9999']]);
  assert.equal(file.savedPin, 'binding-9999', 'a retry does not upload the file again');
});

test('several files for a sleeping agent: the first opens the session, the next ones and the message name the binding that came up', async () => {
  const files = [{key: 'file-1', file: {name: 'a.txt'}}, {key: 'file-2', file: {name: 'b.txt'}}];
  const c = chat({files, draft: 'see these', admit: ok});
  await c.submit('see these');
  assert.deepEqual(c.calls.uploads.map(item => item.headers['X-Chat-Binding']), [undefined, 'binding-9999']);
  assert.deepEqual(c.calls.admitted.map(item => item[2]), ['binding-9999']);
});

test('a file alone for a sleeping agent shows its name in the pending bubble', async () => {
  const file = {key: 'file-1', file: {name: 'plan.pdf'}};
  let release;
  const c = chat({files: [file], draft: '', admit: () => new Promise(resolve => { release = () => resolve(ok()); })});
  const sending = c.submit('');
  await later(); await later();
  assert.equal(c.openingBubble()[0].model.text, 'plan.pdf');
  release(); await sending;
});

test('a file and message sent during compaction stay one bubble as they release into the transcript', async () => {
  const session = {...asleep, can_send: false, compaction: {id: 'compact-1'}, managed: {open: true, off: false, phase: 'idle'}};
  const canSendSource = between('  const canSend = () =>', '  const selectedFiles');
  const canSend = new Function('readOnly', 'pairedHost', 'session', 'viewingLive', 'finished', 'agentRuntime',
    `${canSendSource}; return canSend();`)(false, null, session, () => false, false, agentRuntime);
  assert.equal(canSend, true, 'a compaction enables Chat even when the session has no binding and cannot otherwise send');
  const file = {key: 'file-1', file: {name: 'notes.txt'}};
  const body = 'see this\n\n[file saved]';
  const held = {id: 'held-1', kind: 'held', sequence: 3, origin: 'owner', input_type: 'chat', state: 'held', reason: null,
    body, idempotency_key: 'request-1', compaction_id: 'compact-1', created_at: '2026-12-12T01:29:00Z', settled_at: null};
  const c = chat({session, files: [file], draft: 'see this', upload: () => ({reference: '[file saved]', binding_id: null, held: true}),
    admit: async (text, key, pin) => ({input: held, binding: null, created: true, held: true})});
  c.setConversation(CONVERSATION);
  await c.submit('see this');
  assert.equal(c.calls.uploads.length, 1);
  assert.equal('X-Chat-Binding' in c.calls.uploads[0].headers, false);
  assert.equal(c.calls.stateReads, 0, 'a held upload does not open or pin a session');
  assert.deepEqual(c.calls.admitted, [[body, 'request-1', null]], 'the held send omits its pin');

  const previous = {...inputRow('uncertain', 'older receipt', 'older-key'), id: 'input-older', sequence: 99};
  c.setInputs([previous]);
  const visible = () => [...c.presentInputs(), ...[...c.entries.values()].filter(entry => entry.speaker === 'user')];
  assert.deepEqual(visible().map(row => [row.key, row.text]), [['input-older', 'older receipt'], ['held:held-1', body]],
    'held sequence sorts after old conversation receipts even when the counters differ');

  c.setHeld([held]);
  c.setInputs([inputRow('submitting', body)]);
  assert.deepEqual(visible().map(row => [row.key, row.text]), [['input-1', body]], 'the receipt with the same key replaces the held bubble');

  const remount = chat({session, heldMemory: c.heldMemory});
  remount.setConversation(CONVERSATION);
  remount.setInputs([inputRow('submitted', body)]);
  const afterRemount = () => [...remount.presentInputs(), ...[...remount.entries.values()].filter(entry => entry.speaker === 'user')];
  assert.deepEqual(afterRemount().map(row => [row.key, row.text, row.stateLabel]), [['input-1', body, 'Sent']],
    'the remembered held message stays visible after remount while its submitted receipt has no transcript echo yet');

  remount.entries.set('entry-1', {id: 'entry-1', speaker: 'user', text: body, position: 10, timestamp: '2026-12-12T01:29:01Z'});
  assert.deepEqual(afterRemount().map(row => row.text), [body], 'the transcript entry replaces the submitted receipt');
  assert.equal(afterRemount().length, 1);
});

test('a pinless compaction send retries the same key with a live pin only when the compaction has ended', async () => {
  const starting = {...asleep, compaction: {id: 'compact-1'}, managed: {open: true, off: false, phase: 'idle'}};
  for (const stateCompaction of [null, {id: 'compact-1'}]) {
    let attempts = 0;
    const held = {id: 'held-1', kind: 'held', sequence: 3, origin: 'owner', input_type: 'chat', state: 'held', body: 'hello', idempotency_key: 'request-1'};
    const c = chat({session: starting, stateCompaction, admit: async (text, key) => {
      if (++attempts === 1) throw Object.assign(new Error('binding required'), {code: 'validation_error'});
      return stateCompaction ? {input: held, binding: null, created: true, held: true} : {input: inputRow('waiting', text, key)};
    }});
    await c.submit('hello');
    assert.deepEqual(c.calls.admitted, [
      ['hello', 'request-1', null],
      ['hello', 'request-1', stateCompaction ? null : 'binding-9999'],
    ]);
    assert.equal(c.calls.stateReads, 1, 'one state read decides whether to keep the pin omitted');
    if (stateCompaction) assert.equal(c.presentInputs()[0].stateLabel, 'Waiting for compaction');
  }
});

test('Attach, drop and paste follow Send: enabled whenever a message can be sent, asleep or off included', () => {
  assert.doesNotMatch(source, /filesDisabled:[^\n]*canOpen/);
  assert.match(source, /filesDisabled: !enabled \|\| sending,/);
  const onFiles = between('    onFiles: files => {', '    onAttachmentRemove');
  assert.doesNotMatch(onFiles, /canOpen/);
});

test('an entry that records a Stop is a quiet centred notice, not the owner’s message', () => {
  const globalChatNoticeLabel = () => '', globalChatMarkerOnly = () => false;
  const present = new Function('globalChatNoticeLabel', 'globalChatMarkerOnly', `${entrySource}; return presentEntry;`)(globalChatNoticeLabel, globalChatMarkerOnly);
  for (const text of ['[Request interrupted by user]', '[Request interrupted by user for tool use]', '  [Request interrupted by user]\n']) {
    const row = present({id: 'e1', speaker: 'user', text, timestamp: '2026-11-19T10:00:00Z', position: 4});
    assert.equal(row.speaker, 'notice', text);
    assert.equal(row.text, 'Stopped.');
    assert.equal(row.notice.markerOnly, false);
    assert.equal(row.notice.label, '');
  }
  for (const [speaker, text] of [['user', 'please [Request interrupted by user] ok'], ['user', 'stop'], ['agent', '[Request interrupted by user]']]) {
    assert.equal(present({id: 'e2', speaker, text, position: 5}).speaker, speaker, text);
  }
});

test('the question card never covers the last message: the end of the list is read before the card appears and kept after the repaint', () => {
  const paint = between('  function paint(patch = {}, scroll', '  const paintEntries');
  const read = paint.indexOf('view?.isAtBottom'), sync = paint.indexOf('syncManaged('), render = paint.indexOf('view.render('), keep = paint.indexOf('view.scrollToBottom()');
  assert.ok(read > 0 && read < sync && sync < render && render < keep, 'read the position, show the card, repaint, then keep the end in view');
  const css = fs.readFileSync(path.join(__dirname, '../css/managed-chat.css'), 'utf8');
  assert.match(css, /\.mchat-card \{[^}]*max-height: 45vh/);
  assert.match(css, /\.mchat-card-body \{[^}]*overflow-y: auto/);
  const card = agentRuntime.cardHtml({request_id: 'r1', questions: [{question: 'Q?', options: ['a']}]}, 'Ada');
  assert.match(card, /<div class="mchat-card-body">[\s\S]*<\/div>\s*<p class="mchat-card-error"/);
  assert.match(card, /data-answer="submit"/);
});
