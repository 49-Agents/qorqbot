'use strict';
// The page start's one stream (js/start.js) and how `api` (js/core.js) uses its parts. The clock is real; the network is made up.
const {test} = require('node:test'), assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const read = name => fs.readFileSync(require.resolve('../js/' + name), 'utf8');
const core = read('core.js'), between = (from, to) => { const a = core.indexOf(from), b = core.indexOf(to, a); assert.ok(a >= 0 && b > a, from); return core.slice(a, b); };
const code = between('const ETAG_CACHE_MAX', '// ---- failure wording');
const tick = async () => { for (let n = 0; n < 5; n++) await new Promise(resolve => setImmediate(resolve)); };
const session = {status: 'ok', data: {is_owner: true}};

function page({search = '', older = false} = {}) {
  const asked = [], timers = [];
  let out;
  const body = new ReadableStream({start(controller) { out = controller; }});
  const ctx = {URLSearchParams, Response, TextDecoder, AbortController, Promise, Map, structuredClone, location: {search}, performance: {now: () => ctx.now}, now: 100,
    setTimeout: (run, ms) => { timers.push({run, at: ctx.now + ms}); return timers.length; }, clearTimeout: id => { if (id) timers[id - 1].run = () => {}; },
    failureError: code => Object.assign(new Error(code), {code}), explainFailure: (code, message) => message,
    fetch: async (url, options = {}) => {
      asked.push({url, etag: options.headers?.['If-None-Match'] || null});
      if (url.startsWith('/api/root/start')) return older ? new Response('{}', {status: 404}) : new Response(body);
      return new Response(JSON.stringify({status: 'ok', data: {own: url}}), {status: 200});
    }};
  vm.createContext(ctx);
  vm.runInContext(read('start.js') + code + ';this.api = api; this.post = post; this.dataChanged = dataChanged;', ctx);
  return {ctx, asked,
    own: () => asked.filter(call => !call.url.startsWith('/api/root/start')).map(call => call.url),
    line: value => out.enqueue(new TextEncoder().encode(JSON.stringify(value) + '\n')), raw: text => out.enqueue(new TextEncoder().encode(text)), end: () => out.close(), fail: () => out.error(new TypeError('gone')),
    async wait(ms) { ctx.now += ms; for (const timer of timers.splice(0)) if (timer.at <= ctx.now) timer.run(); else timers.push(timer); await tick(); }};
}
const part = (name, path, extra = {}) => ({part: name, path, status: 200, etag: '"1"', body: session, ...extra});

test('one request brings the parts: every reader of a part shares it, and the next refresh is conditional', async () => {
  const p = page();
  assert.match(p.asked[0].url, /^\/api\/root\/start\?parts=session,project,testing-mode,agents,runtime,/);
  const early = p.ctx.api('/session');
  const text = JSON.stringify(part('session', '/session'));
  p.raw(text.slice(0, 20)); await tick(); p.raw(text.slice(20) + '\n');
  assert.equal((await early).data.is_owner, true);
  assert.equal((await p.ctx.api('/session', {signal: new AbortController().signal})).data.is_owner, true);
  p.line(part('reminders-due', null, {body: {status: 'ok', data: {schedules: ['due']}}}));
  assert.deepEqual((await p.ctx.post('/root/operations/schedules_list', {}, {}, 'reminders-due')).data.schedules, ['due']);
  assert.deepEqual(p.own(), []);
  await p.wait(3001);
  await p.ctx.api('/session');
  assert.deepEqual(p.asked.at(-1), {url: '/api/session', etag: '"1"'});
});

