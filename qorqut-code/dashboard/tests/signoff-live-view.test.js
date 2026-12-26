'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const browserTest = (name, run) => test(name, {skip: !available && 'Local Playwright Chromium is unavailable'}, run);

// The page's own icon for Reconnect: agent-browser.js defines it beside the live view, and the word in its place would lie over Full screen.
const reconnectIcon = /const AGBROWSER_ICON_RECONNECT = '(<svg[^']*<\/svg>)'/.exec(fs.readFileSync(path.join(__dirname, '../js/agent-browser.js'), 'utf8'))[1];
// The real live view, the real size and full-screen code and the real stylesheets, in the shape a Signoff card gives them: a pane that
// scrolls (the Focus Signoff's body), some text above the live view, and the view's host (`.sg-browser-tab`) below it.
async function mounted(browser, {viewport = {width: 1600, height: 1100}, scroller = 'width:1500px;height:800px', above = 200, host = 'sg-browser-tab', frame = {width: 1280, height: 800}} = {}) {
  const page = await browser.newPage({viewport});
  const errors = []; page.on('pageerror', error => errors.push(error.message));
  page.errors = errors;
  await page.setContent(`<main id="scroller" style="${scroller};overflow:auto"><div style="height:${above}px">Text above</div><div class="${host}" id="host"></div><div style="height:40px">Answers</div></main>`);
  await page.addStyleTag({content: ':root{--line-2:#34424a;--wash:#19232c;--elevated:#1c2730;--fg:#fff;--fg-2:#aab;--bg:#0b0b0b;--hover:#223;--accent:#a2d7b3}body{margin:0}'});
  await page.addStyleTag({path: path.join(__dirname, '../app.css')});
  await page.addStyleTag({path: path.join(__dirname, '../css/agent-focus.css')});
  await page.addStyleTag({path: path.join(__dirname, '../css/signoffs.css')});
  await page.evaluate(icon => {
    window.AGBROWSER_ICON_RECONNECT = icon;
    window.esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
    window.coreData = value => value;
    window.evUrl = p => '/api' + p;
    window.sent = []; window.sources = []; window.fullClosed = []; window.expanded = [];
    window.api = async () => ({tabs: [{id: 'A'.repeat(32), title: 'Sign in', url: 'https://mercury.example/login'}]});
    window.post = async (url, body) => { window.sent.push({url, body}); return {}; };
    window.EventSource = class extends EventTarget {
      constructor(url) { super(); this.url = url; this.closed = false; window.sources.push(this); }
      close() { this.closed = true; }
      emit(name, data) { this.dispatchEvent(new MessageEvent(name, {data: JSON.stringify(data)})); }
    };
  }, reconnectIcon);
  await page.addScriptTag({path: path.join(__dirname, '../js/agent-browser-live.js')});
  await page.addScriptTag({path: path.join(__dirname, '../js/signoff-live.js')});
  // What paintBrowserTab does for a live card: fit the view to the pane, and offer the full-screen button.
  await page.evaluate(({fit}) => {
    const host = document.querySelector('#host');
    if (fit) window.fitter = sgFitLive(host, () => sgLiveScroller(host));
    agliveMount('agent-1', host, {current: () => true, onDispose: () => {}, tab: 'A'.repeat(32), expand: fit ? id => {
      window.expanded.push(id);
      window.full = sgLiveFull({agent_id: 'agent-1', tab_id: id, label: 'Mercury sign-in'}, {onClose: repaint => window.fullClosed.push(repaint)});
    } : null});
  }, {fit: host === 'sg-browser-tab'});
  await page.locator('[data-live-screen]').waitFor();
  await showFrame(page, 0, frame);
  return page;
}
// The server sends the picture in the page's own shape (smaller or not), and a loaded picture's shape wins over the attributes, so
// the test's picture is drawn in the browser at an eighth of the page's size.
async function showFrame(page, source, frame) {
  await page.evaluate(({source, frame}) => {
    const canvas = document.createElement('canvas');
    canvas.width = Math.round(frame.width / 8); canvas.height = Math.round(frame.height / 8);
    canvas.getContext('2d').fillRect(0, 0, canvas.width, canvas.height);
    window.sources[source].emit('open', {view: 'view-' + source});
    window.sources[source].emit('frame', {data: canvas.toDataURL('image/jpeg').split(',')[1], n: 1, ...frame});
  }, {source, frame});
  await page.waitForFunction(index => { const screens = document.querySelectorAll('[data-live-screen]'); return screens[index]?.naturalWidth > 1; }, source);
}
const rect = (page, selector) => page.evaluate(sel => { const box = document.querySelector(sel).getBoundingClientRect(); return {left: box.left, top: box.top, right: box.right, bottom: box.bottom, width: box.width, height: box.height}; }, selector);
const near = (actual, expected, message, tolerance = 1.5) => assert.ok(Math.abs(actual - expected) <= tolerance, `${message}: ${actual} is not within ${tolerance} of ${expected}`);
// Waits for the fit (one animation frame after a size change) to settle on `check`.
const until = (page, check, arg) => page.waitForFunction(check, arg, {timeout: 4000});

