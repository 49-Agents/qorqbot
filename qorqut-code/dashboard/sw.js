// To switch the browser copy off for everyone, replace sw.js with the content of sw-retire.js.
// Keeps the dashboard's own files (the shell) in this browser, so opening or reloading the app draws them from the local
// copy instead of revalidating every script and stylesheet over the network. Data is not kept here: only the shell paths
// below are handled at all. The owner API, MCP, streams, downloads, the file and table pages and every other request pass
// through untouched, with no `respondWith`.
//
// Everything lives in one cache per generation, `qorqbot-shell-<version>-<time>`. An open page keeps the generation it
// loaded (a small client-id pin in the meta cache), so a switch never changes its files mid-load; the generation a check
// replaces is kept for those pages and older ones are removed. The generation the page should use is a tiny cache entry
// in `qorqbot-shell-meta`, not a variable: the browser may stop this worker at any time. Bumping SHELL_VERSION starts a
// fresh generation, and older generations are deleted when it activates.
'use strict';

const SHELL_VERSION = 1;
const GENERATION_PREFIX = 'qorqbot-shell-';
const META_CACHE = 'qorqbot-shell-meta';
const META_KEY = '/__current';
const CLIENT_PINS_KEY = '/__clients';
const CLIENT_PINS_LIMIT = 50;
const CHECK_INTERVAL = 30 * 1000;
const ROOT_SHELL_EXTENSIONS = ['.js', '.css', '.svg', '.png', '.ico', '.woff', '.woff2'];

const origin = self.location.origin;
const absolute = path => new URL(path, origin).href;
// The dashboard-root files index.html references. Learned from the index itself (which is handled before its subresources
// are requested), so a root file nobody linked is never cached merely for having a shell extension.
const rootShellFiles = new Set();
let lastCheck = 0;
let creatingGeneration = null;
// clientId -> {generation, at}: the generation each open page keeps for its lazy loads. Persisted in the meta cache so a
// stopped worker finds the pins again; mirrored in memory only to avoid a cache read on every request.
let knownPins = null;
let pinsLoad = null;
let pinsQueue = Promise.resolve();
// generation -> its opened cache. A page asks for some 150 files at once: each costs one call to the browser's storage, not three.
const openGenerations = new Map();

function isRootShellPath(path) {
  return /^\/[^/]+$/.test(path) && ROOT_SHELL_EXTENSIONS.includes(path.slice(path.lastIndexOf('.')).toLowerCase());
}

function shellPath(request) {
  if (request.method !== 'GET') return null;
  const url = new URL(request.url);
  if (url.origin !== origin || url.search) return null;
  const path = url.pathname;
  // A navigation to exactly "/" is the app page; any other document (file viewer, table page, a query string) is not.
  if (path === '/') return request.mode === 'navigate' ? path : null;
  if (path === '/app.css' || path.startsWith('/js/') || path.startsWith('/css/') || path.startsWith('/icons/')) return path;
  return isRootShellPath(path) && rootShellFiles.has(path) ? path : null;
}

// ---------------------------------------------------------------- the index's shell list
function attribute(tag, name) {
  const found = new RegExp(`(?:^|\\s)${name}\\s*=\\s*("([^"]*)"|'([^']*)'|([^\\s>]+))`, 'i').exec(tag);
  return found ? found[2] ?? found[3] ?? found[4] : null;
}

// Every local script, stylesheet and "/" the index names, in the order it names them. Root files with a shell extension
// are remembered so the fetch handler recognizes them as shell when the browser later asks for them.
function shellPathsFromIndex(html) {
  const paths = new Set(['/']);
  const add = reference => {
    if (!reference) return;
    let url;
    try { url = new URL(reference, origin); } catch (_) { return; }
    if (url.origin !== origin || url.search) return;
    const path = url.pathname;
    if (path === '/' || path === '/app.css' || path.startsWith('/js/') || path.startsWith('/css/')
        || path.startsWith('/icons/') || isRootShellPath(path)) paths.add(path);
    if (isRootShellPath(path)) rootShellFiles.add(path);
  };
  for (const [tag] of html.matchAll(/<script\b[^>]*>/gi)) add(attribute(tag, 'src'));
  for (const [tag] of html.matchAll(/<link\b[^>]*>/gi)) {
    const rel = (attribute(tag, 'rel') || '').toLowerCase().split(/\s+/);
    if (rel.includes('stylesheet')) add(attribute(tag, 'href'));
  }
  return [...paths];
}

