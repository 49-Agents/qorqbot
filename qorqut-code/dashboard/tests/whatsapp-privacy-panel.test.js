'use strict';
// node --test qorqut-code/dashboard/tests/whatsapp-privacy-panel.test.js
// The owner's "Chat privacy" panel on the WhatsApp card: the rules and the page of chats it shows, the mode each row
// sets, the confirmation before a chat is hidden, and every name shown as text.
const test = require('node:test'), assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const root = path.join(__dirname, '../../..');
const asset = 'qorqut-code/extensions/whatsapp/code/qorqut_whatsapp/assets/whatsapp.js';
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
const settled = () => new Promise(resolve => setImmediate(resolve));
// What the page sent is compared as data: its objects have another prototype than the test's.
const plain = value => JSON.parse(JSON.stringify(value ?? null));

// A small stand-in for the panel's container: the parts it looks up are kept, so what it paints can be read back.
class Element {
  constructor() {
    this.parts = new Map(); this.handlers = new Map();
    this.innerHTML = ''; this.textContent = ''; this.value = ''; this.hidden = false; this.disabled = false; this.dataset = {};
  }
  querySelector(selector) {
    if (!this.parts.has(selector)) this.parts.set(selector, new Element());
    return this.parts.get(selector);
  }
  querySelectorAll() { return []; }
  addEventListener(type, handler) { this.handlers.set(type, handler); }
}

// The dashboard's own unwrapping (js/core.js `coreData`): an ok answer carries its data, a refusal is thrown with the
// sentence the owner reads.
function coreData(result) {
  if (!result || !['ok', 'accepted'].includes(result.status) || result.error || !result.data) {
    const source = result && (result.coreError || result.error);
    throw new Error((typeof source === 'string' ? source : source && source.message)
      || "Qorqbot sent a reply this page couldn't read.");
  }
  return result.data;
}

// The extension's asset in a page: the renderers and the panel it registers, and the one route it posts to, which answers
// the dashboard envelope `{status, data}` like every other route.
function load(answers = {}) {
  const panels = new Map(), sent = [];
  const box = {
    window: {},
    registerSignoffRenderer: () => {},
    registerConnectionPanel: (id, panel) => panels.set(id, panel),
    setTimeout: () => 0, clearTimeout() {},
    coreData,
    post: async (route, body) => {
      sent.push([route, body]);
      const answer = answers[body.action];
      if (answer === undefined) throw new Error('no answer for ' + body.action);
      const data = typeof answer === 'function' ? answer(body) : structuredClone(answer);
      // A test answers with the envelope `post`/`coreData` really reject with by naming its status.
      return data && ['ok', 'accepted', 'error'].includes(data.status) ? data : {status: 'ok', data};
    },
  };
  vm.createContext(box);
  vm.runInContext(fs.readFileSync(path.join(root, asset), 'utf8'), box);
  return {box, panels, sent};
}
// The panel mounted the way the Connections card mounts it, with the dashboard's own `post`, `coreData` and `esc`.
function mounted(answers) {
  const page = load(answers);
  const container = new Element();
  const panel = page.panels.get('whatsapp');
  assert.ok(panel, 'the asset registers a panel for the card');
  panel.mount(container, {post: page.box.post, coreData: page.box.coreData, esc});
  return {...page, container, body: () => container.querySelector('[data-wa-body]').innerHTML};
}
// A press on one of the panel's buttons, as the browser would deliver it.
async function press(container, selector, dataset = {}) {
  const handler = container.handlers.get('click');
  assert.equal(typeof handler, 'function', 'the panel listens for clicks');
  const target = {dataset, closest: wanted => wanted === selector ? target : null};
  await handler({target});
  await settled();
}
const parts = container => ({
  off: container.querySelector('[data-wa-off]'), search: container.querySelector('[data-wa-search]'),
  query: container.querySelector('[data-wa-query]'), error: container.querySelector('[data-wa-error]'),
});
const LIST = {
  connected: true, next_after: '',
  rules: [
    {chat_id: '111@lid', name: 'Ivor', aliases: ['15551110001@s.whatsapp.net'], mode: 'hidden'},
    {chat_id: '222@s.whatsapp.net', name: '', aliases: [], mode: 'send_only'},
  ],
  chats: [
    {id: '333@s.whatsapp.net', name: 'Dana', aliases: [], mode: 'visible'},
    {id: '444@lid', name: '', aliases: ['+444'], mode: 'send_only'},
  ],
};

