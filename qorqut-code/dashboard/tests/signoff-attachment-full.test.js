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
    assert.deepEqual(video, {src: '/api/root/files/video?path=notes%2Fwalkthrough.mp4#t=0.001', controls: true});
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
    // A positioned ancestor inside the scrolling Signoff must not become the attachment's containing block.
    await page.setContent('<div style="display:flex;height:800px"><div style="width:500px"></div><div class="agpad" style="flex:1;zoom:.99"><section class="agfocus" style="height:700px;margin-top:30px"><div class="sg sg-focus"><div class="sg-detail"><div class="sg-attachments" id="host"></div></div></div></section></div></div>');
    await page.evaluate(() => { document.documentElement.style.zoom = '1.1'; });
    await page.addStyleTag({content: '.sg-detail { transform: translateZ(0); margin: 40px 15px }'});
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
    await page.evaluate(() => { document.querySelector('.agpad').previousElementSibling.style.width = '160px'; });
    assert.deepEqual(await rect('.sg-attachment-full'), await rect('.agfocus'), 'moving the split keeps the cover aligned');
    await page.getByRole('button', {name: 'Minimize'}).click();
    await page.evaluate(() => {
      const pane = document.querySelector('.agfocus');
      pane.style.overflow = 'auto';
      const spacer = document.createElement('div'); spacer.style.height = '1400px'; pane.append(spacer);
      pane.scrollTop = 180;
      pane.querySelector('.sg-attachment-pill').click();
    });
    assert.deepEqual(await rect('.sg-attachment-full'), await rect('.agfocus'), 'a scrolled pane still shows the entire attachment');
    await page.getByRole('button', {name: 'Minimize'}).click();
    assert.equal(await page.locator('.agfocus').evaluate(node => Math.round(node.scrollTop)), 180, 'closing restores the previous scroll position');
  } finally { await browser.close(); }
});

async function serveFileReader(page, meta, content) {
  const files = {'/files/view': 'file-viewer.html', '/css/file-viewer.css': 'css/file-viewer.css',
    '/js/file-viewer.js': 'js/file-viewer.js', '/js/san-juan-time.js': 'js/san-juan-time.js'};
  await page.route('http://qorqbot.test/**', route => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname === '/api/root/files/metadata') return route.fulfill({json: {status: 'ok', data: meta}});
    if (pathname === '/api/root/files/content') return route.fulfill({json: {status: 'ok', data: content}});
    if (files[pathname]) return route.fulfill({path: path.join(root, files[pathname])});
    return route.fulfill({contentType: 'text/html', body: '<!doctype html><body></body>'});
  });
  await page.goto('http://qorqbot.test/');
}

test('a Signoff HTML link opens the sandboxed file reader with Preview, Source and Download', {skip: (!chromium || !fs.existsSync(executable)) && 'Local Playwright Chromium is unavailable'}, async () => {
  const browser = await chromium.launch({executablePath: executable});
  try {
    const page = await browser.newPage();
    const html = '<h1>Operating map</h1><script>document.title = "Interactive"</script>';
    const href = '/files/view?path=map.htm', download = '/api/root/files/download?path=map.htm';
    await serveFileReader(page, {name: 'map.htm', path: 'map.htm', preview_kind: 'html', binary: false, urls: {copy: href, download}},
      {kind: 'html', text: html, rendered: html, frame_prefix: '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'">'});
    await page.setContent('<main class="agfocus" style="height:90vh"><div class="sg-attachments"></div></main>');
    await page.addStyleTag({path: path.join(root, 'css/signoffs.css')});
    for (const file of ['chat-view.js', 'signoff-attachments.js']) await page.addScriptTag({path: path.join(root, 'js', file)});
    await page.evaluate(href => {
      const source = document.createElement('div'), report = document.createElement('div'), link = document.createElement('a');
      report.className = 'sg-report'; link.className = 'safe-link'; link.href = href; link.textContent = 'Operating map';
      report.append(link); source.append(report);
      sgAttachmentsMount(document.querySelector('.sg-attachments'), source);
    }, href);
    await page.getByRole('button', {name: 'Open HTML: Operating map'}).click();
    const reader = page.frameLocator('.sg-attachment-html');
    await reader.frameLocator('iframe[sandbox=""]').getByRole('heading', {name: 'Operating map'}).waitFor();
    assert.equal(await reader.getByRole('link', {name: 'Download'}).getAttribute('href'), download);
    await reader.getByText(/Static preview/).waitFor();
    await reader.getByRole('button', {name: 'Source'}).click();
    assert.equal(await reader.locator('pre').textContent(), html);
    await page.getByRole('button', {name: 'Minimize'}).click();
    assert.equal(await page.locator('.sg-attachment-full').count(), 0);
  } finally { await browser.close(); }
});

test('an embedded PDF keeps native scale and fits below its header at both pane sizes', {skip: (!chromium || !fs.existsSync(executable)) && 'Local Playwright Chromium is unavailable'}, async () => {
  const browser = await chromium.launch({executablePath: executable});
  try {
    const page = await browser.newPage();
    const href = '/files/view?path=contract.pdf';
    await serveFileReader(page, {name: 'contract.pdf', path: 'files/contract.pdf', preview_kind: 'pdf', binary: true,
      urls: {copy: href, download: '/api/root/files/download?path=contract.pdf', pdf: '/api/root/files/pdf?path=contract.pdf'}});
    await page.setContent('<body class="agent-workspace-app"><div class="agsplit"><div class="agpad"><iframe title="File"></iframe></div></div></body>');
    for (const file of ['app.css', 'css/agent-workspace.css']) await page.addStyleTag({path: path.join(root, file)});
    await page.addStyleTag({content: '.agpad > iframe { width:100%; height:70vh; border:0 }'});
    await page.addScriptTag({path: path.join(root, 'js/appearance.js')});
    const reader = page.getByTitle('File', {exact: true});
    await reader.evaluate((node, href) => { node.src = href; }, href);
    const pdf = reader.contentFrame().locator('.fv-pdf');
    await pdf.waitFor();
    for (const [width, height, textSize] of [[1100, 900, 'large'], [430, 500, 'small']]) {
      await page.setViewportSize({width, height});
      await page.evaluate(textSize => appearance.set({textSize}), textSize);
      assert.ok(Math.abs(await reader.evaluate(node => node.currentCSSZoom) - 1) < 0.001, 'the native PDF receives an unscaled viewport');
      assert.ok(await pdf.evaluate(node => {
        const bounds = node.getBoundingClientRect();
        return bounds.height > 0 && bounds.bottom <= innerHeight && document.scrollingElement.scrollHeight <= innerHeight + 1;
      }), 'scrolling the PDF alone can reach its bottom');
    }
  } finally { await browser.close(); }
});