async function learnShellPaths(response) {
  try { shellPathsFromIndex(await response.text()); } catch (_) { /* a body that is not the index teaches nothing */ }
}

// ---------------------------------------------------------------- generation bookkeeping
async function readMeta() {
  try {
    const cache = await caches.open(META_CACHE);
    const stored = await cache.match(absolute(META_KEY));
    if (!stored) return null;
    const meta = await stored.json();
    if (!meta || meta.version !== SHELL_VERSION || typeof meta.generation !== 'string') return null;
    return {generation: meta.generation, complete: meta.complete === true};
  } catch (_) {
    return null;
  }
}

async function writeMeta(generation, complete) {
  const cache = await caches.open(META_CACHE);
  await cache.put(absolute(META_KEY), new Response(
    JSON.stringify({version: SHELL_VERSION, generation, complete: complete === true}),
    {headers: {'Content-Type': 'application/json'}}));
}

async function currentGeneration() {
  const meta = await readMeta();
  if (!meta || !(await caches.has(meta.generation))) return null;
  return meta.generation;
}

// ---------------------------------------------------------------- the generation a page keeps
async function readPins() {
  try {
    const cache = await caches.open(META_CACHE);
    const stored = await cache.match(absolute(CLIENT_PINS_KEY));
    if (!stored) return {};
    const pins = await stored.json();
    return pins && typeof pins === 'object' ? pins : {};
  } catch (_) {
    return {};
  }
}

// One load of the persisted pins, shared by every request; pins written later mutate this object in place.
function loadedPins() {
  if (!pinsLoad) pinsLoad = readPins().then(pins => { knownPins = pins; return pins; });
  return pinsLoad;
}

async function pinnedGeneration(clientId) {
  if (!clientId) return null;
  const pins = await loadedPins();
  const pin = pins[clientId];
  return pin && typeof pin.generation === 'string' ? pin.generation : null;
}

function pinClient(clientId, generation) {
  if (!clientId) return pinsQueue;
  pinsQueue = pinsQueue.then(async () => {
    const pins = await loadedPins();
    pins[clientId] = {generation, at: Date.now()};
    const newest = Object.entries(pins).sort((left, right) => right[1].at - left[1].at).slice(0, CLIENT_PINS_LIMIT);
    knownPins = Object.fromEntries(newest);
    const cache = await caches.open(META_CACHE);
    await cache.put(absolute(CLIENT_PINS_KEY), new Response(JSON.stringify(knownPins),
      {headers: {'Content-Type': 'application/json'}}));
  }).catch(() => { /* a pin that cannot be stored only costs the next load its own generation */ });
  return pinsQueue;
}

