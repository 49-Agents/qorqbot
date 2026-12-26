const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* optional local browser test dependency */ }
const available = !!chromium && fs.existsSync(chromium.executablePath());

test('Connections renders browser readiness and the extensions, with treg set up by a key on its contract card', {skip: !available && 'Playwright Chromium unavailable'}, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1120, height: 900}});
    await page.setContent('<main id="panel"></main>');
    await page.addStyleTag({content: `:root{--bg:#111820;--elevated:#1c2730;--wash:#19232c;--hover:#29353f;--fg:#f3f7f7;--fg-2:#b8c6c9;--fg-3:#809398;--line-2:#34424a;--ok:#83c398;--warn:#e5b572;--accent:#a2d7b3;--mono:monospace;--r:12px;--r-lg:17px;--r-sm:8px;--r-full:999px}body{margin:0;background:var(--bg);color:var(--fg);font-family:Arial,sans-serif}main{max-width:980px;margin:35px auto;padding:0 20px}button{background:var(--fg);border:0;border-radius:7px;padding:8px 14px;cursor:pointer}.quiet{background:var(--hover);color:var(--fg)}`});
    await page.addStyleTag({path: path.join(__dirname, '../css/connectors.css')});
    await page.evaluate(() => {
      window.esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
      window.coreData = value => value;
      window.browserState = {kind: 'built_in', tool_installed: true, chrome_installed: true, ready: false, state: 'missing',
        explanation: 'The browser hasn’t been set up yet. Press Retry setup.', agents: [{name: 'Ordubashy', connected: false}]};
      window.treg = {status: 'not_set_up', note: null};
      window.sent = [];
      // treg follows the extension contract: one card drawn from its entry, its key typed on that card.
      window.tregEntry = () => ({id: 'treg', kind: 'contract', name: 'treg',
        summary: 'Agents look up live data when a task needs it, through one treg key.', version: '1.0.0', delivery: 'built-in',
        status: window.treg.status, note: window.treg.note, can_set_up: true, restarting: false, result: null, failed: false,
        setup: {kind: 'key', fields: [{id: 'key', label: 'treg key', secret: true}]},
        agents: [{agent_id: 'a1', name: 'Ordubashy', role: 'ordubashy', on: true, in_effect: window.treg.status === 'ready'}],
        offers: []});
      window.api = async url => url === '/root/browser-setup' ? window.browserState : url === '/root/browser-accounts' ? {sites: []} :
        {platform: 'linux', clients: [],
          connectors: [window.tregEntry()]};
      window.post = async (url, body) => {
        window.sent.push({url, body});
        if (url === '/root/browser-setup' && body.action === 'retry') {
          window.browserState = {...window.browserState, ready: true, state: 'healthy', explanation: '',
            agents: [{name: 'Ordubashy', connected: true}]};
          return window.browserState;
        }
        if (url === '/root/connections/treg') {
          if (body.values.key === 'refused-by-treg-0000') throw new Error('treg did not accept this key.');
          window.treg = {status: 'ready', note: null};
          return window.tregEntry();
        }
        return window.api(url);
      };
    });
    await page.addScriptTag({path: path.join(__dirname, '../js/extension-cards.js')});
    await page.addScriptTag({path: path.join(__dirname, '../js/connectors.js')});
    await page.evaluate(() => connectorsPanel.mount(document.querySelector('#panel')));
    await assert.doesNotReject(() => page.locator('[data-cx-browser-status]').getByText('Setup needed').waitFor());
    assert.deepEqual(await page.locator('[data-cx-list] [data-cx-card]').evaluateAll(cards => cards.map(card => card.dataset.cxCard)), ['treg']);
    assert.equal(await page.locator('[data-cx-extensions]').isVisible(), true);
    assert.equal(await page.locator('details.cx-direct, [data-cx-progress], [data-cx-refresh]').count(), 0);
    assert.doesNotMatch(await page.locator('#panel').textContent(), /claude\.ai|Claude connectors|Gmail/);
    assert.equal(await page.locator('[data-cx-browser] [data-cx-action]').count(), 0);
    await page.locator('[data-cx-browser-retry]').click();
    await page.locator('[data-cx-browser-status]').getByText('Ready').waitFor();
    // treg's key: the form opens from Set up, a refused key stays in the open form with the reason, a good one makes it ready.
    const tregCard = page.locator('[data-cx-card="treg"]');
    assert.equal(await tregCard.locator('[data-ext-form]').count(), 1);
    assert.equal(await tregCard.locator('[data-ext-form]').isVisible(), false);
    await tregCard.getByRole('button', {name: 'Set up'}).click();
    await tregCard.locator('input[name="key"]').fill('refused-by-treg-0000');
    await tregCard.getByRole('button', {name: 'Save', exact: true}).click();
    await tregCard.locator('[data-ext-error]').getByText('treg did not accept this key.').waitFor();
    assert.equal(await tregCard.locator('.cx-status').textContent(), 'Not set up');
    await tregCard.locator('input[name="key"]').fill('  made-up-treg-key-for-tests  ');
    await tregCard.getByRole('button', {name: 'Save', exact: true}).click();
    await tregCard.locator('.cx-status').getByText('Ready').waitFor();
    assert.deepEqual(await page.evaluate(() => window.sent.at(-1)),
      {url: '/root/connections/treg', body: {action: 'accept', values: {key: 'made-up-treg-key-for-tests'}}});
    assert.equal(await tregCard.locator('[data-ext-form]').count(), 0, 'a ready key set-up keeps no form');
    assert.equal(await page.locator('[data-cx-browser]').evaluate(element => element.scrollWidth <= element.clientWidth), true);
    if (process.env.CONNECTIONS_SCREENSHOT_DIR)
      await page.screenshot({path: path.join(process.env.CONNECTIONS_SCREENSHOT_DIR, 'connections-desktop.png'), fullPage: true});
    await page.setViewportSize({width: 390, height: 850});
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    if (process.env.CONNECTIONS_SCREENSHOT_DIR)
      await page.screenshot({path: path.join(process.env.CONNECTIONS_SCREENSHOT_DIR, 'connections-mobile.png'), fullPage: true});
  } finally { await browser.close(); }
});

