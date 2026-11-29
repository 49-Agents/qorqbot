'use strict';
// The live view's pure helpers: the picture fitted whole into the stage, the stage size the page is given, the tab picker's
// names with the agent that uses each tab, and the take-over banner.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const context = vm.createContext({URL});
vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'js', 'agent-browser-live.js'), 'utf8'), context);
const {agliveFit, agliveStageSize, agliveTabOption, agliveControlText} = context;
const plain = value => JSON.parse(JSON.stringify(value));

test('a page smaller than the stage is drawn at its own size, never enlarged', () => {
  assert.deepEqual(plain(agliveFit({width: 1400, height: 900}, {width: 1200, height: 800})), {width: 1200, height: 800});
  assert.deepEqual(plain(agliveFit({width: 813, height: 763}, {width: 813, height: 763})), {width: 813, height: 763});
});

test('a page larger than the stage is drawn whole: scaled by whichever side is short, the other side never cut off', () => {
  // Too tall: the height decides (a sign-in page whose buttons are at the bottom stays wholly visible).
  assert.deepEqual(plain(agliveFit({width: 809, height: 558}, {width: 809, height: 600})), {width: 752, height: 558});
  // Too wide: the width decides.
  assert.deepEqual(plain(agliveFit({width: 493, height: 384}, {width: 800, height: 600})), {width: 493, height: 369});
  for (const [box, page] of [[{width: 300, height: 900}, {width: 1280, height: 800}], [{width: 1000, height: 200}, {width: 800, height: 600}]]) {
    const drawn = agliveFit(box, page);
    assert.ok(drawn.width <= box.width && drawn.height <= box.height, JSON.stringify({box, page, drawn}));
    assert.ok(Math.abs(drawn.width / drawn.height - page.width / page.height) < 0.02, 'the page keeps its shape');
  }
});

test('nothing is fitted before the stage or the page has a size', () => {
  for (const [box, page] of [[{width: 0, height: 500}, {width: 800, height: 600}], [{width: 800, height: 600}, {width: 0, height: 0}],
    [null, {width: 800, height: 600}], [{width: 800, height: 600}, undefined]]) assert.equal(agliveFit(box, page), null);
});

test('the stage size goes to the server in whole CSS pixels, and only once the stage has one', () => {
  assert.deepEqual(plain(agliveStageSize({clientWidth: 813.6, clientHeight: 763.2})), [813, 763]);
  assert.equal(agliveStageSize({clientWidth: 813, clientHeight: 0}), null);
  assert.equal(agliveStageSize(null), null);
});

test('the tab picker names the agent whose session uses a tab, when the server knows one', () => {
  assert.equal(agliveTabOption({title: 'Inbox', url: 'https://mail.example/', agent: 'Ordubashy'}), 'Inbox · Ordubashy');
  assert.equal(agliveTabOption({title: '', url: 'https://shop.example/cart'}), 'shop.example');
  assert.equal(agliveTabOption({title: 'Inbox', url: '', agent: ''}), 'Inbox');
  assert.equal(agliveTabOption({title: 'Inbox', url: '', agent: 42}), 'Inbox');
});

test('the take-over banner says what agents may do and when it ends by itself', () => {
  assert.equal(agliveControlText(null), null);
  assert.equal(agliveControlText({owner_control: false}), null);
  const text = agliveControlText({owner_control: true, expires_in: 1799});
  assert.match(text, /taken over the browser/);
  assert.match(text, /cannot click, type or navigate until you hand it back/);
  assert.match(text, /30 minutes after your last input/);
  assert.match(agliveControlText({owner_control: true, expires_in: 30}), /1 minute after/);
  assert.match(agliveControlText({owner_control: true}), /30 minutes/);
});

// ---- The controls in a real page: the real agent-browser-live.js and agent-focus.css in headless Chrome, with the API and the
// stream stubbed (the server side is covered by app/tests/test_browser_live_controls.py and the end-to-end run).
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* optional local browser test dependency */ }
const available = !!chromium && fs.existsSync(chromium.executablePath());
const skip = {skip: !available && 'Playwright Chromium unavailable'};
const JPEG = '/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////wgALCAABAAEBAREA/8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPxA=';
const A = 'A'.repeat(32), B = 'B'.repeat(32);

