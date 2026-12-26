// Kill switch for the browser copy: serve sw-retire.js under this name.
'use strict';

// Bumping the version starts a fresh generation; activation deletes the older ones.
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
// Root files are shell only once the index has named them.
const rootShellFiles = new Set();
let lastCheck = 0;
let creatingGeneration = null;
// {clientId: {generation, at}}; state lives in caches because the browser may stop this worker any time.
let knownPins = null;
let pinsLoad = null;
let pinsQueue = Promise.resolve();
// generation -> its opened cache: a page asks for some 150 files at once, each then one storage call instead of three.
const openGenerations = new Map();

function isRootShellPath(path) {
  return /^\/[^/]+$/.test(path) && ROOT_SHELL_EXTENSIONS.includes(path.slice(path.lastIndexOf('.')).toLowerCase());
}

function shellPath(request) {
  if (request.method !== 'GET') return null;
  const url = new URL(request.url);
  if (url.origin !== origin || url.search) return null;
  const path = url.pathname;
  if (path === '/') return request.mode === 'navigate' ? path : null;
  return path === '/app.css' || /^\/(js|css|icons)\//.test(path) || (isRootShellPath(path) && rootShellFiles.has(path)) ? path : null;
}

function attribute(tag, name) {
  const found = tag.match(new RegExp(`(?:^|\\s)${name}\\s*=\\s*(?:"([^"]*)"|'([^']*)'|([^\\s>]+))`, 'i'));
  return found && (found[1] ?? found[2] ?? found[3]);
}