// A 1 x 1 PNG: what the image route of a pairing card answers.
const CODE = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg==', 'base64');

// A pairing card (WhatsApp is one) in a real page: its requests and its code image are answered here, and the clock is the
// test's, so the five seconds between two reads pass at once.
async function pairingPage(browser, first) {
  const page = await browser.newPage({viewport: {width: 1120, height: 900}});
  const server = {up: true, images: 0};
  await page.route('**/api/root/connections/linked/image', route => {
    server.images += 1;
    if (server.up) route.fulfill({contentType: 'image/png', body: CODE}); else route.fulfill({status: 404, body: ''});
  });
  // A real origin, so the code image's relative address is requested (and answered here) instead of failing to load.
  await page.route('http://qorqbot.test/', route => route.fulfill({contentType: 'text/html', body: '<main id="panel"></main>'}));
  await page.clock.install();
  await page.goto('http://qorqbot.test/');
  await page.addStyleTag({path: path.join(__dirname, '../css/connectors.css')});
  await page.evaluate(first => {
    window.esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
    window.coreData = value => value;
    window.paired = {id: 'linked', kind: 'contract', name: 'Linked', summary: 'Pairs with a phone by a code.', version: '1.0.0', delivery: 'built-in',
      status: first, note: null, can_set_up: true, setup: {kind: 'pairing', fields: []}, agents: [], offers: [], result: null, restarting: false};
    window.sent = [];
    window.api = async url => url === '/root/browser-setup' ? {kind: 'built_in', tool_installed: true, chrome_installed: true, ready: true, state: 'healthy', explanation: '', agents: []}
      : url === '/root/browser-accounts' ? {sites: []} : {platform: 'linux', clients: [], connectors: [structuredClone(window.paired)]};
    window.post = async (url, body) => {
      window.sent.push({url, body});
      if (body.action === 'start') window.paired = {...window.paired, status: 'setting_up', note: null};
      if (body.action === 'cancel' || body.action === 'disconnect') window.paired = {...window.paired, status: 'not_set_up', note: null};
      return structuredClone(window.paired);
    };
    window.refreshes = () => window.sent.filter(item => item.body.action === 'refresh').length;
  }, first);
  await page.addScriptTag({path: path.join(__dirname, '../js/extension-cards.js')});
  await page.addScriptTag({path: path.join(__dirname, '../js/connectors.js')});
  await page.evaluate(() => connectorsPanel.mount(document.querySelector('#panel')));
  // Lets five seconds pass, again and again until the page says `condition` is true.
  const advance = async condition => {
    for (let step = 0; step < 12; step += 1) {
      if (await page.evaluate(condition)) return;
      await page.clock.fastForward(5000);
      await page.waitForTimeout(50);
    }
    assert.fail(`never became true: ${condition}`);
  };
  return {page, server, advance, card: page.locator('[data-cx-card="linked"]')};
}

test('a pairing card links a phone: its code and a refresh every five seconds while setting up, then Linked by itself', {skip: !available && 'Playwright Chromium unavailable'}, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const {page, server, advance, card} = await pairingPage(browser, 'not_set_up');
    await card.locator('.cx-status').getByText('Not set up').waitFor();
    assert.equal(await card.getByRole('button', {name: 'Link a phone'}).isVisible(), true);
    assert.doesNotMatch(await card.textContent(), /not available yet/);
    assert.equal(await card.locator('img').count(), 0);
    assert.equal(await page.evaluate(() => window.refreshes()), 0, 'nothing is read while it is not set up');
    // Link a phone sends start; the card then asks for its status at once and reads its code.
    await card.getByRole('button', {name: 'Link a phone'}).click();
    await card.locator('.cx-status').getByText('Setting up').waitFor();
    const image = await card.locator('img[data-ext-pair-image]').elementHandle();
    await page.waitForFunction(element => element.complete && element.naturalWidth > 0 && element.src.startsWith('blob:'), image);
    assert.deepEqual(await page.evaluate(() => window.sent.slice(0, 2)), [
      {url: '/root/connections/linked', body: {action: 'start'}}, {url: '/root/connections/linked', body: {action: 'refresh'}}]);
    assert.equal(await card.getByRole('button', {name: 'Cancel'}).isVisible(), true);
    assert.equal(await card.getByText('Waiting for the code…').count(), 0);
    // Five seconds later both are read again; an answer that changes nothing leaves the image element alone.
    await advance(() => window.refreshes() >= 2);
    await page.waitForFunction(() => window.refreshes() >= 2);
    assert.ok(server.images >= 2);
    assert.equal(await image.evaluate(element => element.isConnected), true);
    // No code right now: no image at all, only the line, and the status stays Setting up.
    server.up = false;
    await advance(() => !document.querySelector('img[data-ext-pair-image]'));
    await card.getByText('Waiting for the code…').waitFor();
    assert.equal(await card.locator('.cx-status').textContent(), 'Setting up');
    assert.equal(await card.locator('img').count(), 0);
    server.up = true;
    await advance(() => !!document.querySelector('img[data-ext-pair-image]'));
    await card.locator('img[data-ext-pair-image]').waitFor();
    assert.equal(await card.getByText('Waiting for the code…').count(), 0);
    // The phone is linked: the answer repaints the card as Linked, with Disconnect and no code.
    await page.evaluate(() => { window.paired = {...window.paired, status: 'ready'}; });
    await advance(() => !!document.querySelector('[data-ext-linked]'));
    assert.equal(await card.locator('[data-ext-linked]').textContent(), 'Linked');
    assert.equal(await card.locator('.cx-status').textContent(), 'Ready');
    assert.equal(await card.locator('img').count(), 0);
    assert.equal(await card.getByRole('button', {name: 'Disconnect'}).isVisible(), true);
    assert.equal(await card.getByRole('button', {name: 'Link a phone'}).count(), 0);
    // Nothing is read once it is linked.
    const [refreshed, read] = [await page.evaluate(() => window.refreshes()), server.images];
    for (let step = 0; step < 3; step += 1) { await page.clock.fastForward(5000); await page.waitForTimeout(50); }
    assert.equal(await page.evaluate(() => window.refreshes()), refreshed);
    assert.equal(server.images, read);
    // Disconnect forgets the pairing and offers to link again.
    await card.getByRole('button', {name: 'Disconnect'}).click();
    assert.notEqual(await page.evaluate(() => window.sent.at(-1).body.action), 'disconnect', 'the card asks first');
    await card.locator('[data-ext-ask="disconnect"]').getByRole('button', {name: 'Disconnect'}).click();
    await card.getByRole('button', {name: 'Link a phone'}).waitFor();
    assert.equal(await page.evaluate(() => window.sent.at(-1).body.action), 'disconnect');
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  } finally { await browser.close(); }
});

