'use strict';
// NODE_PATH=/path/to/playwright CHROME_PATH=/usr/bin/google-chrome node --test tests/app-shell-cache.test.js
// The dashboard's service worker keeps the shell (index, scripts, stylesheets, and files the index does not name) in the
// browser: a warm load does not ask the server for any of it, data still goes to the server every time, a changed file
// becomes one complete new generation the next load uses, a page keeps its own generation for lazy loads, the first check
// completes the cache silently, a failed revalidation keeps the old generation, a query-string navigation stays on the
// network, and both ways out (sw-retire.js and qorqbot.noShellCache) remove the browser's copy. A real HTTP origin is
// required: service workers do not run on file:// URLs.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const fsp = require('node:fs/promises');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const {test, before, after} = require('node:test');
let chromium;
try { ({chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const browserOnly = {skip: !available && 'Local Playwright Chromium is unavailable'};
const dashboard = path.resolve(__dirname, '..');
let browser;
before(async () => { if (available) browser = await chromium.launch({headless: true, executablePath: executable}); });
after(async () => { await browser?.close(); });

const INDEX = `<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Shell cache test</title><link rel="icon" href="data:,">
<script>window.__notes = []; window.notify = note => window.__notes.push(note);
window.shellText = path => fetch(path).then(response => response.text());</script>
<script src="/js/app-shell.js"></script>
<link rel="stylesheet" href="/css/site.css">
<link rel="stylesheet" href="/app.css">
</head><body><p id="app">The app</p>
<script src="/js/one.js"></script>
<script src="/js/two.js"></script>
<script>fetch('/api/x').then(response => response.json()).then(data => { window.__api = data.value; });</script>
</body></html>
`;
const ONE_V1 = "window.__one = 'v1';\n";
const ONE_V2 = "window.__one = 'v2';\n";
const TWO = "window.__two = 'v1';\n";
const LATE_V1 = "window.__late = 'late-v1';\n";
const LATE_V2 = "window.__late = 'late-v2';\n";
const SITE_CSS = ':root { --site: site-v1; }\n';
const APP_CSS = ':root { --app: app-v1; }\n';
const SHELL = ['/', '/js/app-shell.js', '/js/one.js', '/js/two.js', '/css/site.css', '/app.css'];

async function site(t) {
  const root = await fsp.mkdtemp(path.join(os.tmpdir(), 'app-shell-cache-'));
  t.after(() => fsp.rm(root, {recursive: true, force: true}));
  await fsp.mkdir(path.join(root, 'js'));
  await fsp.mkdir(path.join(root, 'css'));
  await fsp.writeFile(path.join(root, 'index.html'), INDEX);
  await fsp.copyFile(path.join(dashboard, 'sw.js'), path.join(root, 'sw.js'));
  await fsp.copyFile(path.join(dashboard, 'js', 'app-shell.js'), path.join(root, 'js', 'app-shell.js'));
  await fsp.writeFile(path.join(root, 'js', 'one.js'), ONE_V1);
  await fsp.writeFile(path.join(root, 'js', 'two.js'), TWO);
  await fsp.writeFile(path.join(root, 'js', 'late.js'), LATE_V1);
  await fsp.writeFile(path.join(root, 'css', 'site.css'), SITE_CSS);
  await fsp.writeFile(path.join(root, 'app.css'), APP_CSS);
  const state = {requests: [], failing: new Set(), workerMissing: false, api: 0};
  const types = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8'};
  const send = (response, status, headers, body) => {
    response.writeHead(status, headers);
    response.end(body);
  };
  const server = http.createServer((request, response) => {
    const url = new URL(request.url, 'http://127.0.0.1');
    state.requests.push(url.pathname + url.search);
    if (state.failing.has(url.pathname))
      return send(response, 500, {'Content-Type': 'text/plain; charset=utf-8'}, 'failed');
    if (state.workerMissing && url.pathname === '/sw.js')
      return send(response, 404, {'Content-Type': 'text/plain; charset=utf-8'}, 'gone');
    if (url.pathname === '/api/x') {
      state.api += 1;
      return send(response, 200, {'Content-Type': 'application/json', 'Cache-Control': 'no-store'},
        JSON.stringify({value: state.api}));
    }
    const relative = url.pathname === '/' ? 'index.html' : decodeURIComponent(url.pathname).replace(/^\/+/, '');
    const target = path.resolve(root, relative);
    if (!target.startsWith(root + path.sep)) return send(response, 404, {'Content-Type': 'text/plain'}, 'no');
    let body;
    try { body = fs.readFileSync(target); } catch (_) { return send(response, 404, {'Content-Type': 'text/plain'}, 'no'); }
    // As the real server does: the index is no-store, its files revalidate on every load.
    return send(response, 200, {'Content-Type': types[path.extname(target)] || 'application/octet-stream',
      'Cache-Control': target.endsWith('index.html') ? 'no-store' : 'no-cache'}, body);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  return {base: `http://127.0.0.1:${server.address().port}`, root, state};
}

const browserContext = async t => {
  const context = await browser.newContext();
  t.after(() => context.close());
  return context;
};

const open = async (context, base, pathname = '/') => {
  const page = await context.newPage();
  await page.goto(base + pathname, {waitUntil: 'load'});
  return page;
};

const ready = page => page.evaluate(() => navigator.serviceWorker.ready);
// A stopped worker loses its in-memory check timestamp; the browser starts it again for the next event. Tests that need a
// second update check inside 30 s use this (the browser restarts it for the following post-check message).
const stopWorker = async page => {
  const session = await page.context().newCDPSession(page);
  try {
    await session.send('ServiceWorker.enable');
    await session.send('ServiceWorker.stopAllWorkers');
  } finally {
    await session.detach().catch(() => {});
  }
  await page.waitForTimeout(100);
};
// ready resolves with the active worker; the page is controlled once clients.claim() in its activate has taken effect.
const controlled = page => page.waitForFunction(() => !!navigator.serviceWorker.controller);

// The worker's own update check, posted as the page does it, without waiting for the page's idle delay.
const postCheck = page => page.evaluate(async () => {
  const registration = await navigator.serviceWorker.ready;
  registration.active.postMessage({type: 'check'});
});

// The generation the worker would use now: its name, its files, and every generation cache present.
const generation = page => page.evaluate(async () => {
  const names = await caches.keys();
  if (!names.includes('qorqbot-shell-meta')) return null;
  const stored = await (await caches.open('qorqbot-shell-meta')).match('/__current');
  if (!stored) return null;
  const meta = await stored.json();
  if (!names.includes(meta.generation)) return null;
  const cache = await caches.open(meta.generation);
  return {
    generation: meta.generation,
    complete: meta.complete === true,
    paths: (await cache.keys()).map(key => new URL(key.url).pathname),
    generations: names.filter(name => name.startsWith('qorqbot-shell-') && name !== 'qorqbot-shell-meta'),
  };
});

const cached = (page, file) => page.evaluate(async file => {
  const meta = await (await (await caches.open('qorqbot-shell-meta')).match('/__current')).json();
  const response = await (await caches.open(meta.generation)).match(file);
  return response ? response.text() : null;
}, file);

async function waitFor(check, {timeout = 10000, message = 'condition'} = {}) {
  const deadline = Date.now() + timeout;
  for (;;) {
    const value = await check();
    if (value) return value;
    if (Date.now() >= deadline) throw new Error(`Timed out waiting for ${message}`);
    await new Promise(resolve => setTimeout(resolve, 25));
  }
}

const waitGeneration = (page, files = SHELL) => waitFor(async () => {
  const current = await generation(page);
  return current && files.every(file => current.paths.includes(file)) ? current : null;
}, {message: 'a complete shell generation'});

test('a warm reload draws the app from the browser and asks the server only for data', browserOnly, async t => {
  const {base, state} = await site(t);
  const page = await open(await browserContext(t), base);
  await ready(page);
  await controlled(page);
  state.requests.length = 0;
  // The page itself asks for the check about two seconds after load; it makes the first complete generation.
  await waitGeneration(page);
  assert.ok(state.requests.includes('/'), 'the loaded page triggers its update check');
  assert.ok(await page.evaluate(() => navigator.serviceWorker.controller), 'the worker controls the page');

  state.requests.length = 0;
  await page.reload({waitUntil: 'load'});
  await page.waitForFunction(() => window.__api === 2);
  assert.equal(await page.evaluate(() => window.__one), 'v1', 'a script ran');
  assert.equal(await page.evaluate(() => window.__two), 'v1', 'the second script ran');
  assert.equal(await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue('--site').trim()),
    'site-v1', 'the stylesheet applied');
  assert.equal(await page.evaluate(() => window.__api), 2, 'the API answered the page');
  assert.deepEqual(state.requests, ['/api/x'], 'the reload asked the server for data alone');
});

test('data is never answered from the cache', browserOnly, async t => {
  const {base, state} = await site(t);
  const page = await open(await browserContext(t), base);
  await ready(page);
  await controlled(page);
  await postCheck(page);
  await waitGeneration(page);
  state.requests.length = 0;
  await page.reload({waitUntil: 'load'});
  await page.waitForFunction(() => window.__api === 2);
  await page.reload({waitUntil: 'load'});
  await page.waitForFunction(() => window.__api === 3);
  assert.equal(await page.evaluate(() => window.__api), 3, 'the second load saw the newer answer');
  assert.equal(state.requests.filter(request => request === '/api/x').length, 2, 'each load fetched the data');
});

test('a changed script becomes one complete new generation; the next load mixes nothing', browserOnly, async t => {
  const {base, root, state} = await site(t);
  const page = await open(await browserContext(t), base);
  await ready(page);
  await controlled(page);
  // The first check completes the cache silently, so the change below replaces a complete generation.
  await postCheck(page);
  const first = await waitGeneration(page);
  assert.deepEqual(await page.evaluate(() => window.__notes), [], 'the first check is silent');
  await fsp.writeFile(path.join(root, 'js', 'one.js'), ONE_V2);
  await page.locator('#app').click();
  await stopWorker(page);
  await postCheck(page);
  const note = await waitFor(() => page.evaluate(() => window.__notes.find(note =>
    note.text === 'A new version of the app is ready')), {message: 'the update card note'});
  assert.deepEqual(note.actions.map(action => action.label), ['Reload', 'Later']);
  assert.equal(note.sub, 'Update');

  const current = await waitGeneration(page);
  assert.notEqual(current.generation, first.generation);
  assert.deepEqual([...current.generations].sort(), [first.generation, current.generation].sort(),
    'the new generation and the one it replaced are kept');
  assert.match(await cached(page, '/js/one.js'), /v2/, 'the new script is in the generation');
  assert.match(await cached(page, '/js/two.js'), /v1/, 'the unchanged script is in the same generation');
  assert.match(await cached(page, '/'), /js\/one\.js/, 'the page is in the generation');
  assert.equal(await cached(page, '/sw.js'), null, 'the worker script is not shell');

  state.requests.length = 0;
  await page.reload({waitUntil: 'load'});
  await page.waitForFunction(() => window.__one === 'v2');
  assert.equal(await page.evaluate(() => window.__two), 'v1', 'the unchanged script ran from the generation');
  assert.equal(await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue('--site').trim()),
    'site-v1');
  assert.deepEqual(state.requests, ['/api/x'], 'the next load used the new generation alone');
});

test('a failed fetch during the check keeps the old generation', browserOnly, async t => {
  const {base, root, state} = await site(t);
  const page = await open(await browserContext(t), base);
  await ready(page);
  await controlled(page);
  // A controlled reload fills the generation through the fetch handler; no check has run yet.
  await page.reload({waitUntil: 'load'});
  const before = await waitGeneration(page);
  state.requests.length = 0;
  state.failing.add('/js/two.js');
  await fsp.writeFile(path.join(root, 'js', 'one.js'), ONE_V2);
  await postCheck(page);
  await waitFor(() => state.requests.includes('/js/two.js'), {message: 'the check to try the failing file'});
  await page.waitForTimeout(300);

  assert.deepEqual(await page.evaluate(() => window.__notes), [], 'no update card for an abandoned check');
  const after = await generation(page);
  assert.equal(after.generation, before.generation, 'the old generation is still the current one');
  assert.match(await cached(page, '/js/one.js'), /v1/, 'the generation still holds the old script');

  state.requests.length = 0;
  await page.reload({waitUntil: 'load'});
  await page.waitForFunction(() => window.__one === 'v1');
  assert.deepEqual(state.requests, ['/api/x'], 'the reload used the kept generation');
});

test('a navigation with a query string goes to the network', browserOnly, async t => {
  const {base, state} = await site(t);
  const page = await open(await browserContext(t), base + '/?token=x');
  await ready(page);
  await controlled(page);
  state.requests.length = 0;
  await page.goto(base + '/?token=x', {waitUntil: 'load'});
  assert.ok(state.requests.includes('/?token=x'), 'the server answered the page');
  assert.equal(await page.evaluate(() => window.__one), 'v1');
});

test('qorqbot.noShellCache=1 unregisters the worker and clears its caches', browserOnly, async t => {
  const {base} = await site(t);
  const page = await open(await browserContext(t), base);
  await ready(page);
  await controlled(page);
  await postCheck(page);
  await waitGeneration(page);
  const before = await page.evaluate(async () => ({
    registrations: (await navigator.serviceWorker.getRegistrations()).length,
    shells: (await caches.keys()).filter(name => name.startsWith('qorqbot-shell-')),
  }));
  assert.equal(before.registrations, 1);
  assert.ok(before.shells.length >= 2, 'a generation and its meta entry are present');

  await page.evaluate(() => localStorage.setItem('qorqbot.noShellCache', '1'));
  await page.reload({waitUntil: 'load'});
  await waitFor(async () => {
    const now = await page.evaluate(async () => ({
      registrations: (await navigator.serviceWorker.getRegistrations()).length,
      shells: (await caches.keys()).filter(name => name.startsWith('qorqbot-shell-')),
    }));
    return now.registrations === 0 && now.shells.length === 0;
  }, {message: 'the worker and its caches to go away'});
  await page.waitForTimeout(2500);                       // past the check delay: nothing registers again
  assert.equal(await page.evaluate(async () => (await navigator.serviceWorker.getRegistrations()).length), 0);
  assert.equal(await page.evaluate(() => window.__one), 'v1', 'the page still works');
});

test('a 404 for /sw.js fails the update and keeps the installed worker', browserOnly, async t => {
  const {base, state} = await site(t);
  const page = await open(await browserContext(t), base);
  await ready(page);
  await controlled(page);
  assert.equal(await page.evaluate(async () => (await navigator.serviceWorker.getRegistrations()).length), 1);
  state.workerMissing = true;
  const error = await page.evaluate(async () => {
    const registration = await navigator.serviceWorker.getRegistration();
    try { await registration.update(); return ''; } catch (error) { return String(error); }
  });
  assert.match(error, /404/, 'the browser reports the missing script');
  // Chrome keeps the installed worker on a failed update; it does not unregister it. The ways out are sw-retire.js and
  // qorqbot.noShellCache.
  assert.equal(await page.evaluate(async () => (await navigator.serviceWorker.getRegistrations()).length), 1,
    'the installed registration remains');
  assert.ok(await page.evaluate(() => !!navigator.serviceWorker.controller), 'the installed worker still controls the page');
});

test('replacing sw.js with sw-retire.js switches the browser copy off', browserOnly, async t => {
  const {base, root, state} = await site(t);
  const page = await open(await browserContext(t), base);
  await ready(page);
  await controlled(page);
  // A complete generation, then a second load served entirely from the browser.
  await postCheck(page);
  await waitGeneration(page);
  state.requests.length = 0;
  await page.reload({waitUntil: 'load'});
  await page.waitForFunction(() => window.__api === 2);
  assert.deepEqual(state.requests, ['/api/x'], 'the second load used the browser copy');

  // Rollback: the server serves the retiring worker at /sw.js.
  await fsp.copyFile(path.join(dashboard, 'sw-retire.js'), path.join(root, 'sw.js'));
  state.requests.length = 0;
  try {
    await page.evaluate(async () => {
      const registration = await navigator.serviceWorker.getRegistration();
      try { await registration.update(); } catch (_) { /* the retiring worker reloads this page below */ }
    });
  } catch (_) { /* the retiring worker reloads the page while this runs */ }

  // The retiring worker drops the shell caches, unregisters itself and reloads this page from the network.
  const removed = await waitFor(async () => {
    try {
      const now = await page.evaluate(async () => ({
        registrations: (await navigator.serviceWorker.getRegistrations()).length,
        shells: (await caches.keys()).filter(name => name.startsWith('qorqbot-shell-')).length,
      }));
      return now.registrations === 0 && now.shells === 0 ? now : null;
    } catch (_) {
      return null;                                       // the page is reloading under this read
    }
  }, {timeout: 15000, message: 'the retiring worker to remove the browser copy'});
  assert.equal(removed.shells, 0);
  await waitFor(() => SHELL.every(file => state.requests.includes(file)),
    {message: 'the reloaded page to fetch the shell from the server'});
  await page.waitForLoadState('load');
  await page.waitForFunction(() => window.__one === 'v1');

  // And it keeps coming from the server.
  state.requests.length = 0;
  await page.reload({waitUntil: 'load'});
  await page.waitForFunction(() => window.__api >= 3);
  for (const file of SHELL) assert.ok(state.requests.includes(file), `the server served ${file}`);
  await page.waitForTimeout(500);                        // let a re-registered retiring worker unregister itself
  assert.equal(await page.evaluate(async () => (await navigator.serviceWorker.getRegistrations()).length), 0);
});
test('a script the index does not name is revalidated and updated', browserOnly, async t => {
  const {base, root, state} = await site(t);
  const page = await open(await browserContext(t), base);
  await ready(page);
  await controlled(page);
  await postCheck(page);
  await waitGeneration(page);
  assert.deepEqual(await page.evaluate(() => window.__notes), [], 'the first check is silent');

  // The index does not name late.js; the page loads it lazily, so only the worker's miss path can keep it.
  assert.match(await page.evaluate(() => shellText('/js/late.js')), /late-v1/);
  await waitFor(async () => {
    const current = await generation(page);
    return current && current.paths.includes('/js/late.js') ? current : null;
  }, {message: 'the late script to be stored in the current generation'});

  await fsp.writeFile(path.join(root, 'js', 'late.js'), LATE_V2);
  await page.locator('#app').click();
  await stopWorker(page);
  await postCheck(page);
  await waitFor(() => page.evaluate(() => window.__notes.some(note =>
    note.text === 'A new version of the app is ready')), {message: 'the update card note for the late script'});
  await waitGeneration(page);
  assert.match(await cached(page, '/js/late.js'), /late-v2/, 'the new late script is in the new generation');

  state.requests.length = 0;
  await page.reload({waitUntil: 'load'});
  await page.waitForFunction(() => window.__api === 2);
  assert.match(await page.evaluate(() => shellText('/js/late.js')), /late-v2/, 'the next load gets the new one');
  assert.deepEqual(state.requests, ['/api/x'], 'the next load used the browser copy');
});

test('a page keeps its own generation for lazy loads; a reload and a new page take the new one', browserOnly, async t => {
  const {base, root} = await site(t);
  const context = await browserContext(t);
  const pageA = await open(context, base);
  await ready(pageA);
  await controlled(pageA);
  await postCheck(pageA);
  await waitGeneration(pageA);
  // This reload is answered by the worker, so page A is pinned to the first complete generation.
  await pageA.reload({waitUntil: 'load'});
  await pageA.waitForFunction(() => window.__api === 2);
  assert.match(await pageA.evaluate(() => shellText('/js/late.js')), /late-v1/);
  const first = await waitFor(async () => {
    const current = await generation(pageA);
    return current && current.paths.includes('/js/late.js') ? current : null;
  }, {message: 'the late script in the first generation'});

  await fsp.writeFile(path.join(root, 'js', 'one.js'), ONE_V2);
  await fsp.writeFile(path.join(root, 'js', 'late.js'), LATE_V2);
  await pageA.locator('#app').click();
  await stopWorker(pageA);
  await postCheck(pageA);
  await waitFor(() => pageA.evaluate(() => window.__notes.some(note =>
    note.text === 'A new version of the app is ready')), {message: 'the update card note'});
  const second = await waitGeneration(pageA);
  assert.notEqual(second.generation, first.generation);
  assert.deepEqual([...second.generations].sort(), [first.generation, second.generation].sort(),
    'the generation page A uses and the new one are kept');

  // Page A's lazy loads still come from its own generation.
  assert.match(await pageA.evaluate(() => shellText('/js/one.js')), /v1/);
  assert.match(await pageA.evaluate(() => shellText('/js/late.js')), /late-v1/);

  // Its reload takes the new generation and lazy loads follow it.
  await pageA.reload({waitUntil: 'load'});
  await pageA.waitForFunction(() => window.__one === 'v2');
  const reloaded = await generation(pageA);
  assert.equal(reloaded.generation, second.generation, 'a reload takes the new generation');
  assert.match(await pageA.evaluate(() => shellText('/js/late.js')), /late-v2/);

  // A new page gets the new generation too.
  const pageB = await context.newPage();
  await pageB.goto(base + '/', {waitUntil: 'load'});
  await pageB.waitForFunction(() => window.__one === 'v2');
  assert.match(await pageB.evaluate(() => shellText('/js/late.js')), /late-v2/);
  assert.deepEqual(await pageB.evaluate(() => window.__notes), [], 'a fresh load has no update card');
});

test('the first complete generation is silent; a later real change is announced', browserOnly, async t => {
  const {base, root} = await site(t);
  const page = await open(await browserContext(t), base);
  await ready(page);
  await controlled(page);
  // A controlled reload fills a generation through page loads alone; the first check completes it without a card.
  await page.reload({waitUntil: 'load'});
  await page.waitForFunction(() => window.__api === 2);
  await postCheck(page);
  const first = await waitFor(async () => {
    const current = await generation(page);
    return current && current.complete && SHELL.every(file => current.paths.includes(file)) ? current : null;
  }, {message: 'the first complete generation'});
  assert.deepEqual(await page.evaluate(() => window.__notes), [], 'the first check has nothing new to announce');

  await fsp.writeFile(path.join(root, 'js', 'one.js'), ONE_V2);
  await page.locator('#app').click();
  await stopWorker(page);
  await postCheck(page);
  await waitFor(() => page.evaluate(() => window.__notes.some(note =>
    note.text === 'A new version of the app is ready')), {message: 'the update card for a real change'});
  const second = await waitGeneration(page);
  assert.notEqual(second.generation, first.generation);
  assert.match(await cached(page, '/js/one.js'), /v2/);
});

test('an early shell-updated without interaction reloads automatically into the new generation', browserOnly, async t => {
  const {base, root} = await site(t);
  const page = await open(await browserContext(t), base);
  await ready(page);
  await controlled(page);
  await postCheck(page);
  const first = await waitGeneration(page);

  await fsp.writeFile(path.join(root, 'js', 'one.js'), ONE_V2);
  await stopWorker(page);
  await page.reload({waitUntil: 'load'});
  assert.equal(await page.evaluate(() => window.__one), 'v1', 'initial reload draws the old generation');

  // The post-load check finds the new generation within 15 s without interaction and reloads automatically once.
  await page.waitForFunction(() => window.__one === 'v2');
  const second = await generation(page);
  assert.notEqual(second.generation, first.generation);
  assert.deepEqual(await page.evaluate(() => window.__notes), [], 'no update card is shown after auto-reload');
  assert.equal(await page.evaluate(() => sessionStorage.getItem('qorqbot.shellReloadedGeneration')), second.generation);
});

test('an early shell-updated after keydown, pointerdown, or input keeps the card instead of reloading', browserOnly, async t => {
  const {base, root} = await site(t);
  for (const interact of [
    page => page.locator('#app').click(),
    page => page.keyboard.press('KeyA'),
    page => page.evaluate(() => document.body.dispatchEvent(new Event('input', {bubbles: true}))),
  ]) {
    const context = await browserContext(t);
    const page = await open(context, base);
    await ready(page);
    await controlled(page);
    await postCheck(page);
    await waitGeneration(page);

    await fsp.writeFile(path.join(root, 'js', 'one.js'), ONE_V2);
    await stopWorker(page);
    await page.reload({waitUntil: 'load'});
    await interact(page);
    await waitFor(() => page.evaluate(() => window.__notes.some(note =>
      note.text === 'A new version of the app is ready')), {message: 'the update card after interaction'});
    assert.equal(await page.evaluate(() => window.__one), 'v1', 'interaction prevented automatic reload');
    assert.equal(await page.evaluate(() => sessionStorage.getItem('qorqbot.shellReloadedGeneration')), null);
    await fsp.writeFile(path.join(root, 'js', 'one.js'), ONE_V1);
  }
});

test('the same generation is never auto-reloaded a second time', browserOnly, async t => {
  const {base, root} = await site(t);
  const page = await open(await browserContext(t), base);
  await ready(page);
  await controlled(page);
  await postCheck(page);
  await waitGeneration(page);

  await fsp.writeFile(path.join(root, 'js', 'one.js'), ONE_V2);
  await stopWorker(page);
  await page.reload({waitUntil: 'load'});
  await page.waitForFunction(() => window.__one === 'v2');
  const reloadedGen = await page.evaluate(() => sessionStorage.getItem('qorqbot.shellReloadedGeneration'));
  assert.ok(reloadedGen);

  await page.evaluate(() => { window.__sameDocument = true; });
  await page.evaluate(generation => {
    navigator.serviceWorker.dispatchEvent(new MessageEvent('message', {data: {type: 'shell-updated', generation}}));
  }, reloadedGen);
  await page.waitForTimeout(200);
  assert.equal(await page.evaluate(() => window.__sameDocument), true, 'did not reload a second time');
  await waitFor(() => page.evaluate(() => window.__notes.some(note =>
    note.text === 'A new version of the app is ready')), {message: 'falls back to update card when reload already happened'});
});

test('becoming visible after more than 60 s checks for updates and shows the card without auto-reloading', browserOnly, async t => {
  const {base, root, state} = await site(t);
  const context = await browserContext(t);
  await context.addInitScript(() => {
    const realNow = Date.now.bind(Date);
    window.__timeOffset = 0;
    Date.now = () => realNow() + window.__timeOffset;
  });
  const page = await open(context, base);
  await ready(page);
  await controlled(page);
  await waitGeneration(page);

  await fsp.writeFile(path.join(root, 'js', 'one.js'), ONE_V2);
  await stopWorker(page);
  state.requests.length = 0;

  // Before 60 s, returning to the tab does not run the visibility check.
  await page.evaluate(() => {
    window.__timeOffset = 30 * 1000;
    Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => 'hidden'});
    document.dispatchEvent(new Event('visibilitychange'));
    Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => 'visible'});
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.waitForTimeout(200);
  assert.deepEqual(state.requests, [], 'no visibility check before 60 s');

  // After 60 s, becoming visible runs the check and shows the card (no automatic reload even without interaction).
  await page.evaluate(() => {
    window.__timeOffset = 65 * 1000;
    Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => 'hidden'});
    document.dispatchEvent(new Event('visibilitychange'));
    Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => 'visible'});
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await waitFor(() => page.evaluate(() => window.__notes.some(note =>
    note.text === 'A new version of the app is ready')), {message: 'the update card from visibility check'});
  assert.equal(await page.evaluate(() => window.__one), 'v1', 'visibility check does not auto-reload');
  assert.ok(state.requests.includes('/js/one.js'), 'visibility check revalidated the shell');
});