test('the chat part is only for the agent whose chat it is', async () => {
  const p = page();
  p.line(part('agents', '/root/agents', {body: {status: 'ok', data: {agents: [{agent_id: 'lead', role: {id: 'ordubashy'}}, {agent_id: 'other'}]}}})); await tick();
  const lead = p.ctx.api('/root/agents/lead/chat?limit=30');
  await p.ctx.api('/root/agents/other/chat?limit=30');
  assert.deepEqual(p.own(), ['/api/root/agents/other/chat?limit=30']);
  p.line(part('chat', '/root/agents/lead/chat?limit=30'));
  assert.equal((await lead).data.is_owner, true); assert.equal(p.own().length, 1);
  assert.match(page({search: '?agent=0a1b2c3d-0000-4000-8000-000000000001'}).asked[0].url, /&agent=0a1b2c3d-0000-4000-8000-000000000001$/);
  assert.doesNotMatch(page({search: '?agent=other'}).asked[0].url, /agent=/);
});

test('a failed part is handed on once, as the request would have failed', async () => {
  const p = page();
  p.line(part('account', '/root/account', {status: 503, etag: null, body: {status: 'error', error: {code: 'busy', message: 'Busy'}}})); await tick();
  const failed = await p.ctx.api('/root/account');
  assert.deepEqual([failed.httpStatus, failed.coreError.code, failed.error], [503, 'busy', 'Busy']);
  await p.ctx.api('/root/account'); assert.deepEqual(p.own(), ['/api/root/account']);
});

test('a late part, a broken stream and an older server: the reader asks for itself', async () => {
  const late = page(), slow = late.ctx.api('/project');
  await late.wait(1400); assert.deepEqual(late.own(), []);
  await late.wait(101); assert.equal((await slow).data.own, '/api/project');

  const broken = page(), waiting = broken.ctx.api('/project');
  broken.line(part('session', '/session')); await tick(); broken.fail();
  assert.equal((await waiting).data.own, '/api/project');
  assert.equal((await broken.ctx.api('/session')).data.is_owner, true, 'what had arrived is still good');

  const old = page({older: true}); await tick();
  assert.equal((await old.ctx.api('/session')).data.own, '/api/session');
});

test('a write that may change anything voids the parts, also the ones on their way; a read by POST does not', async () => {
  const p = page(); p.line(part('session', '/session')); await tick();
  await p.ctx.post('/root/operations/calendar_calendars_list', {});
  assert.equal((await p.ctx.api('/session')).data.is_owner, true);
  const waiting = p.ctx.api('/project');
  await p.ctx.post('/root/testing-mode', {});
  assert.equal((await waiting).data.own, '/api/project');
  assert.equal((await p.ctx.api('/session')).data.own, '/api/session');
  const q = page(); q.line(part('session', '/session')); await tick(); q.ctx.dataChanged();
  assert.equal((await q.ctx.api('/session')).data.own, '/api/session');
});

test('a change voids only the parts that can show it, and the stream goes on for the others', async () => {
  const p = page(), signoffs = '/root/signoffs?states=pending&limit=50';
  p.line(part('signoffs', signoffs)); p.line(part('session', '/session')); await tick();
  const queue = p.ctx.api('/root/attention-queue'), agents = p.ctx.api('/root/agents');
  p.ctx.dataChanged(['documents'], 'id-x'); await tick();
  assert.deepEqual(p.own(), [], 'nothing on the start shows a document');
  p.ctx.dataChanged(['signoffs'], 'id-x');
  assert.equal((await queue).data.own, '/api/root/attention-queue'); assert.equal((await p.ctx.api(signoffs)).data.own, '/api' + signoffs);
  await p.ctx.post('/root/agents/lead/chat/read', {sequence: 1});
  p.line(part('agents', '/root/agents')); assert.equal((await agents).data.is_owner, true); assert.equal((await p.ctx.api('/session')).data.is_owner, true);
  assert.deepEqual(p.own(), ['/api/root/attention-queue', '/api' + signoffs, '/api/root/agents/lead/chat/read']);
  p.ctx.dataChanged(['*']); assert.equal((await p.ctx.api('/session')).data.own, '/api/session');
});

test('an embedded pane starts no stream', async () => {
  const p = page({search: '?agent-pane-embed=focus'});
  assert.deepEqual(p.asked, []);
  assert.equal((await p.ctx.api('/session')).data.own, '/api/session');
});