test('a code that is not scanned in time: the card goes back to not set up with its note, shows no code and stops reading', {skip: !available && 'Playwright Chromium unavailable'}, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    // The card is already setting up when the page opens: its status is asked for once at once, and the code is read.
    const {page, server, advance, card} = await pairingPage(browser, 'setting_up');
    await card.locator('img[data-ext-pair-image]').waitFor();
    await page.waitForFunction(() => window.refreshes() >= 1);
    assert.deepEqual(await page.evaluate(() => window.sent[0]), {url: '/root/connections/linked', body: {action: 'refresh'}});
    // A page that is not visible reads nothing; it reads again when it is visible again.
    await page.evaluate(() => Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => 'hidden'}));
    const hidden = await page.evaluate(() => window.refreshes());
    for (let step = 0; step < 3; step += 1) { await page.clock.fastForward(5000); await page.waitForTimeout(50); }
    assert.equal(await page.evaluate(() => window.refreshes()), hidden);
    await page.evaluate(() => {
      Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => 'visible'});
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await page.waitForFunction(count => window.refreshes() > count, hidden);
    // The code expires: the answer is not set up with a note, and the image route has no code any more.
    server.up = false;
    await page.evaluate(() => { window.paired = {...window.paired, status: 'not_set_up', note: 'The code was not scanned in time. Link the phone again.'}; });
    await advance(() => document.querySelector('[data-cx-card="linked"] .cx-status').textContent === 'Not set up');
    await card.getByText('The code was not scanned in time. Link the phone again.').waitFor();
    assert.equal(await card.locator('img').count(), 0, 'no image of the code that is gone');
    assert.equal(await card.getByText('Waiting for the code…').count(), 0);
    assert.equal(await card.getByRole('button', {name: 'Link a phone'}).isVisible(), true);
    assert.equal(await card.getByRole('button', {name: 'Cancel'}).count(), 0);
    assert.doesNotMatch(await card.textContent(), /not available yet/);
    // And it reads no more.
    const [refreshed, read] = [await page.evaluate(() => window.refreshes()), server.images];
    for (let step = 0; step < 3; step += 1) { await page.clock.fastForward(5000); await page.waitForTimeout(50); }
    assert.equal(await page.evaluate(() => window.refreshes()), refreshed);
    assert.equal(server.images, read);
  } finally { await browser.close(); }
});

test('without an installed Chrome the card follows the download of Qorqbot’s own browser', {skip: !available && 'Playwright Chromium unavailable'}, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1120, height: 900}});
    await page.setContent('<main id="panel"></main>');
    await page.addStyleTag({path: path.join(__dirname, '../css/connectors.css')});
    await page.evaluate(() => {
      window.esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
      window.coreData = value => value;
      window.sent = [];
      window.setup = chrome => ({kind: 'built_in', tool_installed: true, chrome_installed: false, ready: false, managed_chrome: chrome,
        state: 'unsupported', explanation: 'Install Chrome, then press Retry setup.', agents: [{name: 'Ordubashy', connected: false}]});
      window.browserState = window.setup({state: 'downloading', explanation: 'Qorqbot is downloading its own browser (about 200 MB). This card updates by itself.'});
      window.api = async url => url === '/root/browser-setup' ? window.browserState : url === '/root/browser-accounts' ? {sites: []}
        : {platform: 'linux', clients: [], connectors: []};
      window.post = async (url, body) => { window.sent.push({url, body}); return window.browserState; };
    });
    await page.addScriptTag({path: path.join(__dirname, '../js/connectors.js')});
    await page.evaluate(() => connectorsPanel.mount(document.querySelector('#panel')));
    const status = page.locator('[data-cx-browser-status]'), detail = page.locator('[data-cx-browser-detail]');
    await status.getByText('Downloading').waitFor();
    assert.match(await detail.textContent(), /downloading its own browser/);
    assert.doesNotMatch(await detail.textContent(), /Install/);
    // The owner's words for a failure replace the old "install Chrome" dead end, and Retry setup is offered.
    await page.evaluate(() => { window.browserState = window.setup({state: 'failed', explanation: 'Qorqbot couldn’t download its own browser. Check this computer’s internet connection.'}); });
    await status.getByText('Download failed').waitFor();
    assert.match(await detail.textContent(), /internet connection/);
    assert.equal(await page.locator('[data-cx-browser-retry]').isEnabled(), true);
    await page.locator('[data-cx-browser-retry]').click();
    assert.deepEqual(await page.evaluate(() => window.sent.at(-1)), {url: '/root/browser-setup', body: {action: 'retry'}});
    // A build that cannot start on this computer is the one case that still asks for Google Chrome.
    await page.evaluate(() => { window.browserState = window.setup({state: 'unusable', explanation: 'Qorqbot’s own browser didn’t start on this computer. Install Google Chrome from google.com/chrome, then press Retry setup.'}); });
    await page.locator('[data-cx-browser-retry]').click();
    await status.getByText('Chrome needed').waitFor();
    assert.match(await detail.textContent(), /google\.com\/chrome/);
    // A server from before the download existed sends no state: the card says what it always said.
    await page.evaluate(() => { window.browserState = window.setup(undefined); });
    await page.locator('[data-cx-browser-retry]').click();
    await detail.getByText(/isn’t installed on this computer/).waitFor();
    assert.equal(await status.textContent(), 'Chrome needed');
  } finally { await browser.close(); }
});

