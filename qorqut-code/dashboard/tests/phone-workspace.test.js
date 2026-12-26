'use strict';

const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const root = path.join(__dirname, '..');
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && !!executable && fs.existsSync(executable);

function stylesheetFiles() {
  const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
  return [...html.matchAll(/<link\b[^>]*rel=["']stylesheet["'][^>]*href=["']([^"']+)["'][^>]*>/gi)]
    .map(match => match[1])
    .filter(href => href.startsWith('/') && fs.existsSync(path.join(root, href.slice(1))))
    .map(href => path.join(root, href.slice(1)));
}

async function fixture(browser, {width = 390, height = 844, touch = true} = {}) {
  const page = await browser.newPage({
    viewport: {width, height},
    isMobile: touch,
    hasTouch: touch,
  });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.setContent(`<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head>
    <body class="agent-workspace-app"><div class="app"><section class="main"><div class="content" id="content">
      <div class="split global-agents agsplit" style="--ag-chat-fr:.5fr;--ag-pane-fr:.5fr">
        <button type="button" class="agents-settings" data-global-settings aria-label="Settings"><svg viewBox="0 0 24 24"></svg></button>
        <button type="button" class="agents-terminal" aria-label="Terminal" hidden><svg viewBox="0 0 24 24"></svg></button>
        <button type="button" class="agents-back" hidden>Back to Ordubashy</button>
        <section class="global-agent-session" aria-label="Agent session"><div class="chat agentchat" id="global-agent-chat">
          <textarea aria-label="Message" id="draft"></textarea>
        </div></section>
        <div class="agent-pane-divider" data-agent-pane-divider role="separator"></div>
        <aside class="tasks agpad" id="agpad" aria-label="Agent pane"><div>Work pane</div></aside>
        <section class="overseer-coming-soon" id="overseer-coming-soon" hidden>Unavailable</section>
      </div>
    </div></section></div></body></html>`);

  // Reuse every stylesheet referenced by index.html, in its declared cascade order.
  await page.addStyleTag({content: stylesheetFiles().map(file => fs.readFileSync(file, 'utf8')).join('\n')});
  await page.addScriptTag({path: path.join(root, 'js/phone-workspace.js')});
  await page.evaluate(() => {
    const shell = document.querySelector('.agsplit');
    // What the agents page provides.
    window.calls = [];
    window.watcher = null;
    window.globalWatcher = () => window.watcher;
    window.goGlobalTab = tab => calls.push(['settings', tab]);
    shell.openWatcher = async () => { calls.push(['watcher', shell.classList.contains('phone-show-work') ? 'screens' : 'chat']); return true; };
    shell.dataset.workspaceAgent = 'ordubashy';
    window.disposePhoneWorkspace = mountPhoneWorkspace(shell);
  });
  return {page, errors};
}

// Gives the pane a head with tabs; a tab click rebuilds the whole head, as agpadSetView does.
const paintPane = page => page.evaluate(() => {
  const paint = view => {
    const pad = document.querySelector('#agpad');
    pad.innerHTML = `<div class="thead nott"><div class="ttabs" role="tablist"><div class="tind"></div>${['focus', 'work'].map(v =>
      `<button class="ttab${v === view ? ' on' : ''}" role="tab" type="button" data-v="${v}" aria-label="${v === 'focus' ? 'Focus' : 'Work'}"><svg data-icon="${v}" viewBox="0 0 24 24"></svg></button>`).join('')}</div></div><div class="tbody" id="agpad-body">${view}</div>`;
    pad.querySelectorAll('.ttab').forEach(tab => { tab.onclick = () => paint(tab.dataset.v); });
  };
  paint('focus');
});

// The controls of the first row that are on screen do not cover each other or the content, and none leaves the screen.
async function firstRow(page, label) {
  const found = await page.evaluate(() => {
    const box = el => { const r = el.getBoundingClientRect(); return {name: el.className || el.textContent, x: r.x, y: r.y, right: r.right, bottom: r.bottom, width: r.width, height: r.height, cut: el.scrollWidth > el.clientWidth + 1}; };
    const shown = selector => [...document.querySelectorAll(selector)].filter(el => el.checkVisibility({visibilityProperty: true}));
    return {
      buttons: shown('.agsplit > :is(.agents-settings,.agents-terminal,.agents-back), .phone-switch button:not(.ttab)').map(box),
      content: shown('.agsplit > :is(.global-agent-session,.agpad,.overseer-coming-soon)').map(box),
      width: document.documentElement.scrollWidth, inner: innerWidth,
    };
  });
  assert.ok(found.width <= found.inner, `${label}: no horizontal page overflow`);
  assert.equal(found.content.length, 1, `${label}: one surface below the row`);
  for (const [i, a] of found.buttons.entries()) {
    assert.ok(a.width >= 44 && a.height >= 44, `${label}: ${a.name} is a full touch target`);
    assert.ok(a.x >= 0 && a.right <= found.inner + 1, `${label}: ${a.name} is on screen`);
    assert.ok(!a.cut, `${label}: ${a.name} shows all its words`);
    assert.ok(a.bottom <= found.content[0].y + 1, `${label}: ${a.name} is above the content`);
    for (const b of found.buttons.slice(i + 1)) {
      assert.ok(a.right <= b.x + 1 || b.right <= a.x + 1 || a.bottom <= b.y + 1 || b.bottom <= a.y + 1, `${label}: ${a.name} and ${b.name} overlap`);
    }
  }
  return found.buttons.map(button => button.name);
}

const browserTest = (name, fn) => test(name, {skip: !available && 'Local Playwright Chromium is unavailable'}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try { await fn(browser); } finally { await browser.close(); }
});

browserTest('phone workspace switches between Chat and Screens, survives rotation and preserves the draft', async browser => {
  const {page, errors} = await fixture(browser);
  try {
    const work = page.locator('[data-phone-work]');
    const chat = page.locator('[data-phone-chat]');
    const pad = page.locator('.agpad');
    const session = page.locator('.global-agent-session');
    const draft = page.locator('#draft');

    for (const [width, height] of [[320, 568], [390, 844], [844, 390]]) {
      await page.setViewportSize({width, height});
      await page.waitForFunction(() => Math.abs(document.querySelector('.agsplit').getBoundingClientRect().height - visualViewport.height) < 2);
      assert.ok(await page.locator('.agsplit').evaluate(el => el.scrollHeight <= el.clientHeight + 1), 'shell fits without stacked scrolling');
      assert.equal(await work.isVisible(), true, `${width}x${height}: Work control visible`);
      assert.equal(await chat.isVisible(), true, `${width}x${height}: Chat control visible`);
      assert.equal(await pad.isVisible(), false, `${width}x${height}: Chat is the default`);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${width}x${height}: no horizontal page overflow`);
      for (const button of [work, chat]) {
        const box = await button.boundingBox();
        assert.ok(box && box.width >= 44 && box.height >= 44, `${width}x${height}: touch target is at least 44px`);
      }
    }

    await page.setViewportSize({width: 390, height: 844});
    await draft.fill('unsent draft across workspace switches');
    await work.click();
    assert.equal(await pad.isVisible(), true, 'Work opens the agent pane');
    assert.equal(await session.isVisible(), false, 'Work hides Chat');
    assert.equal(await page.locator('.agsplit').evaluate(node => node.classList.contains('pad-off')), false);

    // A portrait/landscape change must keep the selected surface and draft intact.
    await page.setViewportSize({width: 844, height: 390});
    assert.equal(await pad.isVisible(), true, 'rotation keeps Work selected');
    await page.goBack();
    await session.waitFor({state: 'visible'});
    await work.tap();
    await chat.tap();
    assert.equal(await session.isVisible(), true, 'Chat returns');
    assert.equal(await pad.isVisible(), false, 'Chat hides Work');
    assert.equal(await draft.inputValue(), 'unsent draft across workspace switches');

    await page.setViewportSize({width: 1280, height: 800});
    await work.waitFor({state:'hidden'});
    assert.equal(await work.isVisible(), false, 'phone controls are absent on desktop');
    assert.equal(await chat.isVisible(), false, 'phone controls are absent on desktop');
    assert.equal(await session.isVisible(), true, 'desktop Chat remains visible');
    assert.equal(await pad.isVisible(), true, 'desktop keeps the split pane visible');
    const columns = await page.locator('.agsplit').evaluate(node => getComputedStyle(node).gridTemplateColumns.split(' ').length);
    assert.ok(columns >= 2, `desktop uses a split layout (${columns} grid columns)`);
    assert.deepEqual(errors, []);
  } finally {
    await page.evaluate(() => window.disposePhoneWorkspace?.());
    await page.close();
  }
});

browserTest('phone controls stay out of gated mode and respect the pane-off state', async browser => {
  const {page} = await fixture(browser);
  try {
    const shell = page.locator('.agsplit');
    await shell.evaluate(node => node.classList.add('overseer-gated'));
    assert.equal(await page.locator('.phone-switch').isVisible(), false, 'gated mode hides the phone workspace switch');

    await shell.evaluate(node => node.classList.remove('overseer-gated'));
    assert.equal(await page.locator('[data-phone-work]').isVisible(), true);
    await shell.evaluate(node => node.classList.add('pad-off'));
    assert.equal(await page.locator('.phone-switch').isVisible(), false, 'pad-off hides the switch');
    assert.equal(await page.locator('.agpad').isVisible(), false, 'pad-off keeps Work hidden');
  } finally {
    await page.evaluate(() => window.disposePhoneWorkspace?.());
    await page.close();
  }
});

browserTest('Settings, Terminal and Back to Ordubashy keep their places, with or without the switch bar', async browser => {
  const {page, errors} = await fixture(browser);
  try {
    await paintPane(page);
    const shell = page.locator('.agsplit'), gear = page.locator('.agents-settings');
    const show = (selector, on) => page.locator(selector).evaluate((el, on) => { el.hidden = !on; }, on);
    for (const [width, height] of [[320, 568], [390, 844], [844, 390]]) {
      await page.setViewportSize({width, height});
      for (const [terminals, away] of [[false, false], [true, false], [false, true], [true, true]]) {
        await show('.agents-terminal', terminals);
        await show('.agents-back', away);
        const label = `${width}x${height}${terminals ? ' terminals' : ''}${away ? ' away' : ''}`;
        const names = await firstRow(page, label);
        for (const [name, on] of [['agents-settings', true], ['agents-terminal', terminals], ['agents-back', away]]) {
          assert.equal(names.includes(name), on, `${label}: ${name}`);
        }
        const box = await gear.boundingBox();
        assert.ok(box.x <= 12 && box.y <= 12, `${label}: Settings is at the top left`);
      }
    }
    await page.setViewportSize({width: 390, height: 844});
    await show('.agents-terminal', false);
    // Where the switch bar is hidden (the shell, the pane off, the unavailable Overseer), the buttons stay.
    for (const state of ['pad-off', 'overseer-gated', 'shell']) {
      await shell.evaluate((node, state) => {
        node.classList.toggle('pad-off', state === 'pad-off');
        node.classList.toggle('overseer-gated', state === 'overseer-gated');
        node.querySelector('#overseer-coming-soon').hidden = state !== 'overseer-gated';
        node.querySelector('#global-agent-chat').closest('section').style.display = state === 'overseer-gated' ? 'none' : '';
        node.querySelector('#agpad').hidden = state === 'shell';
      }, state);
      await page.locator('.phone-switch').waitFor({state: 'hidden'});
      assert.deepEqual(await firstRow(page, state), ['agents-settings', 'agents-back'], state);
    }
    await shell.evaluate(node => { node.querySelector('#agpad').hidden = false; });
    await page.locator('[data-phone-work]').click();
    assert.equal(await gear.isVisible(), false, 'Screens has its own Settings line');
    assert.ok((await firstRow(page, 'Screens')).includes('agents-back'), 'the way back stays on Screens');
    assert.deepEqual(errors, []);
  } finally {
    await page.evaluate(() => window.disposePhoneWorkspace?.());
    await page.close();
  }
});

browserTest('on the Screens side the menu of views lists the pane tabs, then the Watcher and Settings', async browser => {
  const {page, errors} = await fixture(browser);
  try {
    await paintPane(page);
    const views = page.locator('[data-phone-work-nav]');
    const gear = page.locator('.agents-settings');
    const name = page.locator('.phone-switch strong');
    const watcher = page.getByRole('button', {name: 'Watcher', exact: true});
    const settings = page.locator('[data-phone-settings]');
    assert.equal(await views.isVisible(), false, 'Chat has no views menu');
    assert.equal(await gear.isVisible(), true);

    await page.locator('[data-phone-work]').click();
    assert.equal(await views.isVisible(), true, 'Work shows the work views menu');
    assert.equal(await gear.isVisible(), false, 'Work hides the gear');
    assert.equal(await name.isVisible(), false, 'Work hides the agent name');
    assert.equal(await views.locator('svg[data-icon]').getAttribute('data-icon'), 'focus');
    assert.equal(await page.locator('#agpad .ttabs').isVisible(), false, 'the tab row is folded into the menu');
    const box = await views.boundingBox();
    assert.ok(box.width >= 44 && box.height >= 44, 'menu button is a full touch target');

    await views.click();
    assert.equal(await views.getAttribute('aria-expanded'), 'true');
    const work = page.locator('#agpad .ttab[data-v="work"]');
    assert.equal(await work.isVisible(), true, 'the menu lists every tab');
    const bar = await page.locator('.phone-switch').boundingBox(), item = await work.boundingBox();
    assert.ok(item.y >= bar.y + bar.height - 1, 'the list opens below the bar');
    assert.equal(await settings.isVisible(), true);
    assert.equal(await watcher.isVisible(), false, 'no line without a Watcher');
    await work.click();
    assert.equal(await views.getAttribute('aria-expanded'), 'false', 'choosing a view closes the menu');
    assert.equal(await page.locator('#agpad-body').textContent(), 'work');
    assert.equal(await views.locator('svg[data-icon]').getAttribute('data-icon'), 'work', 'the menu shows the chosen view');
    assert.match(await views.getAttribute('aria-label'), /Work selected/);

    await views.click();
    await page.keyboard.press('Escape');
    assert.equal(await views.getAttribute('aria-expanded'), 'false', 'Escape closes the menu');
    await views.click();
    await page.mouse.click(300, 700);
    assert.equal(await views.getAttribute('aria-expanded'), 'false', 'a tap outside closes the menu');

    // The Watcher can appear while the page is open; its line is above Settings.
    await page.evaluate(() => { window.watcher = {agent_id: 'watcher'}; });
    await views.click();
    const above = await watcher.boundingBox(), below = await settings.boundingBox();
    assert.ok(above.y < below.y, 'Watcher is above Settings');
    await settings.click();
    assert.equal(await views.getAttribute('aria-expanded'), 'false');
    await views.click();
    await watcher.click();
    assert.deepEqual(await page.evaluate(() => calls), [['settings', 'settings'], ['watcher', 'chat']]);
    assert.equal(await page.locator('.global-agent-session').isVisible(), true, 'the Watcher opens on the Chat side');
    await page.goBack();
    await views.waitFor({state: 'visible'});

    await page.locator('[data-phone-chat]').click();
    assert.equal(await gear.isVisible(), true, 'Chat brings back the gear');
    assert.equal(await views.isVisible(), false);
    await page.setViewportSize({width: 1280, height: 800});
    await page.locator('.phone-switch').waitFor({state: 'hidden'});
    assert.equal(await page.locator('#agpad .ttabs').isVisible(), true, 'desktop keeps the tab row');
    assert.equal(await watcher.isVisible(), false, 'the lines belong to the phone menu');
    assert.equal(await settings.isVisible(), false);
    assert.deepEqual(errors, []);
  } finally {
    await page.evaluate(() => window.disposePhoneWorkspace?.());
    await page.close();
  }
});

browserTest('the Chat button marks a reply of the agent whose chat it shows, and a notification opens that chat', async browser => {
  const {page, errors} = await fixture(browser);
  try {
    await page.evaluate(() => {
      window.coreData = data => data;
      window.api = async () => ({items: [{id: 'reply', kind: 'global', agent_id: 'applier', chat: true, unread: true}]});
      window.loadGlobalAgentProfiles = async () => [];
      window.globalAgentProfile = id => ({agent_id: id});
      window.primaryAgent = () => true;
      window.tabHiddenFor = () => false;
      window.onTabBack = () => {};
      window.agentsOpen = async (id, options) => { calls.push(['open', id, options]); return true; };
    });
    await page.addScriptTag({path: path.join(root, 'js/reply-notifications.js')});
    const dot = page.locator('[data-phone-chat] .chat-unread-dot');
    await page.locator('[data-phone-work]').click();
    await page.evaluate(() => replyNotifications.refresh());
    assert.equal(await dot.count(), 0, 'another agent replied, not the one on screen');
    await page.evaluate(() => {
      const shell = document.querySelector('.agsplit');
      shell.dataset.workspaceAgent = 'applier';
      shell.phoneSelect('Learning Applier', true);
    });
    assert.equal(await dot.count(), 1);
    await page.locator('[data-phone-chat]').click();
    assert.equal(await dot.count(), 0, 'its chat is on screen');
    await page.evaluate(() => replyNotifications.open({kind: 'global', agent_id: 'applier'}));
    assert.deepEqual(await page.evaluate(() => calls), [['open', 'applier', {chat: true}]]);
    assert.deepEqual(errors, []);
  } finally {
    await page.evaluate(() => window.disposePhoneWorkspace?.());
    await page.close();
  }
});

browserTest('rotation keeps the newest reply visible without pulling readers out of history', async browser => {
  const {page, errors} = await fixture(browser, {width:320, height:568});
  try {
    await page.evaluate(() => {
      window.esc = text => String(text ?? '');
      window.agentGlyph = () => '';
      document.querySelector('#global-agent-chat').innerHTML =
        '<div class="gchat-view-host"><div class="gchat" data-global-chat="atlas"></div></div>';
    });
    for (const name of ['feedback','safe-links','chat-view']) await page.addScriptTag({path:path.join(root,'js',name+'.js')});
    await page.evaluate(() => {
      const view = mountChatView(document.querySelector('.gchat'), {onFiles(){}, olderOnScroll:true});
      const entries = Array.from({length:30}, (_,i) => ({
        key:'message'+i, id:String(i), position:i, timestamp:1700000000000+i,
        speaker:i%2 ? 'agent' : 'user', text:'Please review the release notes before the team publishes the update.'
      }));
      view.render({entries, composer:{placeholder:'Message Atlas…'}}, {scroll:'bottom'});
    });
    const resize = async (width,height) => {
      await page.setViewportSize({width,height});
      await page.waitForFunction(() => Math.abs(document.querySelector('.agsplit').getBoundingClientRect().height - visualViewport.height) < 2);
      await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
    };
    const feed = page.locator('.gchat-scroll');
    const gap = () => feed.evaluate(el => el.scrollHeight-el.clientHeight-el.scrollTop);
    await resize(320,568);
    assert.ok(await gap() < 2);
    await resize(844,390);
    assert.ok(await gap() < 2, 'latest reply remains above the composer');
    await feed.evaluate(el => { el.scrollTop = 100; });
    await page.waitForFunction(() => document.querySelector('.gchat-scroll').scrollTop === 100);
    await resize(844,330);
    assert.ok(await gap() > 100, 'resizing does not jump back to the newest reply');
    assert.deepEqual(errors,[]);
  } finally {
    await page.close();
  }
});

browserTest('a file tapped in Chat shows at once, and Close or Back returns to the chat', async browser => {
  const {page, errors} = await fixture(browser);
  try {
    const source = fs.readFileSync(path.join(root, 'js/agent-workspace.js'), 'utf8');
    const start = source.indexOf('async function agentFilePreviewOpen'), end = source.indexOf('// Exact record links', start);
    assert.ok(start >= 0 && end > start);
    await page.evaluate(code => {
      document.querySelector('#agpad').innerHTML = '<section class="agfocus-surface"><button type="button" data-surface-close>Close</button><div data-host></div></section>';
      window.embeddedAgentPane = false;
      window.say = () => {};
      // As in agentpane.js: Close lets go of the mounted content, and what it registered, in a microtask of its own click handler.
      window.focusExpansion = {async open(spec) {
        const host = document.querySelector('[data-host]'), cleanups = [];
        let live = true;
        const session = {isCurrent: () => live, addHeaderAction() {}, onDispose: fn => cleanups.push(fn),
          async close() { if (!live) return false; live = false; cleanups.splice(0).forEach(fn => fn()); return true; }};
        document.querySelector('[data-surface-close]').onclick = () => { Promise.resolve().then(() => session.close()); };
        session.onDispose(spec.mount(host, session));
        return session;
      }};
      (0, eval)(code);
    }, source.slice(start, end));
    const open = () => page.evaluate(() => agentFilePreviewOpen({href: 'x', title: 'clip.mp4'}));
    await page.evaluate(() => { window.chatViewReferenceTarget = () => ({viewer: true, url: {pathname: '/files/view', href: 'about:blank', search: ''}}); });
    const session = page.locator('.global-agent-session'), preview = page.locator('.agent-file-preview');
    for (const leave of [() => page.locator('[data-surface-close]').tap(), () => page.goBack()]) {
      assert.equal(await open(), true);
      assert.equal(await preview.isVisible(), true, 'the file is on screen, not in the hidden pane');
      await leave();
      await session.waitFor({state: 'visible'});
      await preview.waitFor({state: 'detached'});
    }
    await page.locator('[data-phone-work]').tap();
    await open();
    await page.locator('[data-surface-close]').tap();
    await preview.waitFor({state: 'detached'});
    assert.equal(await page.locator('.agpad').isVisible(), true, 'a file opened from Work closes back to Work');
    assert.deepEqual(errors, []);
  } finally {
    await page.evaluate(() => window.disposePhoneWorkspace?.());
    await page.close();
  }
});