function shellPathsFromIndex(html) {
  const tags = name => [...html.matchAll(new RegExp(`<${name}\\b[^>]*>`, 'gi'))].map(String);
  const sheets = tags('link').filter(tag => (attribute(tag, 'rel') || '').toLowerCase().split(/\s+/).includes('stylesheet'));
  const paths = new Set(['/']);
  for (const reference of [...tags('script').map(tag => attribute(tag, 'src')), ...sheets.map(tag => attribute(tag, 'href'))]) {
    if (!reference) continue;
    let url;
    try { url = new URL(reference, origin); } catch { continue; }
    if (url.origin !== origin || url.search) continue;
    const path = url.pathname;
    if (isRootShellPath(path)) rootShellFiles.add(path);
    else if (path !== '/' && path !== '/app.css' && !/^\/(js|css|icons)\//.test(path)) continue;
    paths.add(path);
  }
  return [...paths];
}

async function learnShellPaths(response) {
  try { shellPathsFromIndex(await response.text()); } catch {}
}

async function readMeta() {
  try {
    const stored = await (await caches.open(META_CACHE)).match(absolute(META_KEY));
    const meta = stored && await stored.json();
    return meta?.version === SHELL_VERSION && typeof meta.generation === 'string'
      ? {generation: meta.generation, complete: meta.complete === true} : null;
  } catch { return null; }
}

async function writeMeta(generation, complete) {
  const cache = await caches.open(META_CACHE);
  await cache.put(absolute(META_KEY), new Response(JSON.stringify({version: SHELL_VERSION, generation, complete: complete === true}),
    {headers: {'Content-Type': 'application/json'}}));
}

async function currentGeneration() {
  const meta = await readMeta();
  return meta && await caches.has(meta.generation) ? meta.generation : null;
}

async function readPins() {
  try {
    const stored = await (await caches.open(META_CACHE)).match(absolute(CLIENT_PINS_KEY));
    const pins = stored && await stored.json();
    return pins && typeof pins === 'object' ? pins : {};
  } catch { return {}; }
}
// Every request shares one load; later pins are written into the same object.
function loadedPins() {
  return pinsLoad ||= readPins().then(pins => knownPins = pins);
}

async function pinnedGeneration(clientId) {
  const pin = clientId && (await loadedPins())[clientId];
  return typeof pin?.generation === 'string' ? pin.generation : null;
}

function pinClient(clientId, generation) {
  if (clientId) pinsQueue = pinsQueue.then(async () => {
    const pins = await loadedPins();
    pins[clientId] = {generation, at: Date.now()};
    const newest = Object.entries(pins).sort((a, b) => b[1].at - a[1].at).slice(0, CLIENT_PINS_LIMIT);
    knownPins = Object.fromEntries(newest);
    const cache = await caches.open(META_CACHE);
    await cache.put(absolute(CLIENT_PINS_KEY), new Response(JSON.stringify(knownPins), {headers: {'Content-Type': 'application/json'}}));
  }).catch(() => {});
  return pinsQueue;
}

function newGenerationName() {
  return `${GENERATION_PREFIX}${SHELL_VERSION}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

// Concurrent first requests share one generation; it stays incomplete until a check fills it.
function ensureGeneration() {
  creatingGeneration ||= (async () => {
    const existing = await currentGeneration();
    if (existing) return existing;
    const generation = newGenerationName();
    await caches.open(generation);
    await writeMeta(generation, false);
    return generation;
  })().finally(() => { creatingGeneration = null; });
  return creatingGeneration;
}

async function deleteGenerationsExcept(...keep) {
  const names = await caches.keys();
  await Promise.all(names.filter(name => name.startsWith(GENERATION_PREFIX) && name !== META_CACHE && !keep.includes(name))
    .map(name => { openGenerations.delete(name); return caches.delete(name); }));
}

// Entries match by URL alone: Vary would stop a navigation matching the check's plain GET.
function storable(response) {
  const headers = new Headers(response.headers);
  headers.delete('vary');
  headers.delete('cache-control');
  return new Response(response.body, {status: response.status, statusText: response.statusText, headers});
}

async function remember(cache, path, response) {
  await cache.put(absolute(path), storable(response));
}

function openGeneration(generation) {
  if (!openGenerations.has(generation)) {
    openGenerations.set(generation, caches.open(generation).catch(error => { openGenerations.delete(generation); throw error; }));
  }
  return openGenerations.get(generation);
}
// A navigation takes the current generation and pins its page; later requests stay on the pin, so no file changes mid-load.
async function answerShell(request, path, clientId, resultingClientId) {
  const navigation = request.mode === 'navigate';
  const cacheable = response => response.ok && response.type === 'basic' && !response.redirected;
  const keepCopy = async (open, response) => {
    if (!cacheable(response)) return;
    try { await remember(await open(), path, response.clone()); } catch {}
  };
  const pinned = !navigation && await pinnedGeneration(clientId);
  if (pinned) {
    const exists = openGenerations.has(pinned) || await caches.has(pinned);
    const cached = exists && await (await openGeneration(pinned)).match(absolute(path));
    if (cached) return cached;
    const response = await fetch(request);
    if (exists) await keepCopy(() => openGeneration(pinned), response);
    return response;
  }
  let generation = await currentGeneration();
  let response = generation && await (await openGeneration(generation)).match(absolute(path));
  if (!response) {
    response = await fetch(request);
    generation = cacheable(response) ? await ensureGeneration() : null;
    if (generation) await keepCopy(() => caches.open(generation), response);
    else if (navigation) generation = await currentGeneration();
  }
  if (navigation && resultingClientId && generation) await pinClient(resultingClientId, generation);
  if (path === '/') await learnShellPaths(response.clone());
  return response;
}

self.addEventListener('fetch', event => {
  const path = shellPath(event.request);
  if (path !== null) event.respondWith(answerShell(event.request, path, event.clientId, event.resultingClientId));
});

async function sameBody(response, stored) {
  const bodies = await Promise.all([response, stored].map(one => one.clone().arrayBuffer()));
  if (bodies[0].byteLength !== bodies[1].byteLength) return false;
  const [a, b] = await Promise.all(bodies.map(async body => new Uint8Array(await crypto.subtle.digest('SHA-256', body))));
  return a.every((byte, index) => byte === b[index]);
}

async function fetchShell(path) {
  const response = await fetch(absolute(path), {cache: path === '/' ? 'no-store' : 'no-cache'});
  if (!response.ok || response.type !== 'basic' || response.redirected) throw new Error(`The shell file ${path} could not be fetched`);
  return response;
}

// Any failure before the meta switch leaves the current generation as it was.
async function checkForUpdate() {
  const now = Date.now();
  if (now - lastCheck < CHECK_INTERVAL) return;
  lastCheck = now;
  let index, indexPaths;
  try {
    index = await fetchShell('/');
    indexPaths = shellPathsFromIndex(await index.clone().text());
  } catch { return; }
  const meta = await readMeta();
  const current = meta && await caches.has(meta.generation) ? meta.generation : null;
  const stored = current ? (await (await caches.open(current)).keys()).map(request => new URL(request.url).pathname) : [];
  let fetched;
  try {
    fetched = await Promise.all([...new Set([...indexPaths, ...stored])].map(async path => {
      try { return [path, path === '/' ? index : await fetchShell(path)]; } catch (error) {
        // A file the index names abandons the check; a stored file that is gone is dropped.
        if (indexPaths.includes(path)) throw error;
        return null;
      }
    }));
  } catch { return; }
  const available = fetched.filter(Boolean);
  if (current && meta.complete && available.length === fetched.length) {
    const cache = await caches.open(current);
    const same = await Promise.all(available.map(async ([path, response]) => {
      const existing = await cache.match(absolute(path));
      return existing && sameBody(response, existing);
    }));
    if (same.every(Boolean)) return;
  }
  const generation = newGenerationName();
  try {
    const cache = await caches.open(generation);
    for (const [path, response] of available) await remember(cache, path, response);
    await writeMeta(generation, true);
  } catch {
    await caches.delete(generation);
    return;
  }
  // The replaced generation stays for the pages pinned to it.
  await deleteGenerationsExcept(generation, current);
  // The first complete generation only finishes what page loads began: nothing to announce.
  if (!meta?.complete) return;
  for (const client of await self.clients.matchAll({type: 'window', includeUncontrolled: true})) {
    client.postMessage({type: 'shell-updated', generation});
  }
}

self.addEventListener('message', event => {
  if (event.data?.type !== 'check') return;
  const check = checkForUpdate();
  event.waitUntil?.(check);
});

self.addEventListener('install', () => self.skipWaiting());

self.addEventListener('activate', event => event.waitUntil((async () => {
  const prefix = `${GENERATION_PREFIX}${SHELL_VERSION}-`;
  const names = await caches.keys();
  await Promise.all(names.filter(name => name.startsWith(GENERATION_PREFIX) && name !== META_CACHE && !name.startsWith(prefix))
    .map(name => caches.delete(name)));
  const cache = await caches.open(META_CACHE);
  const stored = await cache.match(absolute(META_KEY));
  if (stored && (await stored.json().catch(() => null))?.version !== SHELL_VERSION) {
    // The pins name generations that were just deleted.
    await cache.delete(absolute(META_KEY));
    await cache.delete(absolute(CLIENT_PINS_KEY));
  }
  await self.clients.claim();
})()));