test('website sign-ins are led by Ordubashy; Settings lists them, writes the request in Chat and asks before signing out', {skip: !available && 'Playwright Chromium unavailable'}, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1120, height: 900}});
    await page.setContent('<main id="panel"></main>');
    await page.addStyleTag({path: path.join(__dirname, '../css/connectors.css')});
    await page.evaluate(() => {
      window.esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
      window.coreData = value => value;
      window.sent = []; window.refuse = true; window.opened = [];
      window.accounts = {sites: [{site: 'slack.com', session_saved: true}, {site: 'notion.so', session_saved: false}]};
      window.globalRosterAgent = () => true;
      window.loadGlobalAgentProfiles = async () => [{agent_id: 'lead', role: {id: 'ordubashy'}}];
      window.selectGlobal = async () => { window.opened.push('agents'); };
      window.globalAgentsNavigate = async (id, options) => {
        window.opened.push([id, options]);
        document.body.insertAdjacentHTML('beforeend', '<div id="global-agent-chat"><form class="gchat-composer"><textarea>half a message</textarea></form></div>');
        return true;
      };
      window.api = async url => url === '/root/browser-accounts' ? window.accounts : url === '/root/browser-setup'
        ? {kind: 'built_in', tool_installed: true, chrome_installed: true, ready: true, state: 'healthy', agents: [{name: 'Ordubashy', connected: true}]}
        : {platform: 'linux', clients: [], connectors: []};
      window.post = async (url, body) => {
        window.sent.push(body);
        if (window.refuse) { window.refuse = false; throw new Error('The browser is busy.'); }
        window.accounts = {sites: window.accounts.sites.filter(item => item.site !== body.site)};
        return window.accounts;
      };
    });
    await page.addScriptTag({path: path.join(__dirname, '../js/connectors.js')});
    await page.evaluate(() => connectorsPanel.mount(document.querySelector('#panel')));
    await page.locator('[data-cx-site="slack.com"]').getByText('Session saved', {exact: true}).waitFor();
    assert.match(await page.locator('[data-cx-accounts]').textContent(), /can’t block those actions in code/);
    assert.equal(await page.locator('[data-cx-site="notion.so"] [data-cx-site-choose]').textContent(), 'Remove');
    // Signing out asks in the row; a refusal is said there, with the question still open.
    const slack = page.locator('[data-cx-site="slack.com"]');
    await slack.locator('[data-cx-site-choose]').click();
    await slack.getByText('Sign out of slack.com? Your agents can’t use it until you sign in again.').waitFor();
    assert.deepEqual(await page.evaluate(() => window.sent), [], 'nothing is sent before the answer');
    await slack.getByRole('button', {name: 'Sign out'}).click();
    await slack.locator('[data-cx-site-error]').getByText('The browser is busy.').waitFor();
    await slack.getByRole('button', {name: 'Sign out'}).click();
    await slack.waitFor({state: 'detached'});
    assert.deepEqual(await page.evaluate(() => window.sent), Array(2).fill({action: 'sign_out', site: 'slack.com'}));
    // Connect a website writes the request in Ordubashy's chat, under text already waiting there, and sends nothing.
    await page.locator('[data-cx-connect]').click();
    await page.locator('[data-cx-connect-form] input[name="site"]').fill('Slack');
    await page.getByRole('button', {name: 'Open Chat'}).click();
    await page.waitForFunction(() => document.querySelector('#global-agent-chat textarea')?.value === 'half a message\nconnect my Slack');
    assert.deepEqual(await page.evaluate(() => window.opened), ['agents', ['lead', {chat: true}]]);
    assert.equal(await page.evaluate(() => window.sent.length), 2);
  } finally { await browser.close(); }
});