// The dashboard's agents menu button as the agent workspace styles it: fixed at the top left, over every page.
const LOGO_RULE = fs.readFileSync(path.join(__dirname, '../css/agent-workspace.css'), 'utf8').split('\n')
  .find(line => line.startsWith('.agent-workspace-app .global-agents .agent-nav-trigger {'));
async function mounted(browser, {control = null, size = {width: 900, height: 700}, logo = false, popup = false} = {}) {
  const page = await browser.newPage({viewport: size});
  // As in the dashboard, the agent workspace's class is on the body itself. A pop-up is a browser Signoff's: a raised layer
  // (signoffs.css) whose dialog closes on an Escape caught on document, capturing (core.js modal).
  const main = '<main id="host" style="display:flex;height:100vh"><div id="body" style="flex:1;display:flex;min-width:0"></div></main>';
  await page.setContent((logo ? '<div class="global-agents"><button class="agent-nav-trigger">Q</button></div>' : '') +
    (popup ? `<div class="overlay" style="position:fixed;inset:10vh 10vw;z-index:10100;background:#111">${main}</div>` +
      '<div class="setup-notices" style="position:fixed;right:0;bottom:0;width:200px;height:200px;z-index:10060">notice</div>' : main));
  if (popup) await page.evaluate(() => { window.popupClosed = false;
    document.addEventListener('keydown', event => { if (event.key === 'Escape') window.popupClosed = true; }, true); });
  if (logo) await page.evaluate(() => document.body.classList.add('agent-workspace-app'));
  await page.addStyleTag({content: ':root{--line-2:#34424a;--wash:#19232c;--elevated:#1c2730;--fg:#fff;--fg-2:#ccc;--accent:#a2d7b3;--bg:#000;--hover:#222}body{margin:0}'});
  await page.addStyleTag({content: LOGO_RULE});
  await page.addStyleTag({path: path.join(__dirname, '../css/agent-focus.css')});
  await page.evaluate(([tabs, control]) => {
    window.AGBROWSER_ICON_RECONNECT = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 4h16v16H4z"/></svg>';
    window.esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
    window.coreData = value => value?.data ?? value;
    window.evUrl = p => '/api' + p;
    window.tabs = tabs; window.control = control; window.sent = []; window.sources = []; window.disposers = [];
    window.api = async () => ({tabs: window.tabs, control: window.control});
    window.answer = {};
    window.post = async (url, body) => { window.sent.push({url, body}); return {data: window.answer[url.split('/').pop()] ?? {}}; };
    window.EventSource = class extends EventTarget {
      constructor(url) { super(); this.url = url; this.closed = false; window.sources.push(this); }
      close() { this.closed = true; }
      emit(name, data) { this.dispatchEvent(new MessageEvent(name, {data: JSON.stringify(data)})); }
    };
  }, [[{id: A, title: 'Sign in', url: 'https://accounts.example/', agent: 'Ordubashy'}, {id: B, title: 'Cart', url: 'https://shop.example/'}], control]);
  await page.addScriptTag({path: path.join(__dirname, '../js/agent-browser-live.js')});
  await page.evaluate(() => agliveMount('agent-1', document.querySelector('#body'), {current: () => true, onDispose: fn => window.disposers.push(fn)}));
  await page.locator('[data-live-screen]').waitFor();
  return page;
}
const posted = (page, tail) => page.evaluate(tail => window.sent.filter(item => item.url.endsWith('/' + tail)).map(item => item.body), tail);
const live = (page, width, height) => page.evaluate(([jpeg, width, height]) => {
  window.sources.at(-1).emit('open', {view: 'view-1'}); window.sources.at(-1).emit('frame', {data: jpeg, width, height, n: 1});
}, [JPEG, width, height]);
const stageAndPicture = page => page.evaluate(() => {
  const stage = document.querySelector('.aglive-stage').getBoundingClientRect(), picture = document.querySelector('[data-live-screen]').getBoundingClientRect();
  return {stage: [stage.width, stage.height], picture: [picture.width, picture.height], inside: picture.right <= stage.right + 0.5 && picture.bottom <= stage.bottom + 0.5};
});

