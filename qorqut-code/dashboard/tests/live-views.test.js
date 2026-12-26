'use strict';
// node --test qorqut-code/dashboard/tests/live-views.test.js
// The change stream (js/events.js) and the views it feeds (js/live-views.js, js/differences.js), read through `api` (js/core.js) and
// the parts of the start (js/start.js). The network and the stream are made up.
const {test} = require('node:test'), assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const read = name => fs.readFileSync(require.resolve('../js/' + name), 'utf8');
const core = read('core.js'), api = core.slice(core.indexOf('const ETAG_CACHE_MAX'), core.indexOf('// ---- failure wording'));
const settle = async () => { for (let n = 0; n < 8; n++) await new Promise(resolve => setImmediate(resolve)); };
const applyDifference = new Function(`${read('differences.js')};return applyDifference;`)();

test('a difference leads from the answer it names to the next one, and does not fit any other', () => {
  const held = {tag: 'a', data: {total: 2, note: 'x', items: [{id: 1, text: 'one'}, {id: 2, text: 'two'}]}}, kept = structuredClone(held);
  const message = {base: 'a', tag: 'b', set: {total: 3}, unset: ['note'], lists: {items: {order: [3, 2], items: [{id: 3, text: 'three'}]}}};
  assert.deepEqual(applyDifference(held, message, {items: 'id'}), {tag: 'b', data: {total: 3, items: [{id: 3, text: 'three'}, {id: 2, text: 'two'}]}});
  assert.deepEqual(applyDifference(held, {base: 'a', tag: 'c', set: {}, lists: {items: {items: [{id: 2, text: 'new'}]}}}, {items: 'id'}).data.items, [{id: 1, text: 'one'}, {id: 2, text: 'new'}]);
  assert.deepEqual(held, kept);
  assert.equal(applyDifference(held, {...message, base: 'other'}, {items: 'id'}), null);
  assert.equal(applyDifference(null, message, {items: 'id'}), null);
  assert.equal(applyDifference(held, {base: 'a', tag: 'd', lists: {items: {order: [1, 9], items: []}}}, {items: 'id'}), null, 'an item that is not held');
  assert.deepEqual(applyDifference(null, {base: null, tag: 'e', full: {items: []}}), {tag: 'e', data: {items: []}});
});

async function page(lines = '') {
  let now = 100, seq = 0;
  const timers = new Map(), sources = [], asked = [], listeners = [];
  const ctx = {URLSearchParams, Response, TextDecoder, AbortController, Promise, Map, structuredClone, location: {search: ''}, performance: {now: () => now}, Date: {now: () => now},
    document: {hidden: false, addEventListener: (type, run) => listeners.push(run), removeEventListener() {}},
    addEventListener() {}, dispatchEvent() {}, CustomEvent: class {}, accessLost: () => false, evUrl: path => '/api' + path,
    setTimeout: (run, ms) => { timers.set(++seq, {run, at: now + ms}); return seq; }, clearTimeout: id => timers.delete(id),
    failureError: code => new Error(code), explainFailure: (code, message) => message,
    fetch: async url => {
      if (url.startsWith('/api/root/start')) return new Response('{"part":"position","body":{"seq":7,"nonce":"a b"}}\n' + lines);
      asked.push(url); return new Response(JSON.stringify({status: 'ok', data: {items: ['read']}}));
    },
    EventSource: class { constructor(url) { this.url = url; this.on = {}; sources.push(this); } addEventListener(type, run) { this.on[type] = run; } close() { this.closed = true; } }};
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext([read('start.js'), api, ...['store.js', 'read-cache.js', 'differences.js', 'live-views.js', 'events.js'].map(read)].join('\n') + `;
    const seen = this.seen = [], show = async () => { seen.push((await api('/root/signoffs?states=pending&limit=50')).data.items); };
    onChange(['signoffs'], null, () => { if (!liveViews.fed('signoffs')) void show(); });
    liveViews.on('signoffs', show); connectEvents();`, ctx);
  await settle();
  const p = {ctx, sources, asked, seen: () => JSON.parse(JSON.stringify(ctx.seen)),
    async wait(ms) { now += ms; for (const [id, timer] of [...timers]) if (timer.at <= now) { timers.delete(id); timer.run(); } await settle(); },
    async view(message) { sources.at(-1).on.view({data: JSON.stringify({view: 'signoffs', ...message})}); await settle(); },
    async change(id) { sources.at(-1).onmessage({lastEventId: id, data: JSON.stringify({kinds: ['signoffs'], project_id: null})}); await p.wait(300); },
    hide(hidden) { ctx.document.hidden = hidden; listeners.forEach(run => run()); }};
  return p;
}
const VIEWS = 'views=attention-queue,signoffs,reply-notifications,reminders-due';