test('every agent uses the one Shared browser, so Settings offers no browser choice', {skip: !available && 'Playwright Chromium unavailable'}, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1120, height: 900}});
    await page.setContent('<main id="panel"></main>');
    await page.addStyleTag({path: path.join(__dirname, '../css/connectors.css')});
    await page.evaluate(() => {
      window.esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
      window.coreData = value => value;
      window.browserState = {kind: 'built_in', tool_installed: true, chrome_installed: true, ready: true, state: 'healthy', agents: [
        {agent_id: 'lead', name: 'Ordubashy', connected: true},
        {agent_id: 'atlas', name: 'Atlas', connected: true}]};
      window.api = async url => url === '/root/browser-setup' ? window.browserState : url === '/root/browser-accounts' ? {sites: []}
        : {platform: 'linux', clients: [], connectors: []};
      window.post = async () => window.browserState;
    });
    await page.addScriptTag({path: path.join(__dirname, '../js/connectors.js')});
    await page.evaluate(() => connectorsPanel.mount(document.querySelector('#panel')));
    await page.locator('[data-cx-browser-status]').getByText('Ready').waitFor();
    assert.match(await page.locator('[data-cx-browser]').innerText(), /share one private browser/);
    assert.equal(await page.locator('#panel select').count(), 0);
    assert.doesNotMatch(await page.locator('#panel').innerText(), /Own browser|Which browser/);
  } finally { await browser.close(); }
});

test('a contract extension gets the generic card: the key is posted once, the form is empty after, switches post', {skip: !available && 'Playwright Chromium unavailable'}, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1120, height: 900}});
    await page.setContent('<main id="panel"></main>');
    await page.addStyleTag({path: path.join(__dirname, '../css/connectors.css')});
    await page.evaluate(() => {
      window.esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
      window.coreData = value => value;
      window.keyed = {id: 'keyed', kind: 'contract', name: 'Keyed', summary: 'Tells its agents whether a token is saved.', version: '1.0.0',
        delivery: 'downloadable', status: 'not_set_up', note: null, can_set_up: true,
        setup: {kind: 'key', fields: [{id: 'token', label: 'Token', secret: true}]},
        agents: [{agent_id: 'agent-1', name: 'Ordubashy', role: 'ordubashy', on: true, in_effect: false}]};
      window.paired = {id: 'linked', kind: 'contract', name: 'Linked', summary: 'Paired by a code.', version: '1.0.0', delivery: 'built-in',
        status: 'not_set_up', note: null, can_set_up: true, setup: {kind: 'pairing', fields: []}, agents: []};
      window.sent = [];
      window.api = async url => url === '/root/browser-setup' ? {kind: 'built_in', tool_installed: true, chrome_installed: true, ready: true, state: 'healthy', explanation: '', agents: []}
        : url === '/root/browser-accounts' ? {sites: []}
        : {platform: 'linux', clients: [], connectors: [window.keyed, window.paired]};
      window.post = async (url, body) => {
        window.sent.push({url, body});
        if (body.action === 'accept') {
          if (body.values.token === 'wrong') { window.keyed = {...window.keyed, status: 'needs_attention', note: 'Keyed did not accept this token.'}; return window.keyed; }
          window.keyed = {...window.keyed, status: 'ready', note: null, agents: window.keyed.agents.map(agent => ({...agent, in_effect: agent.on}))};
        }
        if (body.action === 'switch') window.keyed = {...window.keyed, agents: window.keyed.agents.map(agent => ({...agent, on: body.on, in_effect: body.on && window.keyed.status === 'ready'}))};
        if (body.action === 'disconnect') window.keyed = {...window.keyed, status: 'not_set_up'};
        return window.keyed;
      };
    });
    await page.addScriptTag({path: path.join(__dirname, '../js/extension-cards.js')});
    await page.addScriptTag({path: path.join(__dirname, '../js/connectors.js')});
    await page.evaluate(() => connectorsPanel.mount(document.querySelector('#panel')));
    const card = page.locator('[data-cx-card="keyed"]');
    await card.locator('.cx-status').getByText('Not set up').waitFor();
    assert.deepEqual(await page.locator('[data-cx-list] [data-cx-card]').evaluateAll(cards => cards.map(card => card.dataset.cxCard)), ['keyed', 'linked']);
    assert.match(await card.textContent(), /On once it is ready/);
    // Set up is not offered again while its form is open; Close brings it back.
    await card.getByRole('button', {name: 'Set up'}).click();
    assert.equal(await card.locator('[data-ext-form]').isVisible(), true);
    assert.equal(await card.getByRole('button', {name: 'Set up'}).isVisible(), false);
    await card.getByRole('button', {name: 'Close'}).click();
    assert.equal(await card.getByRole('button', {name: 'Set up'}).isVisible(), true);
    // A refused token: the card says why, and the form stays open with what was typed.
    await card.getByRole('button', {name: 'Set up'}).click();
    await card.locator('input[name="token"]').fill('wrong');
    await card.getByRole('button', {name: 'Save'}).click();
    await card.locator('.cx-note').getByText('Keyed did not accept this token.').waitFor();
    assert.equal(await card.locator('input[name="token"]').inputValue(), 'wrong');
    await card.locator('input[name="token"]').fill('  keyed-test-token  ');
    await card.getByRole('button', {name: 'Save'}).click();
    await card.locator('.cx-status').getByText('Ready').waitFor();
    assert.deepEqual(await page.evaluate(() => window.sent.filter(item => item.body.action === 'accept').at(-1)),
      {url: '/root/connections/keyed', body: {action: 'accept', values: {token: 'keyed-test-token'}}});
    assert.equal(await page.evaluate(() => window.sent.filter(item => item.body.values?.token === 'keyed-test-token').length), 1, 'posted once');
    assert.equal(await card.locator('input[name="token"]').count(), 0, 'no form once ready, so nothing typed is shown again');
    assert.doesNotMatch(await page.locator('#panel').innerHTML(), /keyed-test-token/);
    // The switch posts and the card follows the answer.
    await card.locator('[data-ext-switch]').uncheck();
    await page.waitForFunction(() => window.sent.at(-1).body.action === 'switch');
    assert.deepEqual(await page.evaluate(() => window.sent.at(-1)), {url: '/root/connections/keyed', body: {action: 'switch', agent_id: 'agent-1', on: false}});
    await card.getByRole('button', {name: 'Disconnect'}).click();
    await card.locator('[data-ext-ask="disconnect"]').getByRole('button', {name: 'Disconnect'}).click();
    await card.locator('.cx-status').getByText('Not set up').waitFor();
    // A refused code part: the note with its backticked word as code, and nothing to click that would do nothing.
    await page.evaluate(() => {
      window.keyed = {...window.keyed, status: 'needs_attention', can_set_up: false,
        note: 'Its code could not be loaded: its tool names must start with `keyed_`.'};
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await card.locator('.cx-status').getByText('Needs attention').waitFor();
    assert.equal(await card.locator('.cx-note code').textContent(), 'keyed_');
    assert.equal(await card.locator('button, input, form').count(), 0);
    // Pairing is set up by a button on its card: Link a phone, and no image until a code is being shown.
    const linked = page.locator('[data-cx-card="linked"]');
    assert.doesNotMatch(await linked.textContent(), /not available yet/);
    assert.deepEqual(await linked.locator('button').allTextContents(), ['Link a phone']);
    assert.equal(await linked.locator('img').count(), 0);
    await page.setViewportSize({width: 390, height: 850});
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  } finally { await browser.close(); }
});

