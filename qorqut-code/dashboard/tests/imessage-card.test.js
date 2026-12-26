'use strict';
// node --test qorqut-code/dashboard/tests/imessage-card.test.js
// iMessage's Signoff renderer, and its "Chat privacy" panel, which is WhatsApp's over its own route and words.
const test = require('node:test'), assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm'), path = require('node:path');
const root = path.join(__dirname, '../../extensions');
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));

function load() {
  const renderers = new Map(), panels = new Map();
  const box = {window: {}, TextEncoder, esc, setTimeout: () => 0, clearTimeout() {},
    registerSignoffRenderer: (name, renderer) => renderers.set(name, renderer),
    registerConnectionPanel: (id, panel) => panels.set(id, panel),
    sgNonblank: v => typeof v === 'string' && v.trim() !== '', sgField: (label, html) => `${label}: ${html}\n`,
    sgTextBlock: text => `<pre class="sg-text">${esc(text)}</pre>`, sgUnavailable: () => ({ok: false}),
    sgFrozenFields: preview => preview && new Map(Object.entries(preview))};
  vm.createContext(box);
  // iMessage's file first, as the page loads them.
  for (const file of ['imessage/code/qorqut_imessage/assets/imessage.js', 'whatsapp/code/qorqut_whatsapp/assets/whatsapp.js'])
    vm.runInContext(fs.readFileSync(path.join(root, file), 'utf8'), box);
  return {renderer: renderers.get('imessage_send'), panels};
}

test('the card shows the exact recipient and text, as text', () => {
  const {renderer} = load();
  const shown = renderer.preview({chat_id: 'chat123', chat_name: 'Book <b>club</b>', text: 'Hi <img src=x>'});
  assert.equal(shown.ok, true);
  assert.match(shown.html, /To: <strong class="sg-recipient-name">Book &lt;b&gt;club&lt;\/b&gt;<\/strong>/);
  assert.match(shown.html, /<code>chat123<\/code>/);
  assert.match(shown.html, /data-sg-edit-field="text">Hi &lt;img src=x&gt;</);
  assert.equal(renderer.recipient({chat_id: '+15555550101', chat_name: '+15555550101', text: 'x'}), '+15555550101');
  assert.equal(renderer.preview({chat_name: 'No id', text: 'x'}).ok, false);
});

test('only the text can be edited, within what can be sent', () => {
  const {renderer} = load();
  assert.equal(renderer.fieldError('text', 'fine'), '');
  for (const [key, value] of [['chat_id', '+1'], ['text', ' '], ['text', 'a\0b'], ['text', 'é'.repeat(8193)]])
    assert.notEqual(renderer.fieldError(key, value), '', key);
});

test('the privacy panel asks iMessage\'s own route and says nothing is deleted from Messages', async () => {
  const {panels} = load(), sent = [], parts = new Map();
  assert.deepEqual([...panels.keys()].sort(), ['imessage', 'whatsapp']);
  const element = () => ({innerHTML: '', textContent: '', value: '', hidden: false, dataset: {}, addEventListener() {},
    querySelectorAll: () => [], querySelector(s) { if (!parts.has(s)) parts.set(s, element()); return parts.get(s); }});
  const container = element();
  panels.get('imessage').mount(container, {esc, coreData: answer => answer.data,
    post: async (route, body) => { sent.push([route, body.action]); return {data: {connected: true, chats: [], rules: [], next_after: ''}}; }});
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(sent, [['/root/extensions/imessage/privacy', 'list']]);
  assert.match(container.innerHTML, /Nothing changes in Messages/);
  assert.doesNotMatch(container.innerHTML, /stored messages/);
});