browserTest('the live view fills the room the pane has: limited by the height when that runs out first, by the width when it does', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    // A 1500x800 pane with 200px of text above the view: the picture reaches the pane's bottom (less the gap) at the page's shape.
    const page = await mounted(browser);
    const pane = await rect(page, '#scroller');
    await until(page, bottom => Math.abs(document.querySelector('[data-live-screen]').getBoundingClientRect().bottom - bottom) < 2, pane.bottom - 12);
    let picture = await rect(page, '[data-live-screen]');
    near(picture.bottom, pane.bottom - 12, 'bottom at the pane\'s bottom less the gap');
    near(picture.width, picture.height * 1.6, 'the page\'s 1.6 shape');
    near(picture.left, pane.left, 'at the pane\'s left edge');
    assert.ok(picture.width < pane.width, 'height was the limit');
    // A click in the middle of the picture is the middle of the page.
    await page.mouse.click(picture.left + picture.width / 2, picture.top + picture.height / 2);
    await page.waitForFunction(() => window.sent.some(item => item.body.events?.some(e => e.action === 'down')));
    const down = await page.evaluate(() => window.sent.flatMap(item => item.body.events || []).find(e => e.action === 'down'));
    near(down.x, 640, 'page x'); near(down.y, 400, 'page y');
    // Scrolled somewhere else the answer is the same: the view's place is counted from the top of the content.
    await page.evaluate(() => { document.querySelector('#scroller').scrollTop = 120; window.fitter.refit(); });
    await page.waitForTimeout(200);
    const scrolled = await page.evaluate(() => document.querySelector('[data-live-screen]').getBoundingClientRect().height);
    near(scrolled, picture.height, 'height does not follow the scroll position');
    await page.evaluate(() => { document.querySelector('#scroller').scrollTop = 0; });
    // The pane gets taller: the picture follows without a new picture arriving.
    await page.evaluate(() => { document.querySelector('#scroller').style.height = '1000px'; });
    await until(page, () => { const pane = document.querySelector('#scroller').getBoundingClientRect(); return Math.abs(document.querySelector('[data-live-screen]').getBoundingClientRect().bottom - (pane.bottom - 12)) < 2; });
    assert.ok((await rect(page, '[data-live-screen]')).height > picture.height + 150, 'grew with the pane');
    assert.deepEqual(page.errors, []);
    await page.close();

    // A narrow pane: the width is the limit, the height follows the page's shape and is less than the room.
    const narrow = await mounted(browser, {scroller: 'width:500px;height:1000px'});
    await until(narrow, () => Math.abs(document.querySelector('[data-live-screen]').getBoundingClientRect().width - 500) < 2);
    picture = await rect(narrow, '[data-live-screen]');
    near(picture.width, 500, 'the pane\'s width'); near(picture.height, 312.5, 'height from the page\'s shape');
    await narrow.close();

    // A pane with no room left below long text: the view never gets smaller than 300px high, the pane scrolls instead.
    const cramped = await mounted(browser, {scroller: 'width:1500px;height:400px', above: 330});
    await until(cramped, () => Math.abs(document.querySelector('[data-live-screen]').getBoundingClientRect().height - 300) < 2);
    near((await rect(cramped, '[data-live-screen]')).height, 300, 'the floor');
    await cramped.close();

    // A small page in a large pane is drawn larger than its own size: the room is the limit, not the page.
    const small = await mounted(browser, {scroller: 'width:1500px;height:900px', frame: {width: 640, height: 400}});
    await until(small, () => document.querySelector('[data-live-screen]').getBoundingClientRect().width > 700);
    assert.ok((await rect(small, '[data-live-screen]')).width > 640, 'drawn larger than the 640px page');
    await small.close();

    // Outside a Signoff (the Browser page) nothing is fitted: the picture is the page's own size.
    const plain = await mounted(browser, {host: 'plain', scroller: 'width:1500px;height:900px'});
    near((await rect(plain, '[data-live-screen]')).width, 1280, 'the page\'s own width');
    await plain.close();
  } finally { await browser.close(); }
});