test('the owner installs and removes a downloadable extension on its card, and sees the result after the restart', {skip: !available && 'Playwright Chromium unavailable'}, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1120, height: 900}});
    await page.setContent('<main id="panel"></main>');
    await page.addStyleTag({path: path.join(__dirname, '../css/connectors.css')});
    await page.evaluate(() => {
      window.esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
      window.coreData = value => value;
      const base = {id: 'network', kind: 'contract', name: 'Network', summary: 'Network tools.', version: '1.0.0', delivery: 'downloadable',
        note: null, setup: null, agents: [], result: null, restarting: false};
      window.network = {...base, status: 'not_installed', offers: [{action: 'install', version: '1.0.0'}]};
      window.sent = [];
      window.down = 0;   // reads that fail while Qorqbot restarts
      window.api = async url => {
        if (url === '/root/browser-setup') return {kind: 'built_in', tool_installed: true, chrome_installed: true, ready: true, state: 'healthy', explanation: '', agents: []};
        if (url === '/root/browser-accounts') return {sites: []};
        if (window.down > 0) { window.down -= 1; throw new Error('Qorqbot is restarting'); }
        return {platform: 'linux', clients: [], connectors: [window.network]};
      };
      window.post = async (url, body) => {
        window.sent.push({url, body});
        if (window.gate) await window.gate;
        const waiting = {...window.network, offers: [], result: 'Qorqbot restarts to apply this change.', restarting: true};
        window.down = 1;
        window.network = body.action === 'install'
          ? {...base, status: 'not_set_up', setup: {kind: 'none', fields: []}, offers: [{action: 'remove'}], result: 'Installed Network 1.0.0. Qorqbot restarted.'}
          : {...base, status: 'not_installed', offers: [{action: 'install', version: '1.0.0'}],
             result: body.delete_data ? 'Removed Network. Its private data was deleted.' : 'Removed Network.'};
        return waiting;
      };
    });
    await page.addScriptTag({path: path.join(__dirname, '../js/extension-cards.js')});
    await page.addScriptTag({path: path.join(__dirname, '../js/connectors.js')});
    await page.evaluate(() => connectorsPanel.mount(document.querySelector('#panel')));
    const card = page.locator('[data-cx-card="network"]');
    await card.locator('.cx-status').getByText('Not installed').waitFor();
    await card.getByRole('button', {name: 'Install'}).click();
    await card.getByText('Qorqbot restarts to apply this change.').waitFor();
    assert.equal(await card.getByRole('button').count(), 0, 'nothing more to click while the change waits');
    await card.getByText('Installed Network 1.0.0. Qorqbot restarted.').waitFor({timeout: 15000});
    assert.deepEqual(await page.evaluate(() => window.sent.at(-1)), {url: '/root/connections/network', body: {action: 'install', version: '1.0.0'}});
    // Remove opens the same two choices as the card for Ordubashy's ask.
    await card.getByRole('button', {name: 'Remove', exact: true}).click();
    const choices = card.locator('[data-ext-ask="remove"]');
    await choices.getByText('Qorqbot restarts once. Projects, tables and records it created stay.').waitFor();
    // Pressing one of the two choices disables both until the answer is back.
    await page.evaluate(() => { window.gate = new Promise(resolve => { window.answer = resolve; }); });
    await choices.getByRole('button', {name: 'Remove and delete its data'}).click();
    await page.waitForFunction(() => window.sent.length === 2);
    assert.deepEqual(await choices.locator('[data-ext-action]').evaluateAll(buttons => buttons.map(button => button.disabled)), [true, true]);
    await page.evaluate(() => { window.gate = null; window.answer(); });
    await card.getByText('Removed Network. Its private data was deleted.').waitFor({timeout: 15000});
    assert.deepEqual(await page.evaluate(() => window.sent.at(-1)), {url: '/root/connections/network', body: {action: 'remove', delete_data: true}});
    assert.equal(await page.evaluate(() => window.sent.length), 2);
  } finally { await browser.close(); }
});