test('the asset registers one panel, labelled Chat privacy, on the WhatsApp card', () => {
  const {panels} = load();
  assert.deepEqual([...panels.keys()], ['whatsapp']);
  assert.equal(panels.get('whatsapp').label, 'Chat privacy');
  assert.equal(typeof panels.get('whatsapp').mount, 'function');
});

test('the panel asks for the list and shows what hiding means, the rules and the page of chats', async () => {
  const shown = mounted({list: LIST});
  await settled();
  assert.deepEqual(plain(shown.sent), [['/root/extensions/whatsapp/privacy', {action: 'list', query: '', after_chat: ''}]]);
  // One short line of explanation, outside the list that is painted again.
  assert.match(shown.container.innerHTML, /Hidden chats are invisible to every agent and their stored messages and downloads are deleted/);
  assert.match(shown.container.innerHTML, /send-only chats can be messaged after your approval but never read/);
  const body = shown.body();
  assert.match(body, /Hidden and send-only/);
  // A rule shows the name saved with it, the mode it is in, and a control that can change it.
  assert.match(body, /data-wa-rule="111@lid"><span class="wa-name">Ivor<\/span>/);
  assert.match(body, /data-wa-mode="hidden" data-wa-chat="111@lid" aria-pressed="true">Hidden<\/button>/);
  assert.match(body, /data-wa-mode="visible" data-wa-chat="111@lid" aria-pressed="false">Visible<\/button>/);
  // A rule with no name shows its id.
  assert.match(body, /data-wa-rule="222@s.whatsapp.net"><span class="wa-name">222@s\.whatsapp\.net<\/span>/);
  assert.match(body, /data-wa-mode="send_only" data-wa-chat="222@s.whatsapp.net" aria-pressed="true">Send-only<\/button>/);
  // The chats are one page with a choice each, the mode it is in marked.
  assert.match(body, /data-wa-chat-row="333@s.whatsapp.net"/);
  assert.match(body, /data-wa-mode="visible" data-wa-chat="333@s.whatsapp.net" aria-pressed="true">Visible<\/button>/);
  assert.match(body, /data-wa-chat-row="444@lid"><span class="wa-name">444@lid<\/span>/);
  assert.match(body, /data-wa-mode="send_only" data-wa-chat="444@lid" aria-pressed="true">Send-only<\/button>/);
  // The search box and the three choices are there; no More without a next page.
  assert.equal(parts(shown.container).search.hidden, false);
  assert.equal(parts(shown.container).off.hidden, true);
  assert.doesNotMatch(body, /data-wa-more/);
});

test('More asks for the next page and keeps the chats already shown', async () => {
  const second = {connected: true, next_after: '', rules: LIST.rules,
    chats: [{id: '555@s.whatsapp.net', name: 'Eve', aliases: [], mode: 'visible'}]};
  const shown = mounted({list: body => body.after_chat === 'cursor-2' ? second : {...LIST, next_after: 'cursor-2'}});
  await settled();
  assert.match(shown.body(), /data-wa-more>More</);
  await press(shown.container, '[data-wa-more]');
  assert.deepEqual(plain(shown.sent.at(-1)), ['/root/extensions/whatsapp/privacy', {action: 'list', query: '', after_chat: 'cursor-2'}]);
  const body = shown.body();
  for (const id of ['333@s.whatsapp.net', '444@lid', '555@s.whatsapp.net']) assert.match(body, new RegExp(`data-wa-chat-row="${id}"`), id);
  assert.doesNotMatch(body, /data-wa-more/);
});