test('a view that the stream feeds is not read after a change; it is again when the stream is gone or gives it up', async () => {
  const p = await page();
  assert.equal(p.sources[0].url, `/api/root/events?since=7&nonce=a%20b&${VIEWS}&tags=,,,`);
  p.sources[0].onopen();
  await p.change('8'); assert.deepEqual([p.asked.length, p.seen()], [1, [['read']]], 'not fed yet');
  await p.view({base: null, tag: 'a', keys: {items: 'id'}, full: {items: [{id: 1}]}});
  await p.change('9');
  await p.view({base: 'a', tag: 'b', set: {}, lists: {items: {order: [1, 2], items: [{id: 2}]}}});
  assert.deepEqual([p.asked.length, p.seen().slice(1)], [1, [[{id: 1}], [{id: 1}, {id: 2}]]]);

  p.sources[0].onerror(); await p.wait(3100);
  assert.equal(p.sources[1].url, `/api/root/events?since=9&nonce=a%20b&${VIEWS}&tags=,b,,`);
  await p.change('10'); assert.equal(p.asked.length, 2, 'no open stream feeds it');
  p.sources[1].onopen(); await p.change('11'); assert.equal(p.asked.length, 2);
  await p.wait(3100); await p.view({void: true}); assert.equal(p.asked.length, 3);
  await p.view({base: 'b', tag: 'c', set: {}}); assert.match(p.sources.at(-1).url, /&tags=,,,$/, 'a base that is not held begins again');
  assert.equal(p.sources.length, 3);
});

test('a view that the start brought is fed from the first opening, and a reset says from where the next one goes on', async () => {
  const p = await page(JSON.stringify({part: 'signoffs', path: '/root/signoffs?states=pending&limit=50', status: 200, tag: 'a', body: {status: 'ok', data: {items: [{id: 1}]}}}) + '\n');
  assert.match(p.sources[0].url, /&tags=,a,,$/);
  p.sources[0].onopen(); await p.change('8');
  await p.view({base: 'a', tag: 'b', keys: {items: 'id'}, set: {}, lists: {items: {order: [1, 2], items: [{id: 2}]}}});
  assert.deepEqual([p.asked.length, p.seen()], [0, [[{id: 1}, {id: 2}]]]);
  p.sources[0].on.reset({data: '{"seq":3,"nonce":"c"}'}); p.sources[0].onerror(); await p.wait(3100);
  assert.match(p.sources[1].url, /\?since=3&nonce=c&.*&tags=,b,,$/);
});

test('a tab hidden for 30 s keeps the stream without the views, and takes them up again', async () => {
  const p = await page();
  p.sources[0].onopen(); await p.view({base: null, tag: 'a', keys: {items: 'id'}, full: {items: []}});
  p.hide(true); await p.wait(29000); assert.equal(p.sources.length, 1);
  await p.wait(1001); assert.equal(p.sources[1].url, '/api/root/events?since=7&nonce=a%20b');
  p.hide(false); assert.equal(p.sources[2].url, `/api/root/events?since=7&nonce=a%20b&${VIEWS}&tags=,a,,`);
});