test('a refused change shows its sentence on the card, no answer says so and is checked again, and a waiting change offers nothing', {skip: !available && 'Playwright Chromium unavailable'}, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1120, height: 900}});
    await page.setContent('<main id="panel"></main>');
    await page.addStyleTag({path: path.join(__dirname, '../css/connectors.css')});
    await page.evaluate(() => {
      window.esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
      window.coreData = value => value;
      const keyed = {id: 'keyed', kind: 'contract', name: 'Keyed', summary: 'Tells its agents whether a token is saved.', version: '1.0.0',
        delivery: 'downloadable', status: 'ready', note: null, can_set_up: true, setup: {kind: 'key', fields: [{id: 'token', label: 'Token', secret: true}]},
        agents: [{agent_id: 'agent-1', name: 'Ordubashy', role: 'ordubashy', on: true, in_effect: true}],
        offers: [{action: 'update', version: '1.0.1'}, {action: 'remove'}], result: null, restarting: false};
      window.listed = [keyed];
      window.reads = 0;
      window.api = async url => {
        if (url === '/root/browser-setup') return {kind: 'built_in', tool_installed: true, chrome_installed: true, ready: true, state: 'healthy', explanation: '', agents: []};
        if (url === '/root/browser-accounts') return {sites: []};
        window.reads += 1;
        return {platform: 'linux', clients: [], connectors: structuredClone(window.listed)};
      };
      window.answer = null;
      window.post = async () => window.answer();
    });
    await page.addScriptTag({path: path.join(__dirname, '../js/extension-cards.js')});
    await page.addScriptTag({path: path.join(__dirname, '../js/connectors.js')});
    await page.evaluate(() => connectorsPanel.mount(document.querySelector('#panel')));
    const card = page.locator('[data-cx-card="keyed"]');
    await card.locator('.cx-status').getByText('Ready').waitFor();
    // The removal choices open in place of the card's own Remove.
    await card.getByRole('button', {name: 'Remove', exact: true}).click();
    assert.equal(await card.locator('[data-ext-action="remove-choose"]').isVisible(), false);
    await card.locator('[data-ext-ask="remove"] [data-ext-ask-cancel]').click();
    assert.equal(await card.locator('[data-ext-action="remove-choose"]').isVisible(), true);
    // A change refused before the restart is an ordinary answer: its sentence on the card, as a warning.
    await page.evaluate(() => { window.answer = async () => ({...window.listed[0], failed: true,
      result: 'Keyed was not updated. The downloaded bundle does not have the checksum the index gives.'}); });
    await card.getByRole('button', {name: 'Update to 1.0.1'}).click();
    const said = card.locator('[data-ext-result]');
    await said.getByText('Keyed was not updated. The downloaded bundle does not have the checksum the index gives.').waitFor();
    assert.equal(await said.getAttribute('data-tone'), 'warn');
    // No answer at all: the card says so, and the list is read again until Qorqbot answers.
    const before = await page.evaluate(() => window.reads);
    await page.evaluate(() => { window.answer = async () => { const failure = new Error("Qorqbot isn't responding."); failure.code = 'network_unavailable'; throw failure; }; });
    await card.getByRole('button', {name: 'Update to 1.0.1'}).click();
    await said.getByText('Qorqbot did not answer. It may be restarting. This card is checked again until it answers.').waitFor();
    assert.equal(await page.locator('[data-cx-error]').isVisible(), false, 'nothing at the top of the page');
    await page.evaluate(() => { window.listed = [{...window.listed[0], offers: [], restarting: true, result: 'Qorqbot restarts to apply this change.'}]; });
    await card.getByText('Qorqbot restarts to apply this change.').waitFor({timeout: 10000});
    assert.ok(await page.evaluate(() => window.reads) > before);
    // While its change waits for the restart the card offers nothing: no Disconnect, no switch.
    assert.equal(await card.locator('button, input').count(), 0);
  } finally { await browser.close(); }
});

test('lines saying Qorqbot does not answer go once it answers, and a change that failed at the start is a warning', {skip: !available && 'Playwright Chromium unavailable'}, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1120, height: 900}});
    await page.setContent('<main id="panel"></main>');
    await page.addStyleTag({path: path.join(__dirname, '../css/connectors.css')});
    await page.evaluate(() => {
      window.esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
      window.coreData = value => value;
      const card = (id, result, failed) => ({id, kind: 'contract', name: id, summary: 'A test extension.', version: '1.0.0',
        delivery: 'downloadable', status: 'ready', note: null, can_set_up: false, setup: {kind: 'none', fields: []}, agents: [],
        offers: [{action: 'remove'}], result, failed, restarting: false});
      window.down = true;
      window.api = async url => {
        if (window.down) { const failure = new Error("Qorqbot isn't responding."); failure.code = 'network_unavailable'; throw failure; }
        if (url === '/root/browser-setup') return {kind: 'built_in', tool_installed: true, chrome_installed: true, ready: true, state: 'healthy', explanation: '', agents: []};
        if (url === '/root/browser-accounts') return {sites: []};
        return {platform: 'linux', clients: [], connectors: [
          card('tablenote', 'Table Note was not updated. Its tables could not be made.', true),
          card('network', 'Installed network 1.0.0. Qorqbot restarted.', false)]};
      };
      window.post = async () => { throw new Error('nothing is posted here'); };
    });
    await page.addScriptTag({path: path.join(__dirname, '../js/extension-cards.js')});
    await page.addScriptTag({path: path.join(__dirname, '../js/connectors.js')});
    await page.evaluate(() => connectorsPanel.mount(document.querySelector('#panel')));
    // Opened while Qorqbot restarts: the page and the website sign-ins say it does not answer.
    await page.locator('[data-cx-error]').getByText("Qorqbot isn't responding.").waitFor();
    // (The sign-ins line is checked by its text and its own hidden flag: its section waits for a first list.)
    await page.waitForFunction(() => { const line = document.querySelector('[data-cx-accounts-error]');
      return !line.hidden && line.textContent === "Qorqbot isn't responding."; });
    // Back: both lines go by themselves, without a click or a focus.
    await page.evaluate(() => { window.down = false; });
    await page.locator('[data-cx-error]').waitFor({state: 'hidden', timeout: 10000});
    await page.waitForFunction(() => document.querySelector('[data-cx-accounts-error]').hidden, null, {timeout: 10000});
    const failed = page.locator('[data-cx-card="tablenote"] [data-ext-result]');
    await failed.getByText('Table Note was not updated. Its tables could not be made.').waitFor();
    assert.equal(await failed.getAttribute('data-tone'), 'warn');
    assert.equal(await page.locator('[data-cx-card="network"] [data-ext-result]').getAttribute('data-tone'), 'info');
  } finally { await browser.close(); }
});