browserTest('the full-screen button opens the view over the whole window, as large as the window allows, and closes by button or Escape', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await mounted(browser);
    assert.equal(await page.locator('[data-live-expand]').count(), 1);
    assert.equal(await page.locator('[data-live-expand]').getAttribute('aria-label'), 'View full screen');
    // At the right end of the view's own bar, beside Reconnect.
    const bar = await rect(page, '.agbrowser-bar'), button = await rect(page, '[data-live-expand]');
    assert.ok(button.right <= bar.right && button.left > bar.right - 90, 'at the bar\'s right end');
    await page.click('[data-live-expand]');
    assert.deepEqual(await page.evaluate(() => window.expanded), ['A'.repeat(32)]);
    const overlay = await rect(page, '.overlay.sg-live-full');
    assert.deepEqual([overlay.left, overlay.top, overlay.width, overlay.height], [0, 0, 1600, 1100]);
    assert.equal(await page.evaluate(() => document.querySelector('.sg-live-full-title').textContent), 'Mercury sign-in');
    assert.equal(await page.evaluate(() => document.activeElement === document.querySelector('.sg-live-full')), true);
    assert.equal(await page.locator('.sg-live-full [data-live-expand]').count(), 0, 'no second full-screen button inside it');
    // Its own stream, on the tab it was asked for.
    await page.waitForFunction(() => window.sources.length === 2);
    await showFrame(page, 1, {width: 1280, height: 800});
    const minButton = await rect(page, '.sg-live-full-min');
    assert.ok(minButton.right > 1550 && minButton.top < 20, 'minimize at the top right');
    await until(page, () => { const picture = document.querySelectorAll('[data-live-screen]')[1].getBoundingClientRect(); return picture.width > 1000; });
    // A 1280x800 page in the window: inside the margins, and one of the two limits (the sides' 14px or the bottom's 12px) is reached.
    let picture = await page.evaluate(() => { const box = document.querySelectorAll('[data-live-screen]')[1].getBoundingClientRect(); return {left: box.left, top: box.top, right: box.right, bottom: box.bottom, width: box.width, height: box.height}; });
    assert.ok(picture.bottom <= 1100 - 11, 'inside the window\'s bottom');
    assert.ok(picture.left >= 13 && picture.right <= 1600 - 13, 'inside the side margins');
    const gapSide = Math.min(picture.left, 1600 - picture.right), gapBottom = 1100 - picture.bottom;
    assert.ok(gapSide < 16 || Math.abs(gapBottom - 12) < 2, `fills the width (${gapSide}) or the height (${gapBottom})`);
    // A tall page is limited by the height, centred, and drawn larger than its own 600px.
    await showFrame(page, 1, {width: 600, height: 800});
    await until(page, () => { const box = document.querySelectorAll('[data-live-screen]')[1].getBoundingClientRect(); return Math.abs(box.width / box.height - 0.75) < 0.01 && box.width > 600; });
    picture = await page.evaluate(() => { const box = document.querySelectorAll('[data-live-screen]')[1].getBoundingClientRect(); return {left: box.left, top: box.top, right: box.right, bottom: box.bottom, width: box.width, height: box.height}; });
    near(picture.bottom, 1100 - 12, 'to the bottom less the gap');
    near((picture.left + picture.right) / 2, 800, 'centred', 2);
    assert.ok(picture.width > 600, 'larger than the page\'s own width');
    // A click in the full-screen picture is the right place on the page.
    await page.mouse.click(picture.left + picture.width / 2, picture.top + picture.height / 2);
    await page.waitForFunction(() => window.sent.some(item => item.body.view === 'view-1' && item.body.events?.some(e => e.action === 'down')));
    const down = await page.evaluate(() => window.sent.filter(item => item.body.view === 'view-1').flatMap(item => item.body.events || []).find(e => e.action === 'down'));
    near(down.x, 300, 'page x'); near(down.y, 400, 'page y');
    // Escape inside the picture: the first belongs to the page, the second leaves the picture and closes the full-screen view.
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('.overlay.sg-live-full').count(), 1, 'the first Escape in the picture is the page\'s');
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('.overlay.sg-live-full').count(), 0);
    assert.deepEqual(await page.evaluate(() => window.fullClosed), [true]);
    assert.equal(await page.evaluate(() => window.sources[1].closed), true, 'its stream is closed with it');
    // Reopened: one Escape closes it when the picture is not focused; the minimize button closes it too.
    await page.click('[data-live-expand]');
    await page.waitForFunction(() => window.sources.length === 3);
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('.overlay.sg-live-full').count(), 0);
    await page.click('[data-live-expand]');
    await page.click('.sg-live-full-min');
    assert.equal(await page.locator('.overlay.sg-live-full').count(), 0);
    assert.deepEqual(await page.evaluate(() => window.fullClosed), [true, true, true]);
    assert.deepEqual(page.errors, []);
    await page.close();
  } finally { await browser.close(); }
});