test('the whole page is drawn inside the stage, whatever its shape, and the pointer still lands where it was drawn', skip, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await mounted(browser);
    await live(page, 800, 1400);                 // a page far taller than the stage
    await page.waitForTimeout(100);
    const tall = await stageAndPicture(page);
    assert.ok(tall.inside, JSON.stringify(tall));
    assert.ok(Math.abs(tall.picture[0] / tall.picture[1] - 800 / 1400) < 0.01);
    // A click near the bottom-right corner of the picture (inside its rounded corner) is that point of the page.
    const box = await page.locator('[data-live-screen]').boundingBox();
    await page.mouse.click(box.x + box.width - 10, box.y + box.height - 10);
    await page.waitForTimeout(150);
    const down = (await posted(page, 'input')).flatMap(item => item.events).find(event => event.action === 'down');
    const expected = [800 - 10 * 800 / box.width, 1400 - 10 * 1400 / box.height];
    assert.ok(Math.abs(down.x - expected[0]) <= 3 && Math.abs(down.y - expected[1]) <= 3, JSON.stringify({down, expected}));
  } finally { await browser.close(); }
});

test('Back, Forward and Reload go to the watched tab, and the reconnect button says it does not reload', skip, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await mounted(browser);
    for (const action of ['back', 'forward', 'reload']) await page.click(`[data-live-nav="${action}"]`);
    await page.waitForTimeout(100);
    assert.deepEqual(await posted(page, 'navigate'), ['back', 'forward', 'reload'].map(action => ({tab: A, action})));
    assert.match(await page.getAttribute('[data-live-reconnect]', 'title'), /does not reload the page/);
    assert.deepEqual(await page.$$eval('[data-live-tabs] option', options => options.map(o => o.textContent)), ['Sign in · Ordubashy', 'Cart']);
  } finally { await browser.close(); }
});

test('taking over shows the banner and handing back removes it; the stream can end it too', skip, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await mounted(browser);
    assert.equal(await page.textContent('[data-live-control]'), 'Take over');
    assert.ok(await page.isHidden('[data-live-banner]'));
    await page.evaluate(() => { window.answer.control = {control: {owner_control: true, since: 'now', tab: 'x', expires_in: 1800}}; });
    await page.click('[data-live-control]');
    await page.waitForFunction(() => document.querySelector('[data-live-control]').textContent === 'Hand back');
    assert.ok(await page.isVisible('[data-live-banner]'));
    assert.equal(await page.getAttribute('[data-live-control]', 'aria-pressed'), 'true');
    await page.evaluate(() => { window.answer.control = {control: null}; });
    await page.click('[data-live-control]');
    await page.waitForFunction(() => document.querySelector('[data-live-control]').textContent === 'Take over');
    assert.deepEqual(await posted(page, 'control'), [{action: 'take', tab: A}, {action: 'hand_back'}]);
    // Taken over elsewhere (another window) and then expired: the stream says so.
    await page.evaluate(() => window.sources.at(-1).emit('control', {owner_control: true, expires_in: 600}));
    assert.match(await page.textContent('[data-live-banner]'), /10 minutes/);
    await page.evaluate(() => window.sources.at(-1).emit('control', {owner_control: false}));
    assert.ok(await page.isHidden('[data-live-banner]'));
  } finally { await browser.close(); }
});

test('a view opened while the browser is taken over says so at once', skip, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await mounted(browser, {control: {owner_control: true, expires_in: 1200}});
    assert.equal(await page.textContent('[data-live-control]'), 'Hand back');
    assert.match(await page.textContent('[data-live-banner]'), /20 minutes/);
  } finally { await browser.close(); }
});

test('closing a tab asks first, closes it on the server and shows another tab; refusing the question closes nothing', skip, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await mounted(browser);
    page.once('dialog', dialog => dialog.dismiss());
    await page.click('[data-live-close-tab]');
    await page.waitForTimeout(150);
    assert.deepEqual(await posted(page, 'close-tab'), []);
    page.once('dialog', dialog => dialog.accept());
    await page.click('[data-live-close-tab]');
    // Chrome may still list the closed tab for a moment: the view moves to the other one all the same.
    await page.waitForFunction(() => window.sources.length === 2);
    assert.deepEqual(await posted(page, 'close-tab'), [{tab: A}]);
    assert.match(await page.evaluate(() => window.sources[1].url), new RegExp(`tab=${B}`));
    assert.equal(await page.evaluate(() => window.sources[0].closed), true);
  } finally { await browser.close(); }
});

