'use strict';
// Signoff attachments with the real styles: filled pills with no outline (even inside Focus, whose general rule boxes plain
// buttons), nothing read before a click, and a click that covers the whole right pane with the attachment (here a PDF), its
// title and kind, Open and minimize in the top right; Escape or minimize goes back to the pill.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const root = path.join(__dirname, '..');

test('pills have no outline, read nothing until clicked, and open a PDF over the pane', {skip: (!chromium || !fs.existsSync(executable)) && 'Local Playwright Chromium is unavailable'}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await browser.newPage({viewport: {width: 1400, height: 900}});
    await page.route('http://qorqbot.test/**', route => route.fulfill({contentType: 'text/html', body: '<!doctype html><body></body>'}));
    await page.goto('http://qorqbot.test/');
    await page.setContent('<div style="display:flex;height:900px"><div style="width:600px"></div><div class="agpad" style="flex:1"><div class="tbody" style="height:880px;margin-top:20px"><section class="agfocus" style="height:100%;overflow:auto"><div style="height:300px"></div><div class="sg sg-focus"><div class="sg-detail"><div class="sg-attachments" id="host"></div></div></div></section></div></div></div>');
    await page.addStyleTag({content: ':root{--fg:#eeeeee;--fg-2:#aaaaaa;--bg:#111111;--line:#333;--line-2:#444;--hover:#222;--sans:sans-serif}'});
    for (const file of ['app.css', 'css/signoffs.css']) await page.addStyleTag({path: path.join(root, file)});
    await page.evaluate(() => {
      window.esc = v => String(v ?? ''); window.coreData = x => x; window.toast = () => {}; window.reads = [];
      const meta = {preview_kind: 'pdf', binary: true, name: 'contract.pdf', urls: {pdf: '/api/root/files/pdf?path=files%2Fcontract.pdf'}};
      window.fetch = async url => { reads.push(String(url)); return new Response(JSON.stringify({status: 'ok', data: meta}), {headers: {'Content-Type': 'application/json'}}); };
    });
    for (const file of ['js/safe-links.js', 'js/chat-view.js', 'js/signoff-attachments.js']) await page.addScriptTag({path: path.join(root, file)});
    await page.evaluate(() => {
      const source = document.createElement('div');
      source.innerHTML = '<div class="sg-rationale"><a class="safe-link" href="/files/view?path=files/contract.pdf">Linden contract</a></div>';
      sgAttachmentsMount(document.querySelector('#host'), source);
    });
    const pill = 'button.sg-attachment-pill';
    await page.waitForSelector(pill);
    const style = () => page.$eval(pill, el => { const c = getComputedStyle(el); return {border: c.borderTopWidth + ' ' + c.borderTopStyle, outline: c.outlineStyle, radius: c.borderRadius, height: c.height, bg: c.backgroundColor, color: c.color}; });
    const resting = await style();
    assert.equal(resting.border, '0px none', 'no outline on the pill');
    assert.equal(resting.outline, 'none');
    assert.equal(resting.height, '30px');
    assert.equal(resting.radius, '999px');
    assert.notEqual(resting.bg, 'rgba(0, 0, 0, 0)', 'the pill is filled');
    assert.deepEqual(await page.$$eval(`${pill} > span`, nodes => nodes.map(n => n.textContent)), ['', 'Linden contract', 'PDF']);
    assert.equal(await page.$$eval(`${pill} svg`, nodes => nodes.length), 1);
    await page.hover(pill);
    const hovered = await style();
    assert.equal(hovered.border, '0px none', 'no outline on hover');
    assert.notEqual(hovered.bg, resting.bg, 'hover fills a bit more');
    assert.deepEqual(await page.evaluate(() => reads), [], 'nothing is read before a click');

    await page.click(pill);
    await page.waitForSelector('.sg-attachment-full iframe.sg-attachment-pdf');
    assert.equal(await page.getAttribute('.sg-attachment-full iframe', 'src'), '/api/root/files/pdf?path=files%2Fcontract.pdf');
    const rect = sel => page.$eval(sel, el => { const r = el.getBoundingClientRect(); return [r.left, r.top, r.width, r.height].map(Math.round); });
    assert.deepEqual(await rect('.sg-attachment-full'), await rect('.agfocus'), 'it covers the whole right pane');
    assert.equal(await page.textContent('.sg-attachment-full .sg-attachment-title'), 'Linden contract');
    assert.equal(await page.textContent('.sg-attachment-full .sg-attachment-kind'), 'PDF');
    assert.equal(await page.textContent('.sg-attachment-full .sg-attachment-sub'), '· contract.pdf');
    const [mx, my, mw] = await rect('.sg-attachment-min'), [ox] = await rect('.sg-attachment-open'), [px, py, pw] = await rect('.agfocus');
    assert.ok(mx + mw > px + pw - 30 && my < py + 20, 'minimize sits in the top right corner');
    assert.ok(ox < mx, 'Open sits next to minimize');
    assert.equal(await page.$eval('.sg-attachment-min', el => getComputedStyle(el).borderTopStyle), 'none');
    const [, by, , bh] = await rect('.sg-attachment-full iframe'), [, cy, , ch] = await rect('.sg-attachment-full');
    assert.ok(bh > 700 && by + bh === cy + ch, 'the PDF fills the cover below its header');

    await page.keyboard.press('Escape');
    assert.equal(await page.$$eval('.sg-attachment-full', n => n.length), 0, 'Escape goes back to the Signoff');
    assert.equal(await page.evaluate(() => document.activeElement.classList.contains('sg-attachment-pill')), true, 'focus returns to the pill');
    const count = await page.evaluate(() => reads.length);
    await page.click(pill);
    await page.waitForSelector('.sg-attachment-full iframe.sg-attachment-pdf');
    assert.equal(await page.evaluate(() => reads.length), count, 'reopening keeps the body already read');
    await page.click('.sg-attachment-min');
    assert.equal(await page.$$eval('.sg-attachment-full', n => n.length), 0, 'minimize goes back to the Signoff');
    assert.equal(await page.evaluate(() => document.activeElement.classList.contains('sg-attachment-pill')), true);
  } finally { await browser.close(); }
});