test('a refused sign-ins list is not read again, and an older answer never paints over a newer one', {skip: !available && 'Playwright Chromium unavailable'}, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1120, height: 900}});
    await page.setContent('<main id="panel"></main>');
    await page.addStyleTag({path: path.join(__dirname, '../css/connectors.css')});
    await page.evaluate(() => {
      window.esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
      window.coreData = value => value;
      const card = result => ({id: 'network', kind: 'contract', name: 'network', summary: 'A test extension.', version: '1.0.0',
        delivery: 'downloadable', status: 'ready', note: null, can_set_up: false, setup: {kind: 'none', fields: []}, agents: [],
        offers: [{action: 'remove'}], result, failed: false, restarting: false});
      window.reads = {accounts: 0, list: 0};
      window.api = async url => {
        if (url === '/root/browser-setup') return {kind: 'built_in', tool_installed: true, chrome_installed: true, ready: true, state: 'healthy', explanation: '', agents: []};
        if (url === '/root/browser-accounts') {
          window.reads.accounts += 1;
          const failure = new Error('Only the owner can see website sign-ins.'); failure.code = 'forbidden'; failure.httpStatus = 403; throw failure;
        }
        // The first list answers late with what was true before; the second answers at once with what is true now.
        const read = ++window.reads.list;
        if (read === 1) { await new Promise(done => setTimeout(done, 1500)); return {platform: 'linux', clients: [], connectors: [card('Older answer.')]}; }
        return {platform: 'linux', clients: [], connectors: [card('Newer answer.')]};
      };
      window.post = async () => { throw new Error('nothing is posted here'); };
    });
    await page.addScriptTag({path: path.join(__dirname, '../js/extension-cards.js')});
    await page.addScriptTag({path: path.join(__dirname, '../js/connectors.js')});
    await page.evaluate(() => { connectorsPanel.mount(document.querySelector('#panel')); window.dispatchEvent(new Event('focus')); });
    const result = page.locator('[data-cx-card="network"] [data-ext-result]');
    await result.getByText('Newer answer.').waitFor();
    await page.waitForTimeout(6500);
    assert.equal(await result.textContent(), 'Newer answer.');
    // Qorqbot answered with a refusal: its sentence stays, and the list is not asked for again.
    assert.equal(await page.evaluate(() => window.reads.accounts), 1);
    assert.equal(await page.evaluate(() => document.querySelector('[data-cx-accounts-error]').textContent), 'Only the owner can see website sign-ins.');
  } finally { await browser.close(); }
});

test('the sign-ins list is asked for only while it is on the screen, and at once when it is shown again', {skip: !available && 'Playwright Chromium unavailable'}, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1120, height: 900}});
    await page.clock.install();
    await page.setContent('<section id="panel" hidden></section>');
    await page.evaluate(() => {
      window.esc = String; window.coreData = value => value; window.reads = 0; window.tabHidden = false;
      Object.defineProperty(document, 'hidden', {get: () => window.tabHidden});
      window.setTab = hidden => { window.tabHidden = hidden; document.dispatchEvent(new Event('visibilitychange')); };
      window.api = async url => url === '/root/browser-accounts' ? (window.reads++, {sites: []})
        : url === '/root/browser-setup' ? {kind: 'built_in', tool_installed: true, chrome_installed: true, ready: true, agents: []} : {connectors: []};
    });
    await page.addScriptTag({path: path.join(__dirname, '../js/connectors.js')});
    const reads = () => page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(window.reads)))));
    const show = shown => page.evaluate(shown => { document.querySelector('#panel').hidden = !shown; }, shown);
    await page.evaluate(() => connectorsPanel.mount(document.querySelector('#panel')));
    await page.clock.runFor(20000);
    assert.equal(await reads(), 0, 'another section of Settings is open');
    await show(true); await page.clock.runFor(100);
    assert.equal(await reads(), 1, 'shown: at once');
    await page.clock.runFor(10000);
    assert.equal(await reads(), 3, 'one timer, every five seconds');
    await show(false); await page.clock.runFor(20000);
    assert.equal(await reads(), 3);
    await show(true); await page.clock.runFor(100);
    assert.equal(await reads(), 4);
    await page.evaluate(() => setTab(true)); await page.clock.runFor(20000);
    assert.equal(await reads(), 4, 'a hidden tab asks nothing');
    await page.evaluate(() => { setTab(false); setTab(true); setTab(false); }); await page.clock.runFor(100);
    const back = await reads();
    await page.clock.runFor(5000);
    assert.equal(await reads(), back + 1, 'quick changes leave one timer');
  } finally { await browser.close(); }
});
