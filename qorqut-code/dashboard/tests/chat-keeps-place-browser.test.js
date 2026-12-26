'use strict';
// Real-browser check: a page that the stream brings changes only the messages that changed. The place in the chat, an opened detail,
// the selected text and the draft stay (js/global-chat.js `connect`, `showPage`).
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const root = path.join(__dirname, '..');
const core = fs.readFileSync(path.join(root, 'js/core.js'), 'utf8');

test('a change that the stream brings leaves the reader where they are', {skip: !available && 'Local Playwright Chromium is unavailable'}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await browser.newPage({viewport: {width: 900, height: 700}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.setContent('<main id="pane" style="display:flex;flex-direction:column;height:600px;width:700px;min-width:0"></main>');
    for (const file of ['app.css', 'css/chat-view.css', 'css/global-chat.css']) await page.addStyleTag({path: path.join(root, file)});
    await page.addScriptTag({content: core.slice(0, core.indexOf('// Task/signoff scope identity:'))});
    await page.evaluate(() => {
      window.esc = value => String(value ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
      window.$ = (selector, host = document) => host.querySelector(selector);
      window.state = {projects: []}; window.coreData = value => value?.data ?? value; window.evUrl = value => value; window.toast = () => {};
      window.reads = 0; window.sources = [];
      window.EventSource = class extends EventTarget { static CLOSED = 2; constructor(url) { super(); this.url = url; sources.push(this); } close() {} };
      const words = 'The lantern stands by the harbor and the orchard is quiet. '.repeat(4);
      window.entry = n => ({id: `e${n}`, position: n, speaker: n % 2 ? 'agent' : 'user', partial: false, text: `Message ${n}. ${words}`});
      window.api = async url => {
        if (!url.includes('/chat?')) return url.includes('/commands') ? {commands: []} : {data: {sessions: []}};
        reads++;
        return {data: {tag: 'a', session: {state: 'live', can_send: true, binding: {}}, conversation: {provider: 'claude', conversation_id: 'c'}, inputs: [], older: null, cursor: 1, last_read_sequence: 0,
          entries: Array.from({length: 30}, (_, n) => entry(n + 1))}};
      };
      window.post = async () => ({});
    });
    for (const file of ['feedback', 'safe-links', 'san-juan-time', 'chat-view', 'slash-commands', 'workflow-panel', 'agent-runtime', 'differences', 'global-chat']) await page.addScriptTag({path: path.join(root, `js/${file}.js`)});
    await page.evaluate(() => { mountGlobalChat(document.querySelector('#pane'), {agent_id: 'a1', name: 'Ada', role: {id: 'ordubashy'}}, {}); });
    await page.waitForFunction(() => document.querySelectorAll('.gchat-msg').length === 30 && sources.some(source => source.url.includes('tag=a')));
    const look = () => page.evaluate(() => {
      const scroll = document.querySelector('.gchat-scroll'), top = scroll.getBoundingClientRect().top;
      return {place: Math.round(document.querySelector('[data-id$="e12"]').getBoundingClientRect().top - top), selected: String(getSelection()), open: document.querySelector('#detail').open,
        draft: document.querySelector('.gchat-composer textarea').value, kept: [...document.querySelectorAll('.gchat-msg')].filter(node => node.mark).length};
    });
    await page.evaluate(() => {
      document.querySelector('.gchat-composer textarea').value = 'a draft';
      const nodes = [...document.querySelectorAll('.gchat-msg')], body = nodes[11].querySelector('.gchat-body');
      nodes.forEach(node => { node.mark = true; });
      nodes[11].insertAdjacentHTML('beforeend', '<details id="detail"><summary>More</summary>Opened by the reader</details>');
      document.querySelector('#detail').open = true;
      const range = document.createRange(); range.selectNodeContents(body); getSelection().removeAllRanges(); getSelection().addRange(range);
      nodes[11].scrollIntoView({block: 'start'});
    });
    await page.waitForTimeout(100);
    const before = await look(), reads = await page.evaluate(() => window.reads);
    await page.evaluate(() => {
      const order = Array.from({length: 30}, (_, n) => `e${n + 2}`);          // the page moves on by one: e1 leaves it, e31 is new, e30 grew
      sources.find(source => source.url.includes('tag=a')).dispatchEvent(new MessageEvent('chat', {data: JSON.stringify({cursor: 2, kind: 'changed', page: {
        keys: {entries: 'id'}, base: 'a', tag: 'b', set: {cursor: 2}, lists: {entries: {order, items: [{...entry(30), text: 'Message 30 grew.'}, entry(31)]}}}})}));
    });
    await page.waitForFunction(() => document.querySelector('.gchat-log').textContent.includes('Message 31.') && document.querySelector('.gchat-log').textContent.includes('Message 30 grew.'));
    await page.waitForTimeout(100);
    assert.ok(before.selected.startsWith('Message 12.') && before.draft === 'a draft' && before.open && before.kept === 30, JSON.stringify(before));
    assert.deepEqual(await look(), before);
    assert.equal(await page.evaluate(() => window.reads), reads, 'the change was shown without a read');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