test('a video attachment opens as a player from the video route', {skip: (!chromium || !fs.existsSync(executable)) && 'Local Playwright Chromium is unavailable'}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await browser.newPage({viewport: {width: 1400, height: 900}});
    await page.route('http://qorqbot.test/**', route => route.fulfill({contentType: 'text/html', body: '<!doctype html><body></body>'}));
    await page.route('http://qorqbot.test/api/root/files/video**', () => {}); // The bytes stay pending: no load error replaces the player.
    await page.goto('http://qorqbot.test/');
    await page.setContent('<div class="agpad" style="height:900px"><section class="agfocus" style="height:100%"><div class="sg sg-focus"><div class="sg-detail"><div class="sg-attachments" id="host"></div></div></div></section></div>');
    for (const file of ['app.css', 'css/signoffs.css']) await page.addStyleTag({path: path.join(root, file)});
    await page.evaluate(() => {
      window.esc = v => String(v ?? ''); window.coreData = x => x; window.toast = () => {}; window.reads = [];
      const meta = {preview_kind: 'video', binary: true, name: 'walkthrough.mp4', urls: {video: '/api/root/files/video?path=notes%2Fwalkthrough.mp4'}};
      window.fetch = async url => { reads.push(String(url)); return new Response(JSON.stringify({status: 'ok', data: meta}), {headers: {'Content-Type': 'application/json'}}); };
    });
    for (const file of ['js/safe-links.js', 'js/chat-view.js', 'js/signoff-attachments.js']) await page.addScriptTag({path: path.join(root, file)});
    await page.evaluate(() => {
      const source = document.createElement('div');
      source.innerHTML = '<div class="sg-rationale"><a class="safe-link" href="/files/view?path=notes/walkthrough.mp4">Walkthrough</a></div>';
      sgAttachmentsMount(document.querySelector('#host'), source);
    });
    await page.waitForSelector('button.sg-attachment-pill');
    await page.click('button.sg-attachment-pill');
    await page.waitForSelector('.sg-attachment-full video.sg-attachment-video', {state: 'attached', timeout: 10000});
    const video = await page.$eval('.sg-attachment-full video', v => ({src: v.getAttribute('src'), controls: v.controls}));
    assert.deepEqual(video, {src: '/api/root/files/video?path=notes%2Fwalkthrough.mp4', controls: true});
    assert.equal(await page.$$eval('.sg-attachment-full .sg-notice', n => n.length), 0, 'no "cannot be shown" notice');
    assert.equal(await page.evaluate(() => reads.filter(u => u.includes('/content')).length), 0, 'the video is never read as text');
  } finally { await browser.close(); }
});

test('the cover lines up with its pane under the text-size and pane zoom', {skip: (!chromium || !fs.existsSync(executable)) && 'Local Playwright Chromium is unavailable'}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await browser.newPage({viewport: {width: 1400, height: 900}});
    await page.route('http://qorqbot.test/**', route => route.fulfill({contentType: 'text/html', body: '<!doctype html><body></body>'}));
    await page.goto('http://qorqbot.test/');
    // The Large text size zooms the page by 1.1 and the right pane has its own zoom, as in the dashboard.
    await page.setContent('<div style="display:flex;height:800px"><div style="width:500px"></div><div class="agpad" style="flex:1;zoom:.99"><section class="agfocus" style="height:700px;margin-top:30px"><div class="sg sg-focus"><div class="sg-detail"><div class="sg-attachments" id="host"></div></div></div></section></div></div>');
    await page.evaluate(() => { document.documentElement.style.zoom = '1.1'; });
    for (const file of ['app.css', 'css/signoffs.css']) await page.addStyleTag({path: path.join(root, file)});
    await page.evaluate(() => {
      window.esc = v => String(v ?? ''); window.coreData = x => x; window.toast = () => {};
      const meta = {preview_kind: 'pdf', binary: true, name: 'contract.pdf', urls: {pdf: '/api/root/files/pdf?path=files%2Fcontract.pdf'}};
      window.fetch = async () => new Response(JSON.stringify({status: 'ok', data: meta}), {headers: {'Content-Type': 'application/json'}});
    });
    for (const file of ['js/safe-links.js', 'js/chat-view.js', 'js/signoff-attachments.js']) await page.addScriptTag({path: path.join(root, file)});
    await page.evaluate(() => {
      const source = document.createElement('div');
      source.innerHTML = '<div class="sg-rationale"><a class="safe-link" href="/files/view?path=files/contract.pdf">Contract</a></div>';
      sgAttachmentsMount(document.querySelector('#host'), source);
    });
    await page.click('button.sg-attachment-pill');
    await page.waitForSelector('.sg-attachment-full');
    const rect = sel => page.$eval(sel, el => { const r = el.getBoundingClientRect(); return [r.left, r.top, r.width, r.height].map(Math.round); });
    assert.deepEqual(await rect('.sg-attachment-full'), await rect('.agfocus'), 'the cover sits exactly over the pane');
  } finally { await browser.close(); }
});
