'use strict';
// The expert session's chat on the left: Ordubashy's chat is replaced by the session's, fed by the expert chat routes.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {openChatInput} = require('./chat-input');
const vm = require('node:vm');
let chromium;
try { ({chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright')); } catch (_) { /* Browser checks are optional. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const root = path.join(__dirname, '..');
const read = file => fs.readFileSync(path.join(root, file), 'utf8');
const script = () => read('js/expert-chat.js');

// The routes, the bodies and the presentation fields are plain functions, so they are read without a page.
function context() { return vm.createContext({window: {}}); }

test('the routes, the send body and the retried key are the ones HTTP.md names', () => {
  const loaded = context();
  vm.runInContext(script(), loaded);
  assert.deepEqual({...loaded.xcRoutes('abc234')}, {
    base: '/root/expert-agents/sessions/abc234',
    chat: '/root/expert-agents/sessions/abc234/chat',
    history: '/root/expert-agents/sessions/abc234/chat/history',
    events: '/root/expert-agents/sessions/abc234/chat/events',
    messages: '/root/expert-agents/sessions/abc234/chat/messages',
    interrupt: '/root/expert-agents/sessions/abc234/chat/interrupt',
    attachments: '/root/expert-agents/sessions/abc234/chat/attachments',
    seen: '/root/expert-agents/sessions/abc234/seen',
  });
  // A message is its text and its own key, and nothing else.
  assert.deepEqual({...loaded.xcMessageBody('Plan the quarter', 'key-1')}, {text: 'Plan the quarter', idempotency_key: 'key-1'});
  assert.deepEqual({...loaded.xcMessageBody(undefined, undefined)}, {text: '', idempotency_key: ''});
  // An attachment's answer joins the text under it, as the agent chat joins its own references.
  assert.equal(loaded.xcMessageText('Plan the quarter', ['[notes.md](</work/s1/uploads/notes.md>)']),
    'Plan the quarter\n\n[notes.md](</work/s1/uploads/notes.md>)');
  assert.equal(loaded.xcMessageText('', ['[notes.md](</work/s1/uploads/notes.md>)']), '[notes.md](</work/s1/uploads/notes.md>)');
  assert.equal(loaded.xcMessageText('Plan the quarter', []), 'Plan the quarter');
  assert.equal(loaded.xcMessageText('  ', []), '');
  // The same text sent again keeps the key it went out with; a new text takes a new one.
  let issued = 0;
  const nextKey = () => `key-${++issued}`;
  const first = loaded.xcAttempt(null, 'Plan the quarter', nextKey);
  assert.equal(first.text, 'Plan the quarter');
  assert.equal(first.key, 'key-1');
  assert.equal(first.saved.length, 0);
  assert.equal(loaded.xcAttempt(first, 'Plan the quarter', nextKey), first);
  assert.equal(first.key, 'key-1');
  const other = loaded.xcAttempt(first, 'Plan the quarter.', nextKey);
  assert.notEqual(other, first);
  assert.equal(other.key, 'key-2');
  // The same words over another file are another message: with the old key the second file would never be sent.
  const picture = loaded.xcAttempt(null, 'See this', nextKey, [{key: 'file-1'}]);
  assert.equal(loaded.xcAttempt(picture, 'See this', nextKey, [{key: 'file-1'}]), picture);
  assert.notEqual(loaded.xcAttempt(picture, 'See this', nextKey, [{key: 'file-2'}]).key, picture.key);
  assert.notEqual(loaded.xcAttempt(picture, 'See this', nextKey).key, picture.key);
});

test('a transcript entry maps onto the shared view’s fields, and only those', () => {
  const loaded = context();
  vm.runInContext(script(), loaded);
  const user = {...loaded.xcEntry({key: 'e1', kind: 'message', speaker: 'user', text: 'Hello', timestamp: '2026-12-08T10:00:00Z',
    position: 120, identity: {name: 'owner'}, partial: null})};
  assert.deepEqual(user, {key: 'e1', speaker: 'user', text: 'Hello', timestamp: '2026-12-08T10:00:00Z', partial: false, position: 120});
  const reply = {...loaded.xcEntry({key: 'e2', kind: 'message', speaker: 'agent', text: 'Here is the plan.', timestamp: '2026-12-08T10:00:09Z', position: 240, partial: false})};
  assert.deepEqual(reply, {key: 'e2', speaker: 'agent', text: 'Here is the plan.', timestamp: '2026-12-08T10:00:09Z', partial: false, position: 240});
  // A mid-work line keeps its chip; a notice keeps its speaker; anything else is agent prose.
  assert.equal(loaded.xcEntry({key: 'e3', speaker: 'agent', text: 'Working…', partial: true}).partial, true);
  assert.equal(loaded.xcEntry({key: 'e4', speaker: 'notice', text: 'Stopped.'}).speaker, 'notice');
  assert.equal(loaded.xcEntry({key: 'e5', speaker: 'system', text: 'x'}).speaker, 'agent');
  // A page the transcript says nothing about is not a finished reply, and no field invents one.
  const bare = {...loaded.xcEntry({key: 'e6'})};
  assert.deepEqual(bare, {key: 'e6', speaker: 'agent', text: '', timestamp: null, partial: false, position: null});
  // The read mark covers the newest reply that ended a turn, never a mid-work line or the owner's own message.
  assert.equal(loaded.xcNewestReply([{key: 'a', speaker: 'agent', partial: false}, {key: 'b', speaker: 'user', partial: false},
    {key: 'c', speaker: 'agent', partial: true}, {key: 'd', speaker: 'agent', partial: null}]), 'a');
  assert.equal(loaded.xcNewestReply([{key: 'a', speaker: 'agent', partial: false}, {key: 'b', speaker: 'agent', partial: false}]), 'b');
  assert.equal(loaded.xcNewestReply([{key: 'c', speaker: 'agent', partial: true}]), '');
  assert.equal(loaded.xcNewestReply([]), '');
});

test('the reply a chat marked seen is remembered, so opening the chat again does not mark it twice', () => {
  const loaded = context();
  vm.runInContext(script(), loaded);
  assert.equal(loaded.xcSeenReply('s1'), '');
  loaded.xcRememberSeen('s1', 'r1');
  assert.equal(loaded.xcSeenReply('s1'), 'r1');
  // A newer reply is a new mark; an empty key marks nothing.
  loaded.xcRememberSeen('s1', 'r2');
  assert.equal(loaded.xcSeenReply('s1'), 'r2');
  loaded.xcRememberSeen('s1', '');
  assert.equal(loaded.xcSeenReply('s1'), 'r2');
  assert.equal(loaded.xcSeenReply('s2'), '');
});

test('the page loads the chat after the tab that calls it, and styles its head', () => {
  const html = read('index.html');
  assert.ok(html.includes('/js/expert-chat.js'));
  assert.ok(html.indexOf('/js/expert-agents.js') < html.indexOf('/js/expert-chat.js'));
  const css = read('css/expert-agents.css');
  for (const rule of ['.xchat {', '.xchat-head {', '.xchat-name {', '.xchat-class {', '.xchat-feed {']) assert.ok(css.includes(rule), rule);
});

test('the chat’s head keeps clear of the app’s logo button in the page’s own shell', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser, {shell: true});
    await page.evaluate(() => expertAgentsOpenChat({id: 's1', class: 'business-planner', name: 'Growth plan'}));
    await page.locator('.xchat .xchat-name').waitFor();
    const box = await page.evaluate(() => {
      const button = document.querySelector('[data-agent-nav-trigger]').getBoundingClientRect();
      const name = document.querySelector('.xchat .xchat-name').getBoundingClientRect();
      return {buttonLeft: button.left, buttonRight: button.right, buttonWidth: button.width, nameLeft: name.left};
    });
    // The logo button is the workspace shell's fixed mark at the top left (css/agent-workspace.css); the session's name is
    // measured against its own box, not against the padding rule that was meant to make room for it.
    assert.ok(box.buttonLeft > 0 && box.buttonWidth >= 44, JSON.stringify(box));
    assert.ok(box.nameLeft >= box.buttonRight,
      `the head's text starts at ${box.nameLeft}px, the logo button ends at ${box.buttonRight}px`);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a reply that arrived before the chat was opened is marked seen once, and the row’s dot goes at once', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser, {screen: true});
    await page.locator('.xa-row[data-id="s1"][data-unread="true"]').waitFor();
    // The owner clicks the row: the session's chat opens on the reply that arrived while he was elsewhere.
    await page.click('.xa-row[data-id="s1"] .ntrttl');
    await page.locator('.xchat .gchat-agent', {hasText: 'What should we plan?'}).waitFor();
    // One seen for that session, and the screen reads its rows again because of it: the dot goes at once, not at its poll.
    await page.waitForFunction(() => window.requests.filter(([method, url]) =>
      method === 'POST' && url === '/root/expert-agents/sessions/s1/seen').length === 1);
    await page.waitForFunction(() => !document.querySelector('.xa-row[data-id="s1"]').hasAttribute('data-unread'));
    // The screen read its rows again because of the mark; its own poll is ten seconds away.
    const refresh = await page.evaluate(() => {
      const seen = window.requests.findIndex(([method, url]) => method === 'POST' && url === '/root/expert-agents/sessions/s1/seen');
      const read = window.requests.findIndex(([method, url], index) => index > seen && method === 'GET' && url === '/root/expert-agents/sessions');
      return {seen, read};
    });
    assert.ok(refresh.read > refresh.seen, JSON.stringify(refresh));

    // Closed and opened again with no newer reply: the same reply is not marked a second time.
    await page.evaluate(() => expertAgentsCloseChat());
    await page.locator('#global-agent-chat [data-global-chat="agent-1"] .gchat-msg').first().waitFor();
    await page.evaluate(() => { window.requests.splice(0); });
    // A second click on the same row within half a second renames it, so the chat is opened by a click after that.
    await page.waitForTimeout(600);
    await page.click('.xa-row[data-id="s1"] .ntrttl');
    await page.locator('.xchat .gchat-agent').first().waitFor();
    await page.waitForTimeout(700);
    assert.equal(await page.evaluate(() => window.requests.filter(([method, url]) =>
      method === 'POST' && url === '/root/expert-agents/sessions/s1/seen').length), 0);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

// ----------------------------------------------------------------------------------------------------------------------
// One page with Ordubashy's chat mounted in the left column and a stub of the expert routes behind it. ``shell`` builds the
// page's own workspace around the column, with the logo button (the agent menu's mark) fixed at the top left over it;
// ``screen`` mounts the Expert agents tab beside it, so its rows and their unread dots are the real ones.
async function fixture(browser, {shell = false, screen = false} = {}) {
  const page = await browser.newPage({viewport: {width: 1000, height: 800}});
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  if (shell) {
    await page.setContent(`<body class="agent-workspace-app" style="margin:0">
      <div class="split global-agents agsplit agent-nav-overlay-mode" style="display:flex;height:700px">
        <button type="button" class="quiet agent-nav-trigger" data-agent-nav-trigger aria-label="Agent navigation">Q</button>
        <section class="global-agent-session" aria-label="Agent session"><div class="chat agentchat" id="global-agent-chat" style="display:flex;flex-direction:column;height:700px;width:800px"></div></section>
      </div></body>`);
  } else if (screen) {
    await page.setContent(`<body style="margin:0"><div style="display:flex;height:700px">
      <section class="global-agent-session" aria-label="Agent session"><div class="chat agentchat" id="global-agent-chat" style="display:flex;flex-direction:column;height:700px;width:650px;padding:0"></div></section>
      <aside class="tasks agpad" id="agpad" style="display:flex;flex-direction:column;height:700px;width:350px"><div class="tbody" id="agpad-body" style="flex:1;min-height:0"></div></aside>
    </div></body>`);
  } else {
    await page.setContent('<body style="margin:0"><div class="chat agentchat" id="global-agent-chat" style="display:flex;flex-direction:column;height:700px;width:800px;padding:0"></div></body>');
  }
  // The thread head the session's chat head copies, for the computed sizes the tests read. Hidden: not laid out.
  await page.evaluate(() => document.body.insertAdjacentHTML('beforeend', `<div id="xc-refs" hidden>
    <div class="gchat-takeover"><div class="gchat-takeover-head">
      <span class="gchat-takeover-title" data-ref="title">Thread</span>
      <button class="btn-line btn-sm gchat-thread-details" data-ref="details">Open details</button></div></div></div>`));
  const styles = shell
    ? ['app.css', 'css/global.css', 'css/agent-workspace.css', 'css/chat-view.css', 'css/global-chat.css', 'css/expert-agents.css']
    : ['app.css', 'css/chat-view.css', 'css/global-chat.css', 'css/expert-agents.css'];
  if (screen) styles.push('css/notes.css', 'css/tasks.css', 'css/agent-files.css');
  for (const file of styles) await page.addStyleTag({path: path.join(root, file)});
  await page.evaluate(screen => {
    window.esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
    window.$ = (selector, host = document) => host.querySelector(selector);
    window.identityAvatar = () => '';
    window.state = {project: 'demo'};
    window.evUrl = value => value;
    window.toast = () => {};
    window.uiFailure = error => error?.message || 'This did not work.';
    window.coreData = answer => {
      if (!answer || answer.status !== 'ok' || !answer.data) throw new Error('The stub refused this request.');
      return answer.data;
    };
    window.keys = 0;
    window.newRequestId = () => `key-${++window.keys}`;
    // The page's own icon helper (js/core.js): the top-left button draws the lightning with it while a chat is open.
    window.AICONS = {zap: '<path d="zap"/>'};
    window.aicon = name => `<svg data-icon="${name}"></svg>`;
    if (screen) {
      // The tab's own dependencies: storage, the two icon sets it reuses, and the row it lists.
      const stored = new Map();
      window.ls = (key, value) => {
        if (value === undefined) return stored.has(key) ? stored.get(key) : null;
        stored.set(key, String(value));
        return null;
      };
      window.T_VIEW_LABEL = {};
      window.T_VIEW_ICON = {};
      window.T_ORDER = ['open', 'working', 'waiting', 'done'];
      window.T_STATES = ['open', 'working', 'blocked', 'needs_input', 'waiting', 'done', 'cancelled'];
      window.T_LABEL = {open: 'Open', working: 'Working', blocked: 'Blocked', needs_input: 'Needs your input', waiting: 'Waiting',
        done: 'Done', cancelled: 'Cancelled'};
      window.ICO_PLUS = '<svg data-icon="plus"></svg>';
      window.ICO_PENCIL = '<svg data-icon="pencil"></svg>';
      window.dropdown = () => {};
      window.ctxMenu = () => {};
      window.modal = () => ({el: document.body, close() {}});
      // A session whose reply arrived while the owner was elsewhere: its row carries the unread dot.
      window.sessions = [{id: 's1', class: 'business-planner', name: 'Growth plan', summary: 'Plans the quarter with the owner.',
        state: 'open', unread: true, open: true, turn_running: false}];
    }
    // The streams the page opens; the test tells an expert chat's apart by its path.
    window.sources = [];
    window.EventSource = class extends EventTarget {
      static CLOSED = 2;
      constructor(url) { super(); this.url = url; this.closed = false; window.sources.push(this); }
      close() { this.closed = true; }
    };
    const binding = {provider: 'codex', conversation_id: 'conversation-1', binding_id: 'binding-1'};
    window.mainChat = {session: {state: 'live', can_send: true, binding}, conversation: binding,
      entries: [{id: 'entry-1', position: 1, speaker: 'agent', text: 'Main chat message', completion_sequence: 1}],
      cursor: 1, inputs: [], last_read_sequence: 0};
    // One conversation per session, grown by the stub as the test sends and replies.
    window.conversations = {
      s1: [{key: 'x0', kind: 'message', speaker: 'agent', text: 'What should we plan?', timestamp: '2026-12-08T09:00:00Z', position: 0, identity: {}, partial: false}],
      s2: [],
    };
    window.turnRunning = false;
    window.failSends = 0;
    window.busySends = 0;
    window.heldElsewhere = null;
    window.requests = [];
    window.expertStream = () => sources.filter(source => source.url.includes('/expert-agents/')).at(-1);
    window.chatState = sessionId => ({
      session: {id: sessionId, class: 'business-planner', name: sessionId === 's2' ? 'Quarterly plan' : 'Growth plan',
        state: 'open', unread: false, open: true, turn_running: window.turnRunning, elsewhere: window.heldElsewhere},
      state: 'live', provider: 'claude', conversation_id: `conversation-${sessionId}`, working: window.turnRunning,
      entries: (conversations[sessionId] || []).map(entry => ({...entry})), older: null,
    });
    // The model pill's reads (js/chat-model-picker.js), in the shapes HTTP.md and launch_options.py give them.
    window.modelOptions = client => ({client, model: null, effort: null, model_fits: true, applied: false,
      default_model: client === 'codex' ? 'gpt-6-luna' : 'opus', default_effort: 'medium',
      clients: {claude: {ready: true}, codex: {ready: true}}, suggestions: {claude: ['opus'], codex: ['gpt-6-luna']},
      session_open: false});
    window.modelCatalog = client => client === 'codex'
      ? {client, current: {model: null, effort: null, efforts: {}}, models: [{id: 'gpt-6-luna', label: 'Luna', description: '',
          efforts: ['low', 'high', 'xhigh'], default_effort: 'high', default: true, older: false, resolved: null}]}
      : {client, current: {model: null, effort: null, efforts: {}}, models: [
          {id: 'opus', label: 'Opus (recommended)', description: '', efforts: ['low', 'medium', 'high'],
            default_effort: 'medium', default: true, older: false, resolved: 'claude-opus-4'},
          {id: 'sonnet', label: 'Sonnet', description: 'Fast', efforts: ['low', 'high'], default_effort: 'low',
            default: false, older: false, resolved: 'claude-sonnet-4'}]};
    window.api = async (url, options = {}) => {
      window.requests.push([options.method || 'GET', url]);
      if (url === '/root/agents/agent-1/chat?limit=30') return {status: 'ok', data: mainChat};
      if (url === '/root/agents/agent-1/chat/options') return {status: 'ok', data: modelOptions('codex')};
      if (url === '/root/agents/agent-1/chat/models') return {status: 'ok', data: modelCatalog('codex')};
      if (url === '/root/expert-agents/sessions/s1/chat/options') return {status: 'ok', data: modelOptions('claude')};
      if (url === '/root/expert-agents/sessions/s1/chat/models') return {status: 'ok', data: modelCatalog('claude')};
      if (url === '/root/expert-agents/classes')
        return {status: 'ok', data: {classes: [{id: 'business-planner', title: 'Business planner'}], refused: [], providers: [], default_provider: 'claude'}};
      if (screen && url === '/root/expert-agents/sessions')
        return {status: 'ok', data: {sessions: sessions.map(row => ({...row}))}};
      if (screen && url.startsWith('/root/files/directory?'))
        return {status: 'ok', data: {entries: [], total: 0, next_cursor: null}};
      const chat = /^\/root\/expert-agents\/sessions\/([^/]+)\/chat\?limit=30$/.exec(url);
      if (chat) return {status: 'ok', data: chatState(chat[1])};
      if (url === '/root/expert-agents/sessions/s1/chat/attachments') {
        return {status: 'ok', data: {name: 'notes.md', size: 7, path: '/work/s1/uploads/notes.md', url: '/files/view?path=x',
          reference: '[notes.md](</work/s1/uploads/notes.md>)'}};
      }
      throw new Error('Unexpected read: ' + url);
    };
    window.post = async (url, body) => {
      window.requests.push(['POST', url, body]);
      const messages = /^\/root\/expert-agents\/sessions\/([^/]+)\/chat\/messages$/.exec(url);
      if (messages) {
        // A lost answer: the request went out and nothing came back.
        if (window.failSends > 0) {
          window.failSends -= 1;
          const error = new Error('The reply to your message was lost.');
          error.code = 'network_unavailable';
          throw error;
        }
        // Another client is answering the conversation: the route refuses to take it over for now.
        if (window.busySends > 0) {
          window.busySends -= 1;
          const error = new Error('This session is answering in the Claude app.');
          error.code = 'busy_elsewhere';
          error.details = {app: 'claude-app'};
          error.serverMessage = error.message;
          throw error;
        }
        conversations[messages[1]].push({key: `u${conversations[messages[1]].length}`, kind: 'message', speaker: 'user',
          text: body.text, timestamp: '2026-12-08T09:01:00Z', position: conversations[messages[1]].length, identity: {}, partial: false});
        return {status: 'ok', data: {...chatState(messages[1]), message_uuid: 'm1', created: false}};
      }
      // The pill's write: the session keeps the choice on its own row, and a value set reaches an open host at once.
      if (url === '/root/expert-agents/sessions/s1/chat/options')
        return {status: 'ok', data: {...modelOptions('claude'), ...body, applied: true}};
      const marked = /^\/root\/expert-agents\/sessions\/([^/]+)\/seen$/.exec(url);
      if (marked) {
        // The route answers with the row, which no longer carries the dot.
        const row = (window.sessions || []).find(item => item.id === marked[1]);
        if (row) row.unread = false;
        return {status: 'ok', data: {...row, unread: false}};
      }
      if (url === '/root/expert-agents/sessions/s1/chat/interrupt') {
        window.turnRunning = false;
        return {status: 'ok', data: {stopped: true, working: false}};
      }
      throw new Error('Unexpected write: ' + url);
    };
  }, screen);
  const scripts = ['feedback', 'safe-links', 'chat-view', 'slash-commands', 'agent-runtime', 'global-chat', 'chat-model-picker'];
  // The screen's work folder reuses the Explorer's tree/reader divider (`agentSplitMount`).
  if (screen) scripts.push('agent-files', 'agent-explorer', 'expert-agents');
  scripts.push('expert-chat');
  for (const file of scripts) await page.addScriptTag({path: path.join(root, 'js', file + '.js')});
  await page.evaluate(() => { window.controller = mountAgentView(document.querySelector('#global-agent-chat'), {agent_id: 'agent-1', name: 'Demo'}, {isCurrent: () => true}); });
  await page.locator('#global-agent-chat .gchat-msg').first().waitFor();
  if (screen) {
    await page.evaluate(() => {
      window.p = {workspaceRole: 'ordubashy', el: document.querySelector('#agpad'), view: 'expert_agents'};
      expertAgentsMount(p);
    });
    await page.locator('.xa-row').first().waitFor();
  }
  return {page, errors};
}

const expertBodies = page => page.evaluate(() => window.requests.filter(([method, url]) => method === 'POST' && url.includes('/expert-agents/'))
  .map(([method, url, body]) => ({url, body})));

test('the model and effort pill sits in the session’s composer and its choice goes to the session’s own options route', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await page.evaluate(s => expertAgentsOpenChat(s), {id: 's1', class: 'business-planner', name: 'Growth plan', state: 'open'});
    await page.locator('.xchat .gchat-model').waitFor();
    // The composer (and with it the pill) is tucked away until the pointer is over the chat, as on the agent chat's own.
    await page.hover('.xchat .gchat-log');
    // The pill names the model and effort in use, never "Default": with nothing chosen, the client's own are shown.
    assert.equal((await page.locator('.xchat .gchat-model').innerText()).replace(/\s+/g, ' ').trim(), 'Opus · Medium');
    // The menu is the shared one (js/chat-model-picker.js): the client's own models, with its older versions folded away.
    await page.click('.xchat .gchat-model');
    await page.locator('.xchat .gchat-model-menu').waitFor();
    assert.ok(await page.locator('.xchat .gchat-model-menu button[data-model="sonnet"]').isVisible());
    await page.click('.xchat .gchat-model-menu button[data-model="sonnet"]');
    // The choice is the model alone, on this session's own route: its client never changes.
    await page.waitForFunction(() => window.requests.some(([method, url]) =>
      method === 'POST' && url === '/root/expert-agents/sessions/s1/chat/options'));
    const posted = await page.evaluate(() => window.requests.find(([method, url]) =>
      method === 'POST' && url === '/root/expert-agents/sessions/s1/chat/options')[2]);
    assert.deepEqual(posted, {model: 'sonnet'});
    // The open session took it at once, so the menu says it applies from the next message.
    await page.locator('.xchat .gchat-model-note', {hasText: 'Applies from the next message.'}).waitFor();
    // And the pill then names the chosen model.
    await page.waitForFunction(() => document.querySelector('.xchat .gchat-model')?.textContent.includes('Sonnet'));
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a session’s chat replaces Ordubashy’s on the left, sends with its key, shows the reply and gives the chat back', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    const session = {id: 's1', class: 'business-planner', name: 'Growth plan', state: 'open'};
    // The main chat's own node, kept for the return.
    await page.evaluate(() => { window.mainNode = document.querySelector('#global-agent-chat [data-global-chat]'); });
    assert.equal(await page.evaluate(s => expertAgentsOpenChat(s), session), true);
    await page.locator('.xchat').waitFor();

    // One chat visible, never two: the main chat keeps its node and its state, off-screen.
    assert.equal(await page.locator('#global-agent-chat .xchat').count(), 1);
    assert.equal(await page.evaluate(() => mainNode.isConnected), false);
    // Its head names the session and its class.
    assert.equal(await page.locator('.xchat .xchat-name').textContent(), 'Growth plan');
    await page.waitForFunction(() => document.querySelector('.xchat .xchat-class')?.textContent === 'Business planner');
    // The conversation is the session's, from its own route.
    assert.match(await page.locator('.xchat .gchat-log').textContent(), /What should we plan\?/);
    assert.ok(await page.evaluate(() => requests.some(([, url]) => url === '/root/expert-agents/sessions/s1/chat?limit=30')));

    // Opened twice: the same chat, nothing rebuilt.
    const first = await page.evaluate(() => { const node = document.querySelector('.xchat'); expertAgentsOpenChat({id: 's1'}); return node === document.querySelector('.xchat'); });
    assert.equal(first, true);

    // A send carries a key of its own and shows at once, with the box emptied; a lost answer leaves it "Not sent" with
    // Resend, which goes again with that same key and text.
    await page.evaluate(() => { window.failSends = 1; });
    await openChatInput(page, '.xchat');
    await page.locator('.xchat .gchat-composer textarea').fill('Plan the quarter');
    await page.locator('.xchat .gchat-composer textarea').press('Enter');
    await page.waitForFunction(() => requests.some(([method, url]) => method === 'POST' && url === '/root/expert-agents/sessions/s1/chat/messages'));
    assert.match(await page.locator('.xchat .gchat-banner').textContent(), /reply to your message was lost/);
    await page.locator('.xchat .gchat-pending', {hasText: 'Not sent'}).waitFor();
    assert.match(await page.locator('.xchat .gchat-pending').textContent(), /Plan the quarter/);
    assert.equal(await page.locator('.xchat .gchat-composer textarea').inputValue(), '');
    await page.locator('.xchat .gchat-pending [data-pending-action="resend"]').click();
    // Sent: the conversation shows it, and the pending copy is gone.
    await page.waitForFunction(() => document.querySelectorAll('.xchat .gchat-user').length === 1 && !document.querySelector('.xchat .gchat-pending'));
    const sends = (await expertBodies(page)).filter(item => item.url === '/root/expert-agents/sessions/s1/chat/messages');
    assert.equal(sends.length, 2);
    assert.equal(sends[0].body.text, 'Plan the quarter');
    assert.match(sends[0].body.idempotency_key, /^key-\d+$/);
    assert.equal(sends[1].body.idempotency_key, sends[0].body.idempotency_key);
    assert.equal(await page.locator('.xchat .gchat-composer textarea').inputValue(), '');

    // A reply arrives: the stream only says that something changed, and the page reads the state again.
    await page.evaluate(() => {
      conversations.s1.push({key: 'x9', kind: 'message', speaker: 'agent', text: 'Here is the plan.', timestamp: '2026-12-08T09:02:00Z', position: 9, identity: {}, partial: false});
      expertStream().dispatchEvent(new Event('changed'));
    });
    await page.locator('.xchat .gchat-agent', {hasText: 'Here is the plan.'}).waitFor();
    // The reply was on screen at the bottom, so the session's read mark covers it.
    await page.waitForFunction(() => requests.some(([method, url]) => method === 'POST' && url === '/root/expert-agents/sessions/s1/seen'));

    // Closing hands the area back the thread path's way: the main chat's node, read again.
    const reads = await page.evaluate(() => requests.filter(([, url]) => url === '/root/agents/agent-1/chat?limit=30').length);
    await page.evaluate(() => expertAgentsCloseChat());
    await page.locator('#global-agent-chat [data-global-chat="agent-1"] .gchat-msg').first().waitFor();
    // The same node as before, back in the column, and only one chat there.
    assert.equal(await page.evaluate(() => document.querySelector('#global-agent-chat [data-global-chat]') === mainNode), true);
    assert.equal(await page.evaluate(() => document.querySelectorAll('#global-agent-chat [data-global-chat]').length), 1);
    assert.equal(await page.locator('.xchat').count(), 0);
    assert.ok(await page.evaluate(count => requests.filter(([, url]) => url === '/root/agents/agent-1/chat?limit=30').length > count, reads));
    // The expert chat's stream went with it.
    assert.equal(await page.evaluate(() => sources.filter(source => source.url.includes('/expert-agents')).every(source => source.closed)), true);
    // Nothing shown: closing again is silent.
    assert.equal(await page.evaluate(() => expertAgentsCloseChat()), undefined);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('another session’s chat replaces the one shown, and Stop, an attachment and the read mark use their own routes', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await page.evaluate(() => expertAgentsOpenChat({id: 's1', class: 'business-planner', name: 'Growth plan'}));
    await page.locator('.xchat').waitFor();
    const opened = await page.evaluate(() => sources.filter(source => source.url.includes('/expert-agents')).length);

    // A click on another row swaps to that session, and the one it replaces takes its stream with it.
    await page.evaluate(() => expertAgentsOpenChat({id: 's2', class: 'business-planner', name: 'Quarterly plan'}));
    await page.waitForFunction(() => document.querySelector('.xchat')?.dataset.expertChat === 's2');
    assert.equal(await page.locator('.xchat .xchat-name').textContent(), 'Quarterly plan');
    assert.equal(await page.evaluate(() => sources.filter(source => source.url.includes('/expert-agents/sessions/s2/')).length), 1);
    assert.equal(await page.evaluate(() => sources.filter(source => source.url.includes('/expert-agents/sessions/s1/')).every(source => source.closed)), true);
    assert.ok(await page.evaluate(() => sources.filter(source => source.url.includes('/expert-agents')).length) > opened - 1);
    await page.evaluate(() => expertAgentsCloseChat());
    await page.locator('#global-agent-chat [data-global-chat="agent-1"] .gchat-msg').first().waitFor();

    // The first session again: an attachment goes to its own route and its reference joins the message.
    await page.evaluate(() => expertAgentsOpenChat({id: 's1', class: 'business-planner', name: 'Growth plan'}));
    await page.locator('.xchat').waitFor();
    await page.setInputFiles('.xchat .gchat-composer input[type="file"]', {name: 'notes.md', mimeType: 'text/markdown', buffer: Buffer.from('# Notes')});
    await page.locator('.xchat .gchat-file-card').waitFor();
    await openChatInput(page, '.xchat');
    await page.locator('.xchat .gchat-composer textarea').fill('Read this');
    await page.locator('.xchat .gchat-composer textarea').press('Enter');
    await page.waitForFunction(() => requests.some(([method, url]) => method === 'POST' && url === '/root/expert-agents/sessions/s1/chat/attachments'));
    await page.waitForFunction(() => requests.some(([method, url]) => method === 'POST' && url === '/root/expert-agents/sessions/s1/chat/messages'));
    const sent = (await expertBodies(page)).filter(item => item.url === '/root/expert-agents/sessions/s1/chat/messages').at(-1);
    assert.equal(sent.body.text, 'Read this\n\n[notes.md](</work/s1/uploads/notes.md>)');

    // Stop is offered while the session works, and uses the interrupt route with no body of its own.
    await page.evaluate(() => { window.turnRunning = true; expertStream().dispatchEvent(new Event('changed')); });
    await page.waitForFunction(() => document.querySelector('.xchat .gchat-send')?.type === 'button');
    await page.click('.xchat .gchat-send');
    await page.waitForFunction(() => requests.some(([method, url]) => method === 'POST' && url === '/root/expert-agents/sessions/s1/chat/interrupt'));
    assert.deepEqual((await expertBodies(page)).filter(item => item.url === '/root/expert-agents/sessions/s1/chat/interrupt').at(-1).body, {});

    // A reply that arrives while the owner reads further up is not marked read; coming back down is.
    await page.evaluate(() => { window.requests.splice(0); });
    await page.evaluate(() => {
      // A long enough conversation to scroll: the view is put at its top before the reply arrives.
      for (let index = 0; index < 30; index++) conversations.s1.push({key: `old${index}`, kind: 'message', speaker: 'user',
        text: `An earlier message ${index} of the conversation.`, timestamp: '2026-12-08T08:00:00Z', position: 10 + index, identity: {}, partial: false});
      conversations.s1.push({key: 'far', kind: 'message', speaker: 'agent', text: 'This one is far below.', timestamp: '2026-12-08T09:03:00Z', position: 99, identity: {}, partial: false});
      expertStream().dispatchEvent(new Event('changed'));
    });
    await page.waitForFunction(() => document.querySelector('.xchat')?.textContent.includes('This one is far below.'));
    await page.evaluate(() => { document.querySelector('.xchat .gchat-scroll').scrollTop = 0; });
    await page.waitForTimeout(600);
    assert.equal(await page.evaluate(() => requests.some(([method, url]) => method === 'POST' && url === '/root/expert-agents/sessions/s1/seen')), false);
    await page.evaluate(() => { const scroll = document.querySelector('.xchat .gchat-scroll'); scroll.scrollTop = scroll.scrollHeight; scroll.dispatchEvent(new Event('scroll')); });
    await page.waitForFunction(() => requests.some(([method, url]) => method === 'POST' && url === '/root/expert-agents/sessions/s1/seen'));
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
test('the chat’s head keeps the thread head’s own sizes', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await page.evaluate(() => expertAgentsOpenChat({id: 's1', class: 'business-planner', name: 'Growth plan'}));
    await page.locator('.xchat .xchat-name').waitFor();
    await page.waitForFunction(() => document.querySelector('.xchat .xchat-class')?.textContent === 'Business planner');
    const pairs = await page.evaluate(() => {
      const font = selector => {
        const el = document.querySelector(selector);
        if (!el) throw new Error('Missing: ' + selector);
        const s = getComputedStyle(el);
        return {size: s.fontSize, weight: s.fontWeight};
      };
      return Object.fromEntries(Object.entries({
        'the session’s name': ['.xchat .xchat-name', '[data-ref="title"]'],
        'its class': ['.xchat .xchat-class', '[data-ref="details"]'],
      }).map(([label, [ours, reference]]) => [label, {ours: font(ours), reference: font(reference)}]));
    });
    for (const [label, pair] of Object.entries(pairs)) {
      assert.equal(pair.ours.size, pair.reference.size, `${label}: font size`);
    }
    assert.equal(pairs['the session’s name'].ours.weight, pairs['the session’s name'].reference.weight, 'the session’s name: font weight');
    // "Open details" is an outlined button and as bold as every button; the class is a plain word beside the name.
    assert.equal(pairs['its class'].ours.weight, '400', 'its class: font weight');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('the top-left button shows the lightning while the session’s chat is open and the glyph again after', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser, {shell: true});
    const trigger = () => page.evaluate(() => document.querySelector('[data-agent-nav-trigger]').innerHTML);
    const icon = () => page.evaluate(() => {
      const button = document.querySelector('[data-agent-nav-trigger]');
      const svg = button.querySelector('svg');
      if (!svg) return null;
      const s = getComputedStyle(svg);
      return {zap: svg.hasAttribute('data-icon') && svg.dataset.icon === 'zap', width: s.width, height: s.height,
        color: s.color, buttonColor: getComputedStyle(button).color};
    });
    // The page draws the selected agent's glyph; the session's chat is not open yet.
    assert.equal(await trigger(), 'Q');
    assert.equal(await icon(), null);

    await page.evaluate(() => expertAgentsOpenChat({id: 's1', class: 'business-planner', name: 'Growth plan'}));
    await page.locator('.xchat').waitFor();
    // The lightning, at the size and colour the trigger gives the glyph.
    const shown = await icon();
    assert.equal(shown.zap, true, JSON.stringify(shown));
    assert.equal(shown.width, '28px', JSON.stringify(shown));
    assert.equal(shown.height, '28px', JSON.stringify(shown));
    assert.equal(shown.color, shown.buttonColor, JSON.stringify(shown));

    // Closing the chat puts the agent's glyph back.
    await page.evaluate(() => expertAgentsCloseChat());
    await page.locator('#global-agent-chat [data-global-chat="agent-1"] .gchat-msg').first().waitFor();
    assert.equal(await trigger(), 'Q');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('the unsent draft is kept per session, a sent message shows at once, and the status line follows the session’s work', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    const box = page.locator('.xchat .gchat-composer textarea');
    await page.evaluate(() => expertAgentsOpenChat({id: 's1', class: 'business-planner', name: 'Growth plan', state: 'open'}));
    await page.locator('.xchat').waitFor();
    // A draft survives closing the chat and opening it again, and stays with its own session.
    await box.fill('half a thought');
    await page.evaluate(() => expertAgentsCloseChat());
    await page.evaluate(() => expertAgentsOpenChat({id: 's2', class: 'business-planner', name: 'Quarterly plan', state: 'open'}));
    await page.locator('.xchat').waitFor();
    assert.equal(await box.inputValue(), '');
    await page.evaluate(() => expertAgentsOpenChat({id: 's1', class: 'business-planner', name: 'Growth plan', state: 'open'}));
    await page.waitForFunction(() => document.querySelector('.xchat .gchat-composer textarea')?.value === 'half a thought');

    // A send that takes long is on screen at once as "Sending…", before the server answers.
    await page.evaluate(() => {
      const original = window.post;
      window.post = async (url, body) => { if (url.endsWith('/chat/messages')) await new Promise(done => { window.release = done; }); return original(url, body); };
    });
    await box.fill('Draft the page');
    await box.press('Enter');
    await page.locator('.xchat .gchat-pending', {hasText: 'Sending…'}).waitFor();
    assert.match(await page.locator('.xchat .gchat-pending').textContent(), /Draft the page/);
    assert.equal(await box.inputValue(), '');
    assert.equal(await page.evaluate(() => xcDraft().read('s1')), '');
    await page.waitForFunction(() => typeof window.release === 'function');
    await page.evaluate(() => window.release());
    await page.waitForFunction(() => !document.querySelector('.xchat .gchat-pending')
      && [...document.querySelectorAll('.xchat .gchat-user')].some(node => /Draft the page/.test(node.textContent)));

    // While the session works, the line above the box says what it is doing; it goes when the turn ends.
    const line = page.locator('.xchat .xchat-activity');
    assert.equal(await line.isHidden(), true);
    await page.evaluate(() => {
      window.turnRunning = true;
      const state = window.chatState;
      window.chatState = id => ({...state(id), activity: 'Using context_find (qorqbot)'});
      expertStream().dispatchEvent(new Event('changed'));
    });
    await page.locator('.xchat .xchat-activity', {hasText: 'Using context_find (qorqbot)'}).waitFor();
    // The status line is the last line above the box; the line for a conversation held elsewhere sits under it, hidden.
    assert.equal(await page.evaluate(() => {
      const activity = document.querySelector('.xchat .xchat-activity'), form = document.querySelector('.xchat .gchat-composer');
      const above = [...form.parentNode.children].slice(0, [...form.parentNode.children].indexOf(form)).filter(node => !node.hidden);
      return above.at(-1) === activity;
    }), true);
    await page.evaluate(() => { window.turnRunning = false; expertStream().dispatchEvent(new Event('changed')); });
    await page.waitForFunction(() => document.querySelector('.xchat .xchat-activity')?.hidden === true);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a sent message leaves the pending list once the conversation shows it, or a minute later between turns', () => {
  const loaded = context();
  vm.runInContext(script(), loaded);
  const entries = [{speaker: 'user', text: 'hey?'}];
  const sent = {key: 'k', text: 'hey?', match: 'hey?', state: 'sent', base: 1, sentAt: 1000};
  assert.equal(loaded.xcOwnerCount(entries, ' hey? '), 1);
  assert.equal(loaded.xcPrunePending([sent], entries, false, 2000).length, 1);
  assert.equal(loaded.xcPrunePending([sent], [...entries, {speaker: 'user', text: 'hey?'}], false, 2000).length, 0);
  assert.equal(loaded.xcPrunePending([sent], entries, true, 999999).length, 1);
  assert.equal(loaded.xcPrunePending([sent], entries, false, 62000).length, 0);
  // Sending and failed messages stay until they are sent or dismissed.
  assert.equal(loaded.xcPrunePending([{...sent, state: 'sending'}, {...sent, state: 'failed'}], [], false, 1e9).length, 2);
  assert.deepEqual(JSON.parse(JSON.stringify(loaded.xcPendingItem({key: 'k', text: 't', state: 'failed'}).actions.map(a => a.key))), ['resend', 'dismiss']);
  // A message held for another client's turn says so, keeps its text, and can only be cancelled.
  const waiting = JSON.parse(JSON.stringify(loaded.xcPendingItem({key: 'k', text: 't', state: 'waiting',
    stateLabel: 'Waiting for it to finish in the terminal…'})));
  assert.equal(waiting.stateLabel, 'Waiting for it to finish in the terminal…');
  assert.equal(waiting.resendable, false);
  assert.deepEqual(waiting.actions.map(action => action.key), ['cancel']);
});

test('a message sent while another app answers the conversation waits for that turn, goes once, and can be cancelled', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await page.evaluate(() => expertAgentsOpenChat({id: 's1', class: 'business-planner', name: 'Growth plan', state: 'open'}));
    const box = page.locator('.xchat .gchat-composer textarea');
    await box.waitFor();
    // The conversation is held by the Claude app: one line above the box says where it is open.
    await page.evaluate(() => { window.heldElsewhere = {app: 'claude-app', busy: true}; expertStream().dispatchEvent(new Event('changed')); });
    await page.waitForFunction(() => !document.querySelector('.xchat .xchat-elsewhere')?.hidden);
    assert.equal(await page.locator('.xchat .xchat-elsewhere').textContent(),
      'Open in the Claude app. Your next message continues it here.');
    // That app is answering the turn, so the message waits instead of failing, and is not lost.
    await page.evaluate(() => { window.busySends = 1; });
    await box.fill('Take over now');
    await box.press('Enter');
    await page.waitForFunction(() => /Waiting for it to finish in the Claude app…/.test(document.querySelector('.xchat .gchat-pending')?.textContent || ''));
    assert.match(await page.locator('.xchat .gchat-pending').textContent(), /Take over now/);
    const sends = () => page.evaluate(() => window.requests.filter(([method, url]) => method === 'POST' && url.endsWith('/chat/messages')).length);
    assert.equal(await sends(), 1);
    // Three seconds later it goes again by itself, with the same key, and the conversation holds it once.
    await page.waitForFunction(() => window.requests.filter(([method, url]) => method === 'POST' && url.endsWith('/chat/messages')).length === 2,
      null, {timeout: 6000});
    const keys = await page.evaluate(() => window.requests.filter(([method, url]) => method === 'POST' && url.endsWith('/chat/messages')).map(([, , body]) => body.idempotency_key));
    assert.equal(keys[0], keys[1]);
    await page.waitForFunction(() => [...document.querySelectorAll('.xchat .gchat-user')].filter(node => /Take over now/.test(node.textContent)).length === 1);
    assert.equal(await page.evaluate(() => conversations.s1.filter(entry => entry.speaker === 'user').length), 1);
    // Cancel stops the next try while the chat stays open: nothing more goes out for that message.
    await page.evaluate(() => { window.busySends = 1; window.requests.splice(0); });
    await box.fill('Second try');
    await box.press('Enter');
    await page.waitForFunction(() => /Waiting for it/.test(document.querySelector('.xchat .gchat-pending')?.textContent || ''));
    await page.locator('.xchat .gchat-pending [data-pending-action="cancel"]').click();
    await page.waitForFunction(() => !document.querySelector('.xchat .gchat-pending'));
    await page.waitForTimeout(3200);
    assert.equal(await sends(), 1);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('messages waiting for another app go one at a time, in the order they were sent', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await page.evaluate(() => expertAgentsOpenChat({id: 's1', class: 'business-planner', name: 'Growth plan', state: 'open'}));
    const box = page.locator('.xchat .gchat-composer textarea');
    await box.waitFor();
    // The conversation is held by the Claude app, and the first send is refused because that app is answering it.
    await page.evaluate(() => {
      window.heldElsewhere = {app: 'claude-app', busy: true};
      window.busySends = 1;
      expertStream().dispatchEvent(new Event('changed'));
    });
    await page.waitForFunction(() => !document.querySelector('.xchat .xchat-elsewhere')?.hidden);
    await box.fill('First');
    await box.press('Enter');
    await page.waitForFunction(() => /Waiting for it to finish in the Claude app…/.test(document.querySelector('.xchat .gchat-pending')?.textContent || ''));
    // A second message typed while the first waits joins the end: it is not sent ahead of it.
    await box.fill('Second');
    await box.press('Enter');
    await page.waitForFunction(() => document.querySelectorAll('.xchat .gchat-pending[data-state="waiting"]').length === 2);
    const pendingTexts = () => page.evaluate(() =>
      [...document.querySelectorAll('.xchat .gchat-pending .gchat-text')].map(node => node.textContent));
    const sends = () => page.evaluate(() => window.requests
      .filter(([method, url]) => method === 'POST' && url.endsWith('/chat/messages'))
      .map(([, , body]) => body.text));
    assert.deepEqual(await pendingTexts(), ['First', 'Second']);
    assert.deepEqual(await sends(), ['First'], 'the second message is not sent while the first waits');
    // The first goes again three seconds after the refusal; the second follows it, never before it.
    await page.waitForFunction(() => window.conversations.s1.filter(entry => entry.speaker === 'user').length === 2,
      null, {timeout: 8000});
    assert.deepEqual(await sends(), ['First', 'First', 'Second']);
    assert.deepEqual(await page.evaluate(() =>
      conversations.s1.filter(entry => entry.speaker === 'user').map(entry => entry.text)), ['First', 'Second']);
    assert.deepEqual(await page.evaluate(() =>
      [...document.querySelectorAll('.xchat .gchat-user .gchat-text')].map(node => node.textContent)), ['First', 'Second']);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a message not sent yet is still there after its chat was closed and opened again', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    const open = id => page.evaluate(session => expertAgentsOpenChat({id: session, class: 'business-planner', name: 'Plan', state: 'open'}), id);
    const box = page.locator('.xchat .gchat-composer textarea');
    const sends = () => page.evaluate(() => window.requests
      .filter(([method, url]) => method === 'POST' && url.endsWith('/s1/chat/messages')).map(([, , body]) => body));
    await open('s1');
    await box.waitFor();
    // Refused: the box was emptied for it, so the message lives only in its "Not sent" line.
    await page.evaluate(() => { window.failSends = 1; });
    await box.fill('Not delivered');
    await box.press('Enter');
    await page.locator('.xchat .gchat-pending', {hasText: 'Not sent'}).waitFor();
    await open('s2');
    await page.waitForFunction(() => document.querySelector('.xchat')?.dataset.expertChat === 's2');
    assert.equal(await page.locator('.xchat .gchat-pending').count(), 0);
    await open('s1');
    await page.locator('.xchat .gchat-pending', {hasText: 'Not delivered'}).waitFor();
    await page.locator('.xchat .gchat-pending [data-pending-action="resend"]').click();
    await page.waitForFunction(() => conversations.s1.some(entry => entry.text === 'Not delivered')
      && !document.querySelector('.xchat .gchat-pending'));
    const tried = await sends();
    assert.equal(tried.length, 2);
    assert.equal(tried[0].idempotency_key, tried[1].idempotency_key);

    // Waiting for another app's turn when the chat closes: it goes on waiting once the chat is open again.
    await page.evaluate(() => { window.busySends = 1; });
    await box.fill('After that turn');
    await box.press('Enter');
    await page.locator('.xchat .gchat-pending', {hasText: 'After that turn'}).waitFor();
    await page.waitForFunction(() => window.busySends === 0);
    await page.evaluate(() => expertAgentsCloseChat());
    await open('s1');
    await page.waitForFunction(() => conversations.s1.filter(entry => entry.text === 'After that turn').length === 1,
      null, {timeout: 8000});
    await page.waitForFunction(() => !document.querySelector('.xchat .gchat-pending'));

    // Still on its way when the chat closes and opens again: the open chat learns that it failed.
    await page.evaluate(() => {
      const original = window.post;
      window.post = async (url, body) => { if (url.endsWith('/chat/messages')) await new Promise(done => { window.release = done; }); return original(url, body); };
      window.failSends = 1;
    });
    await box.fill('Slow one');
    await box.press('Enter');
    await page.waitForFunction(() => typeof window.release === 'function');
    await page.evaluate(() => expertAgentsCloseChat());
    await open('s1');
    await page.locator('.xchat .gchat-pending', {hasText: 'Sending…'}).waitFor();
    await page.evaluate(() => window.release());
    await page.locator('.xchat .gchat-pending', {hasText: 'Not sent'}).waitFor();
    assert.match(await page.locator('.xchat .gchat-pending').textContent(), /Slow one/);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('entries that arrived while the page was away are still reachable when they fill more than one page', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await page.evaluate(() => {
      // The routes' own paging: the state route answers the newest 30 entries, the history route the ones before a position.
      const original = window.api, state = window.chatState;
      const cut = (all, limit) => { const entries = all.slice(-limit); return {entries, older: all.length > limit ? entries[0].position : null}; };
      window.chatState = id => ({...state(id), ...cut(state(id).entries, 30)});
      window.api = async (url, options) => {
        const older = /^\/root\/expert-agents\/sessions\/s1\/chat\/history\?before=(\d+)&limit=(\d+)$/.exec(url);
        if (!older) return original(url, options);
        return {status: 'ok', data: cut(conversations.s1.filter(entry => entry.position < Number(older[1])), Number(older[2]))};
      };
      window.grow = count => { for (let i = 0; i < count; i++) { const n = conversations.s1.length; conversations.s1.push({key: `x${n}`,
        kind: 'message', speaker: 'agent', text: `Entry ${n}`, timestamp: '2026-12-08T09:00:00Z', position: n, identity: {}, partial: false}); } };
      grow(4);
    });
    await page.evaluate(() => expertAgentsOpenChat({id: 's1', class: 'business-planner', name: 'Growth plan', state: 'open'}));
    const texts = () => page.evaluate(() =>
      (document.querySelector('.xchat .gchat-log').textContent.match(/Entry \d+|What should we plan\?/g) || []));
    await page.locator('.xchat .gchat-agent', {hasText: 'Entry 4'}).waitFor();
    await page.evaluate(() => { grow(45); expertStream().dispatchEvent(new Event('changed')); });
    await page.locator('.xchat .gchat-agent', {hasText: 'Entry 49'}).waitFor();
    // Scrolling up reads what is above, until the start of the conversation.
    for (let tries = 0; tries < 12 && (await texts()).length < 50; tries++) {
      await page.evaluate(() => { const box = document.querySelector('.xchat .gchat-scroll'); box.scrollTop = box.scrollHeight; });
      await page.waitForTimeout(60);
      await page.evaluate(() => { document.querySelector('.xchat .gchat-scroll').scrollTop = 0; });
      await page.waitForTimeout(120);
    }
    assert.deepEqual(await texts(), ['What should we plan?', ...Array.from({length: 49}, (_, i) => `Entry ${i + 1}`)]);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('the load failure banner goes once the chat has loaded', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await page.evaluate(() => expertAgentsOpenChat({id: 's1', class: 'business-planner', name: 'Growth plan', state: 'open'}));
    await page.locator('.xchat .gchat-agent', {hasText: 'What should we plan?'}).waitFor();
    await page.evaluate(() => {
      const original = window.api;
      window.failReads = 1;
      window.api = async (url, options) => {
        if (window.failReads && url.endsWith('/s1/chat?limit=30')) { window.failReads -= 1; throw new Error('Could not read this chat.'); }
        return original(url, options);
      };
      expertStream().dispatchEvent(new Event('changed'));
    });
    const banner = page.locator('.xchat', {hasText: 'Could not read this chat.'});
    await banner.waitFor();
    await page.evaluate(() => expertStream().dispatchEvent(new Event('changed')));
    await banner.waitFor({state: 'detached', timeout: 3000});
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