test('a choice posts the chat and its mode, clears the search and draws the answer', async () => {
  const set = {connected: true, next_after: '', chats: [{id: '444@lid', name: '', aliases: ['+444'], mode: 'send_only'}],
    rules: [...LIST.rules, {chat_id: '333@s.whatsapp.net', name: 'Dana', aliases: [], mode: 'send_only'}]};
  const shown = mounted({list: LIST, set});
  await settled();
  parts(shown.container).query.value = 'Dana';
  await press(shown.container, '[data-wa-mode]', {waChat: '333@s.whatsapp.net', waMode: 'send_only'});
  assert.deepEqual(plain(shown.sent.at(-1)),
    ['/root/extensions/whatsapp/privacy', {action: 'set', chat_id: '333@s.whatsapp.net', mode: 'send_only'}]);
  assert.equal(parts(shown.container).query.value, '', 'the answer is the list for an empty query');
  // The chat is now a rule, and it is out of the chats page (only a visible or send-only chat is listed).
  assert.match(shown.body(), /data-wa-rule="333@s.whatsapp.net"><span class="wa-name">Dana<\/span>/);
  assert.doesNotMatch(shown.body(), /data-wa-chat-row="333@s.whatsapp.net"/);
});

test('hiding asks first, and is not sent at all when the owner says no', async () => {
  const shown = mounted({list: LIST, set: LIST});
  await settled();
  // With no way to ask (no confirm in the page) nothing is hidden either.
  assert.equal(shown.box.window.confirm, undefined);
  await press(shown.container, '[data-wa-mode]', {waChat: '333@s.whatsapp.net', waMode: 'hidden'});
  assert.deepEqual(plain(shown.sent), [['/root/extensions/whatsapp/privacy', {action: 'list', query: '', after_chat: ''}]]);
  let asked = '';
  shown.box.window.confirm = question => { asked = question; return false; };
  await press(shown.container, '[data-wa-mode]', {waChat: '333@s.whatsapp.net', waMode: 'hidden'});
  assert.deepEqual(plain(shown.sent), [['/root/extensions/whatsapp/privacy', {action: 'list', query: '', after_chat: ''}]]);
  assert.match(asked, /stored messages and downloads are deleted/);
  assert.match(asked, /cannot be undone/);
  // Saying yes posts the mode.
  shown.box.window.confirm = () => true;
  await press(shown.container, '[data-wa-mode]', {waChat: '333@s.whatsapp.net', waMode: 'hidden'});
  assert.deepEqual(plain(shown.sent.at(-1)),
    ['/root/extensions/whatsapp/privacy', {action: 'set', chat_id: '333@s.whatsapp.net', mode: 'hidden'}]);
});

test('the panel is not offered while WhatsApp is not running, and the rules still are', async () => {
  const shown = mounted({list: {connected: false, next_after: '', rules: LIST.rules, chats: []}});
  await settled();
  const {off, search} = parts(shown.container);
  assert.equal(off.hidden, false);
  assert.match(shown.container.innerHTML, /WhatsApp is not running/);
  assert.equal(search.hidden, true, 'no search box while there is nothing to search');
  const body = shown.body();
  assert.match(body, /data-wa-rule="111@lid"/);
  assert.match(body, /data-wa-rule="222@s.whatsapp.net"/);
  assert.doesNotMatch(body, /data-wa-chat-row|data-wa-more|Chats</);
});

test('every name is shown as text, never as markup', async () => {
  const shown = mounted({list: {connected: true, next_after: '', rules: [
    {chat_id: '666@lid', name: '<img src=x onerror="alert(1)"> & Co', aliases: [], mode: 'hidden'}],
  chats: [{id: '777@s.whatsapp.net', name: '"Dana" <b>x</b>', aliases: [], mode: 'visible'}]}});
  await settled();
  const body = shown.body();
  assert.doesNotMatch(body, /<img|<b>/);
  assert.match(body, /&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt; &amp; Co/);
  assert.match(body, /&quot;Dana&quot; &lt;b&gt;x&lt;\/b&gt;/);
});

test('a refusal is shown in the panel and the list stays as it was', async () => {
  // The shape `post` and `coreData` really reject with: the server's error, explained for the owner, plus the raw one.
  const refused = {status: 'error', error: 'That chat is no longer there.',
    coreError: {code: 'not_found', message: 'That chat is no longer there.'}};
  const shown = mounted({list: LIST, set: () => refused});
  await settled();
  await press(shown.container, '[data-wa-mode]', {waChat: '333@s.whatsapp.net', waMode: 'send_only'});
  const {error} = parts(shown.container);
  assert.equal(error.hidden, false);
  assert.equal(error.textContent, 'That chat is no longer there.');
  assert.match(shown.body(), /data-wa-chat-row="333@s.whatsapp.net"/);
});