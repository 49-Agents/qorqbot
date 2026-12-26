'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {openChatInput} = require('./chat-input');
// Terminals mode: the page says so (`agentMode`) and the payload is a terminal agent's (`execution: 'terminal'`). Needs a local
// Playwright: found on the module path, or in the folder named by PLAYWRIGHT_FROM; PLAYWRIGHT_CHANNEL=chrome uses the installed Chrome.
let chromium;
try { ({chromium} = require('playwright')); } catch (_) {
  try { ({chromium} = require('module').createRequire(path.join(process.env.PLAYWRIGHT_FROM || '/nonexistent', '/'))('playwright')); } catch (__) { /* Optional local browser. */ }
}
const executable = process.env.CHROME_PATH || (chromium && process.env.PLAYWRIGHT_CHANNEL ? '' : chromium?.executablePath());
const available = !!chromium && (!!process.env.PLAYWRIGHT_CHANNEL || fs.existsSync(executable));
const launch = () => chromium.launch(process.env.PLAYWRIGHT_CHANNEL && !process.env.CHROME_PATH ? {channel: process.env.PLAYWRIGHT_CHANNEL, headless: true} : {headless: true, executablePath: executable});
const root = path.join(__dirname, '..');

async function fixture(browser, initial = 'chat') {
  const page = await browser.newPage({viewport: {width: 1000, height: 800}});
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.setContent('<body><main id="pane" style="display:flex;flex-direction:column;height:700px;width:800px"></main></body>');
  for (const file of ['app.css', 'css/chat-view.css', 'css/global-chat.css', 'css/xterm.css', 'css/legacy-terminals.css']) await page.addStyleTag({path: path.join(root, file)});
  await page.evaluate(() => {
    window.esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    window.$ = (selector, host = document) => host.querySelector(selector);
    window.identityAvatar = () => '';
    window.state = {project: 'demo'};
    window.coreData = value => value;
    window.evUrl = value => value;
    window.calls = {loads: 0, posts: [], streams: []};
    window.EventSource = class extends EventTarget {
      static CLOSED = 2;
      constructor(url) { super(); this.url = url; calls.streams.push(this); }
      close() { this.closed = true; }
      emit(type, value) {
        const event = new MessageEvent(type, {data: JSON.stringify(value)});
        this.dispatchEvent(event);
      }
    };
    window.agentMode = {terminals: () => true, mode: () => 'terminal'};
    window.binding = {provider: 'claude', conversation_id: 'conversation-1', binding_id: 'binding-1'};
    window.entries = Array.from({length: 35}, (_, i) => ({id: 'entry-' + i, position: i, speaker: 'agent', text: 'Message ' + i, completion_sequence: i + 1}));
    window.api = async () => {
      calls.loads++;
      return {session: {state: 'live', can_send: true, binding, execution: 'terminal', launch_commands: ['claude']}, conversation: binding, entries: [...entries], cursor: 1, inputs: []};
    };
    window.post = async (url, body) => { calls.posts.push({url, body}); return {last_read_sequence: body.sequence}; };
    window.current = true;
  });
  for (const file of ['feedback', 'safe-links', 'chat-view', 'slash-commands', 'xterm', 'terminal', 'agent-runtime', 'agent-terminal-view', 'global-chat']) await page.addScriptTag({path: path.join(root, 'js', file + '.js')});
  await page.evaluate(initial => {
    window.mount = () => mountAgentView(document.querySelector('#pane'), {agent_id: 'agent-1', name: 'Demo'}, {
      terminal: {key: 'agent-1', base: '/terminal/agent-1'}, isCurrent: () => current, view: initial,
    });
    window.controller = mount();
  }, initial);
  return {page, errors};
}