function newGenerationName() {
  return `${GENERATION_PREFIX}${SHELL_VERSION}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

// The first shell request with no generation creates one; concurrent requests share it, and the meta entry stays the
// authority if this worker is stopped before the others arrive. It stays incomplete until a check has fetched every path.
function ensureGeneration() {
  if (!creatingGeneration) {
    creatingGeneration = (async () => {
      const existing = await currentGeneration();
      if (existing) return existing;
      const generation = newGenerationName();
      await caches.open(generation);
      await writeMeta(generation, false);
      return generation;
    })().finally(() => { creatingGeneration = null; });
  }
  return creatingGeneration;
}

async function deleteGenerationsExcept(...keep) {
  const kept = new Set(keep.filter(Boolean));
  const names = await caches.keys();
  await Promise.all(names.filter(name => name.startsWith(GENERATION_PREFIX) && name !== META_CACHE && !kept.has(name))
    .map(name => { openGenerations.delete(name); return caches.delete(name); }));
}

// A stored copy is keyed by URL alone. `Vary` would otherwise stop a navigation request from matching the plain GET the
// check uses, and HTTP caching headers describe the network copy, not this one.
function storable(response) {
  const headers = new Headers(response.headers);
  headers.delete('vary');
  headers.delete('cache-control');
  return new Response(response.body, {status: response.status, statusText: response.statusText, headers});
}

async function remember(cache, path, response) {
  await cache.put(absolute(path), storable(response));
}

// ---------------------------------------------------------------- serving the shell
function openGeneration(generation) {
  if (!openGenerations.has(generation)) {
    openGenerations.set(generation, caches.open(generation).catch(error => { openGenerations.delete(generation); throw error; }));
  }
  return openGenerations.get(generation);
}

async function answerShell(request, path, clientId, resultingClientId) {
  // A navigation starts a new load: it takes the current generation and pins the new page to it. Everything else a page
  // asks for later uses the page's own generation, so a check that switches generations cannot change it mid-load.
  const navigation = request.mode === 'navigate';
  if (!navigation) {
    const pinned = await pinnedGeneration(clientId);
    if (pinned) {
      const exists = openGenerations.has(pinned) || await caches.has(pinned);
      if (exists) {
        const cached = await (await openGeneration(pinned)).match(absolute(path));
        if (cached) return cached;
      }
      // This page's generation is missing the file: the network answers, and the copy is kept only in that same
      // generation, never in a newer one.
      const response = await fetch(request);
      if (exists && response.ok && response.type === 'basic' && !response.redirected) {
        try { await remember(await openGeneration(pinned), path, response.clone()); } catch (_) { /* not fatal for this load */ }
      }
      return response;
    }
  }
  const generation = await currentGeneration();
  if (generation) {
    const cached = await (await openGeneration(generation)).match(absolute(path));
    if (cached) {
      if (navigation && resultingClientId) await pinClient(resultingClientId, generation);
      if (path === '/') await learnShellPaths(cached.clone());
      return cached;
    }
  }
  // A miss is the network's answer exactly as before this worker: a failed fetch fails the page's request too.
  const response = await fetch(request);
  let stored = null;
  if (response.ok && response.type === 'basic' && !response.redirected) {
    stored = await ensureGeneration();
    try { await remember(await caches.open(stored), path, response.clone()); } catch (_) { /* not fatal for this load */ }
  }
  if (navigation) {
    const pinned = stored || await currentGeneration();
    if (pinned && resultingClientId) await pinClient(resultingClientId, pinned);
  }
  if (path === '/') await learnShellPaths(response.clone());
  return response;
}

self.addEventListener('fetch', event => {
  const path = shellPath(event.request);
  if (path === null) return;                   // every other request is left completely alone
  event.respondWith(answerShell(event.request, path, event.clientId, event.resultingClientId));
});

// ---------------------------------------------------------------- the update check
async function sameBody(response, stored) {
  const [left, right] = await Promise.all([response.clone().arrayBuffer(), stored.clone().arrayBuffer()]);
  if (left.byteLength !== right.byteLength) return false;
  const digest = bytes => crypto.subtle.digest('SHA-256', bytes);
  const [a, b] = await Promise.all([digest(left), digest(right)]);
  const view = hash => new Uint8Array(hash);
  const one = view(a), two = view(b);
  for (let index = 0; index < one.length; index += 1) if (one[index] !== two[index]) return false;
  return true;
}

async function fetchShell(path) {
  const response = await fetch(absolute(path), {cache: path === '/' ? 'no-store' : 'no-cache'});
  if (!response.ok || response.type !== 'basic' || response.redirected) {
    throw new Error(`The shell file ${path} could not be fetched`);
  }
  return response;
}

async function checkForUpdate() {
  const now = Date.now();
  if (now - lastCheck < CHECK_INTERVAL) return;
  lastCheck = now;

  let index;
  let indexPaths;
  try {
    index = await fetchShell('/');
    indexPaths = shellPathsFromIndex(await index.clone().text());
  } catch (_) {
    return;                                    // nothing was written: the current generation stays exactly as it was
  }
  const meta = await readMeta();
  const current = meta && await caches.has(meta.generation) ? meta.generation : null;
  const inIndex = new Set(indexPaths);
  const stored = current
    ? (await (await caches.open(current)).keys()).map(request => new URL(request.url).pathname)
    : [];
  const paths = [...new Set([...indexPaths, ...stored])];

  let incoming;
  try {
    incoming = await Promise.all(paths.map(async path => {
      try {
        return [path, path === '/' ? index : await fetchShell(path)];
      } catch (error) {
        if (inIndex.has(path)) throw error;    // the index names it: abandon the whole check
        return [path, null];                   // a stored file that is gone is left out of the new generation
      }
    }));
  } catch (_) {
    return;
  }
  const available = incoming.filter(([, response]) => response);
  const omitted = incoming.some(([, response]) => !response);

  // An incomplete generation (filled by page loads, not yet by a check) is replaced even when nothing changed: only a
  // check's own generation counts as complete, so the first check after install makes one silently.
  let changed = !current || !meta.complete || omitted;
  if (current && !omitted && meta.complete) {
    const cache = await caches.open(current);
    const same = await Promise.all(available.map(async ([path, response]) => {
      const existing = await cache.match(absolute(path));
      return !!existing && await sameBody(response, existing);
    }));
    changed = same.some(value => !value);
  }
  if (!changed) return;

  // A complete new generation first, then one switch of the meta entry: a load uses all-old or all-new files. The
  // generation being replaced stays for the pages pinned to it; older ones go.
  const generation = newGenerationName();
  try {
    const cache = await caches.open(generation);
    for (const [path, response] of available) await remember(cache, path, response);
    await writeMeta(generation, true);
  } catch (_) {
    await caches.delete(generation);
    return;                                    // the fetches already succeeded; only writing failed. Keep the old copy.
  }
  await deleteGenerationsExcept(generation, current);
  // The first check only completes the cache a load already filled; it has nothing new to announce.
  if (!meta || !meta.complete) return;
  const clients = await self.clients.matchAll({type: 'window', includeUncontrolled: true});
  for (const client of clients) client.postMessage({type: 'shell-updated', generation});
}

self.addEventListener('message', event => {
  if (!event.data || event.data.type !== 'check') return;
  const check = checkForUpdate();
  if (typeof event.waitUntil === 'function') event.waitUntil(check);
});

// ---------------------------------------------------------------- lifecycle
self.addEventListener('install', () => {
  // A new worker serves as soon as it is activated; the page is told only when a check finds a different shell.
  self.skipWaiting();
});

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    // A bumped SHELL_VERSION makes every older generation stale; same-version leftovers are cleaned when a check switches.
    const prefix = `${GENERATION_PREFIX}${SHELL_VERSION}-`;
    const names = await caches.keys();
    await Promise.all(names.filter(name => name.startsWith(GENERATION_PREFIX) && name !== META_CACHE && !name.startsWith(prefix))
      .map(name => caches.delete(name)));
    const metaCache = await caches.open(META_CACHE);
    const stored = await metaCache.match(absolute(META_KEY));
    if (stored) {
      const meta = await stored.json().catch(() => null);
      if (!meta || meta.version !== SHELL_VERSION) {
        // The generations those pins named were just deleted with the old SHELL_VERSION.
        await metaCache.delete(absolute(META_KEY));
        await metaCache.delete(absolute(CLIENT_PINS_KEY));
      }
    }
    await self.clients.claim();
  })());
});