test('full screen covers the window, sizes the page to it, and Escape puts the view back where it was', skip, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await mounted(browser, {size: {width: 1200, height: 800}, logo: true});
    await live(page, 900, 700);
    await page.evaluate(() => { document.querySelector('#body').style.maxWidth = '500px'; });
    // The narrow pane's size is reported first, so the full-screen size below is a change, not the size the view started at.
    await page.waitForFunction(() => window.sent.some(item => item.url.endsWith('/received') && item.body.page?.[0] < 600));
    await page.click('[data-live-full]');
    const full = await page.evaluate(() => { const section = document.querySelector('.aglive'); const r = section.getBoundingClientRect();
      return {inBody: section.parentElement === document.body, full: section.classList.contains('aglive-full'), size: [r.width, r.height]}; });
    assert.deepEqual(full, {inBody: true, full: true, size: [1200, 800]});
    // The dashboard's agents menu button floats over every page; full screen covers it, and gives it back on leaving.
    const onTop = () => page.evaluate(() => { const at = document.elementFromPoint(30, 30); return at.closest('.aglive') ? 'view' : at.closest('.agent-nav-trigger') ? 'logo' : at.tagName; });
    assert.equal(await onTop(), 'view');
    // Once the stage has settled the server is told the page's new size.
    await page.waitForFunction(() => window.sent.some(item => item.url.endsWith('/received') && item.body.page?.[0] > 1000));
    await page.locator('[data-live-tabs]').focus();
    await page.keyboard.press('Escape');
    assert.deepEqual(await page.evaluate(() => { const section = document.querySelector('.aglive');
      return [section.parentElement.id, section.classList.contains('aglive-full'), document.querySelector('[data-live-full]').getAttribute('aria-pressed')]; }),
    ['body', false, 'false']);
    assert.equal(await onTop(), 'logo');
    // Teardown while in full screen leaves nothing over the dashboard.
    await page.click('[data-live-full]');
    await page.evaluate(() => window.disposers.forEach(fn => fn()));
    assert.equal(await page.evaluate(() => document.querySelectorAll('.aglive-full').length), 0);
    assert.equal(await onTop(), 'logo');
  } finally { await browser.close(); }
});

test('full screen from a pop-up covers the pop-up and the notices over it, and Escape leaves full screen without closing the pop-up', skip, async () => {
  const browser = await chromium.launch({headless: true});
  try {
    const page = await mounted(browser, {size: {width: 1200, height: 800}, popup: true});
    await live(page, 900, 700);
    await page.click('[data-live-full]');
    const onTop = (x, y) => page.evaluate(([x, y]) => { const at = document.elementFromPoint(x, y);
      return at.closest('.aglive') ? 'view' : at.closest('.setup-notices') ? 'notice' : at.closest('.overlay') ? 'popup' : at.tagName; }, [x, y]);
    assert.equal(await onTop(600, 400), 'view');
    assert.equal(await onTop(1150, 750), 'view');
    // Exit full screen can be clicked: nothing lies over it.
    const exit = await page.locator('[data-live-full]').boundingBox();
    assert.equal(await onTop(exit.x + exit.width / 2, exit.y + exit.height / 2), 'view');
    await page.locator('[data-live-tabs]').focus();
    await page.keyboard.press('Escape');
    assert.deepEqual(await page.evaluate(() => [document.querySelector('.aglive').closest('.overlay') !== null,
      document.querySelector('.aglive').style.zIndex, window.popupClosed]), [true, '', false]);
    // Out of full screen, Escape is the pop-up's again.
    await page.locator('[data-live-tabs]').focus();
    await page.keyboard.press('Escape');
    assert.equal(await page.evaluate(() => window.popupClosed), true);
  } finally { await browser.close(); }
});