test('warm Chat/Terminal toggles preserve views, drafts, scroll and streams; hidden views do not read or resize', {skip: !available}, async () => {
  const browser = await launch();
  try {
    const {page, errors} = await fixture(browser);
    await page.locator('.gchat-msg').first().waitFor();
    await openChatInput(page);
    await page.locator('.gchat-composer textarea').fill('Unsent draft');
    await page.evaluate(() => {
      window.savedChat = document.querySelector('.gchat');
      document.querySelector('.gchat-scroll').scrollTop = 150;
    });
    await page.waitForTimeout(100);
    const scrollTop = await page.locator('.gchat-scroll').evaluate(el => el.scrollTop);
    await page.click('[data-terminal]:visible');
    await page.waitForTimeout(200);
    await page.evaluate(() => {
      window.savedTerminal = _term;
      _term.write(Array.from({length: 120}, (_, i) => 'terminal line ' + i + '\r\n').join(''));
    });
    await page.waitForTimeout(100);
    await page.evaluate(() => _term.scrollToLine(10));
    const terminalScroll = await page.evaluate(() => _term.buffer.active.viewportY);
    const count = await page.evaluate(() => ({loads: calls.loads, streams: calls.streams.length}));
    for (let i = 0; i < 6; i++) {
      await page.click('[data-chat-return]:visible');
      await page.click('[data-terminal]:visible');
    }
    assert.deepEqual(await page.evaluate(() => ({loads: calls.loads, streams: calls.streams.length})), count);
    assert.equal(await page.evaluate(() => _term === savedTerminal), true);
    assert.equal(await page.evaluate(() => _term.buffer.active.viewportY), terminalScroll);
    await page.click('[data-chat-return]:visible');
    assert.equal(await page.evaluate(() => document.querySelector('.gchat') === savedChat), true);
    assert.equal(await page.inputValue('.gchat-composer textarea'), 'Unsent draft');
    assert.ok(Math.abs(await page.locator('.gchat-scroll').evaluate(el => el.scrollTop) - scrollTop) < 2);
    await page.evaluate(() => { const scroll = document.querySelector('.gchat-scroll'); scroll.scrollTop = scroll.scrollHeight; });
    await page.waitForFunction(() => calls.posts.some(p => p.url.endsWith('/read') && p.body.sequence === 35));
    await page.click('[data-terminal]:visible');
    // Simulate a new reply while bottom-pinned Chat is hidden: even then it must not acknowledge it.
    await page.evaluate(() => {
      calls.posts.length = 0;
      entries.push({id: 'new', position: 35, speaker: 'agent', text: 'New hidden reply', completion_sequence: 36});
      calls.streams.find(s => s.url.includes('/chat/events')).emit('chat', {cursor: 2, kind: 'changed'});
    });
    await page.waitForFunction(() => document.querySelector('[data-id="new"]'));
    await page.waitForTimeout(500);
    assert.equal(await page.evaluate(() => calls.posts.filter(p => p.url.endsWith('/read')).length), 0);
    await page.click('[data-chat-return]:visible');
    await page.waitForFunction(() => calls.posts.some(p => p.url.endsWith('/read') && p.body.sequence === 36));
    // A hidden terminal must not squeeze the live PTY to the minimum grid, even after a window resize/open event.
    await page.waitForTimeout(150);
    await page.evaluate(() => { calls.posts.length = 0; });
    await page.setViewportSize({width: 900, height: 700});
    await page.evaluate(() => {
      document.querySelector('#pane').style.width = '600px';
      calls.streams.find(s => s.url.endsWith('/stream')).onopen();
    });
    await page.waitForTimeout(200);
    assert.equal(await page.evaluate(() => calls.posts.filter(p => p.url.endsWith('/resize')).length), 0);
    await page.click('[data-terminal]:visible');
    await page.waitForFunction(() => calls.posts.some(p => p.url.endsWith('/resize')));
    assert.equal(await page.locator('[data-agent-refresh]').count(), 0);
    assert.equal(await page.evaluate(() => calls.streams.filter(s => s.url.endsWith('/stream') && !s.closed).length), 1);
    assert.equal(await page.evaluate(() => _term === savedTerminal), true);
    await page.click('[data-chat-return]:visible');
    assert.equal(await page.locator('[data-agent-refresh]').count(), 0);
    await page.evaluate(() => controller.dispose());
    assert.equal(await page.evaluate(() => calls.streams.every(s => s.closed)), true);
    assert.equal(await page.locator('.gchat-view-host').count(), 0);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a read-only view and the main chat open on the Chat side from the Terminal', {skip: !available}, async () => {
  const browser = await launch();
  try {
    const {page, errors} = await fixture(browser, 'terminal');
    const shown = () => page.evaluate(() => {
      const visible = selector => [...document.querySelectorAll(selector)].some(node => node.getClientRects().length > 0);
      return {terminal: visible('.gchat-terminal'), session: visible('.gchat-takeover[data-takeover="session"]'), main: visible('[data-global-chat="agent-1"]')};
    });
    assert.equal(await page.evaluate(() => controller.openSession({id: 'session-9', title: 'Draft review'})), true);
    assert.deepEqual(await shown(), {terminal: false, session: true, main: false});
    await page.evaluate(() => controller.showTerminal());
    assert.equal(await page.evaluate(() => controller.showMainChat()), true);
    assert.deepEqual(await shown(), {terminal: false, session: false, main: true});
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('Terminal-first navigation is lazy and replacing or detaching the agent cleans up both viewers', {skip: !available}, async () => {
  const browser = await launch();
  try {
    const {page, errors} = await fixture(browser, 'terminal');
    assert.equal(await page.evaluate(() => calls.loads), 0);
    await page.click('[data-chat-return]:visible');
    await page.locator('.gchat-msg').first().waitFor();
    await page.evaluate(() => { window.oldStreams = [...calls.streams]; controller = mount(); });
    assert.equal(await page.evaluate(() => oldStreams.every(s => s.closed)), true);
    assert.equal(await page.locator('.gchat-view-host').count(), 2);
    await page.click('[data-chat-return]:visible');
    await page.locator('.gchat-msg').first().waitFor();
    await page.evaluate(() => document.querySelector('#pane').replaceChildren());
    await page.waitForFunction(() => calls.streams.every(s => s.closed), null, {timeout: 4000});
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

// The text line opens while the pointer is over the chat and folds when it leaves, so the feed changes its height. With reduced
// motion that happens in one step. The pointer rests outside the chat at (950, 780).
const folded = page => page.waitForFunction(() => {
  const form = document.querySelector('.gchat-composer');
  return form.classList.contains('gchat-composer-tucked') && form.querySelector('textarea').getBoundingClientRect().height === 0
    && !form.getAnimations({subtree: true}).some(animation => animation instanceof CSSTransition && animation.playState !== 'finished');
});
const arrives = (page, text) => page.evaluate(text => {
  calls.posts.length = 0;
  entries.push({id: 'new', position: 35, speaker: 'agent', text, completion_sequence: 36});
  calls.streams.find(s => s.url.includes('/chat/events')).emit('chat', {cursor: 2, kind: 'changed'});
}, text);
const readNew = () => calls.posts.some(p => p.url.endsWith('/read') && p.body.sequence === 36);
// Where the reader is: the scroll position, one message's place on the screen, and whether the button for new messages shows.
const place = page => page.evaluate(() => ({
  top: document.querySelector('.gchat-scroll').scrollTop, message: Math.round(document.querySelector('[data-id="entry-20"]').getBoundingClientRect().top),
  button: !document.querySelector('.gchat-jump').hidden,
}));

// Puts the reader this far above the end and waits until the chat has noticed. The chat itself moves once right after it is built.
const scrollUp = async (page, above) => {
  await page.waitForTimeout(100);
  await page.evaluate(above => { const scroll = document.querySelector('.gchat-scroll'); scroll.scrollTop = scroll.scrollHeight - scroll.clientHeight - above; }, above);
  await page.waitForTimeout(100);
  assert.equal(await page.evaluate(() => { const scroll = document.querySelector('.gchat-scroll'); return Math.round(scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight); }), above);
};

for (const motion of ['reduce', 'no-preference']) {
  for (const [size, text] of [['short', 'New hidden reply'], ['long', Array.from({length: 12}, (_, i) => 'Paragraph ' + i).join('\n\n')]]) {
    test(`a ${size} reply that arrived during Terminal is in view and read on the return to Chat (motion: ${motion})`, {skip: !available}, async () => {
      const browser = await launch();
      try {
        const {page, errors} = await fixture(browser);
        await page.emulateMedia({reducedMotion: motion});
        await page.locator('.gchat-msg').first().waitFor();
        await openChatInput(page);
        await page.evaluate(() => { const scroll = document.querySelector('.gchat-scroll'); scroll.scrollTop = scroll.scrollHeight; });
        await page.waitForFunction(() => calls.posts.some(p => p.url.endsWith('/read') && p.body.sequence === 35), null, {timeout: 5000});
        await page.click('[data-terminal]:visible');
        await arrives(page, text);
        await page.waitForFunction(() => document.querySelector('[data-id="new"]'));
        await page.waitForTimeout(500);
        assert.equal(await page.evaluate(readNew), false, 'a hidden chat reads nothing');
        await page.click('[data-chat-return]:visible');
        await page.waitForFunction(readNew, null, {timeout: 5000});
        assert.ok(await page.evaluate(() => document.querySelector('[data-id="new"]').getBoundingClientRect().bottom
          <= document.querySelector('.gchat-scroll').getBoundingClientRect().bottom + 1), 'the end of the reply is in view');
        assert.equal((await place(page)).button, false);
        assert.deepEqual(errors, []);
      } finally { await browser.close(); }
    });
  }

  // With the line open 80 px are left below; folded it is 24 px, less than what counts as the end.
  test(`a reader who scrolled up with the input open stays in place when it folds and opens again (motion: ${motion})`, {skip: !available}, async () => {
    const browser = await launch();
    try {
      const {page, errors} = await fixture(browser);
      await page.emulateMedia({reducedMotion: motion});
      await page.locator('.gchat-msg').first().waitFor();
      await openChatInput(page);
      await scrollUp(page, 80);
      const before = await place(page);
      for (const round of [1, 2]) {
        await page.mouse.move(950, 780);
        await folded(page);
        await page.waitForTimeout(100);
        assert.deepEqual(await place(page), before, `the input folded, round ${round}`);
        await openChatInput(page);
        await page.waitForTimeout(100);
        assert.deepEqual(await place(page), before, `the input opened, round ${round}`);
      }
      assert.deepEqual(errors, []);
    } finally { await browser.close(); }
  });

  // The scroll event of a move comes with the next frame. The line may open before it.
  test(`a reader who reaches the end as the input opens is kept there (motion: ${motion})`, {skip: !available}, async () => {
    const browser = await launch();
    try {
      const {page, errors} = await fixture(browser);
      await page.emulateMedia({reducedMotion: motion});
      await page.locator('.gchat-msg').first().waitFor();
      await page.mouse.move(950, 780);
      await folded(page);
      await page.evaluate(() => { document.querySelector('.gchat-scroll').scrollTop = 150; });
      await page.waitForTimeout(100);
      await page.evaluate(() => {
        const scroll = document.querySelector('.gchat-scroll'); scroll.scrollTop = scroll.scrollHeight;
        document.querySelector('.gchat-composer').dispatchEvent(new PointerEvent('pointerenter'));
      });
      await page.waitForFunction(() => {
        const scroll = document.querySelector('.gchat-scroll');
        return document.querySelector('.gchat-composer textarea').offsetHeight >= 36 && scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight <= 1;
      }, null, {timeout: 5000});
      assert.deepEqual(errors, []);
    } finally { await browser.close(); }
  });

  test(`a chat without an input stays in place when the pointer comes and goes (motion: ${motion})`, {skip: !available}, async () => {
    const browser = await launch();
    try {
      const {page, errors} = await fixture(browser);
      await page.emulateMedia({reducedMotion: motion});
      await page.locator('.gchat-msg').first().waitFor();
      await page.mouse.move(950, 780);
      await page.evaluate(() => {
        controller.dispose();
        const pane = document.querySelector('#pane'); pane.replaceChildren();
        window.view = mountChatView(pane, {});
        view.render({composer: {hidden: true}, entries: entries.map(entry => ({key: entry.id, speaker: 'agent', text: entry.text}))});
      });
      await scrollUp(page, 30);
      const before = await place(page);
      await page.locator('.gchat-scroll').hover();
      await page.waitForTimeout(100);
      assert.deepEqual(await place(page), before, 'the pointer is over the chat');
      await page.mouse.move(950, 780);
      await page.waitForTimeout(100);
      assert.deepEqual(await place(page), before, 'the pointer has left');
      assert.deepEqual(errors, []);
    } finally { await browser.close(); }
  });

  test(`a reader who scrolled up stays in place when the input opens and folds (motion: ${motion})`, {skip: !available}, async () => {
    const browser = await launch();
    try {
      const {page, errors} = await fixture(browser);
      await page.emulateMedia({reducedMotion: motion});
      await page.locator('.gchat-msg').first().waitFor();
      await page.mouse.move(950, 780);
      await folded(page);
      // Far up, and just above the end: 60 px, a little more than what still counts as the end.
      for (const above of [800, 60]) {
        await scrollUp(page, above);
        const before = await place(page);
        await openChatInput(page);
        await page.waitForTimeout(100);
        assert.deepEqual(await place(page), before, `the input opened ${above} px above the end`);
        await page.mouse.move(950, 780);
        await folded(page);
        await page.waitForTimeout(100);
        assert.deepEqual(await place(page), before, `the input folded ${above} px above the end`);
      }
      const before = await place(page);
      await arrives(page, 'New reply below');
      await page.waitForFunction(() => document.querySelector('[data-id="new"]'));
      assert.deepEqual(await place(page), {...before, button: true}, 'a new reply moves nothing and shows the button');
      await openChatInput(page);
      await page.mouse.move(950, 780);
      await folded(page);
      await page.waitForTimeout(600);
      assert.deepEqual(await place(page), {...before, button: true}, 'the input opened and folded with a new reply below');
      assert.equal(await page.evaluate(readNew), false, 'a reply out of view stays unread');
      assert.deepEqual(errors, []);
    } finally { await browser.close(); }
  });
}
