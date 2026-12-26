'use strict';
// A Task's page opens from one read (/root/task-view): the real scripts in a browser, only the network is made up.
const {test, after} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Browser checks are optional. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const root = path.join(__dirname, '..');
const SCRIPTS = ['relative-time', 'feedback', 'core', 'speed', 'san-juan-time', 'store', 'read-cache', 'events', 'work-groups', 'relationships', 'task-snooze', 'tags', 'task-state',
  'task-outcomes', 'editable-field', 'search-field', 'tasks', 'record-panel', 'record-workspace', 'global-tasks', 'agentpane', 'agent-files', 'agent-work', 'timeline-panel'];
let shared = null;
after(async () => { if (shared) await (await shared).close(); });

const TASKS = {g1: {id: 'g1', title: 'Global chore', project_id: null}, a1: {id: 'a1', title: 'Alpha work', project_id: 'id-alpha'}};
const ok = data => ({status: 'ok', data});
async function open() {
  shared ||= chromium.launch({headless: true, executablePath: executable});
  const page = await (await shared).newPage({viewport: {width: 900, height: 700}});
  const net = {calls: [], errors: [], view: true, gate: null, revision: 1, entries: 1};
  page.setDefaultTimeout(15000);
  page.on('pageerror', error => net.errors.push(error.message));
  const task = id => ({task_type: 'task', status: 'open', work_status: 'open', revision: net.revision, assignee_ids: [], assignees: [], worker_ids: [], workers: [], children: [], tags: [], outcomes: [], related_tasks: [], related_tasks_next_cursor: null, ...TASKS[id],
    title: TASKS[id].title + (net.revision > 1 ? ` v${net.revision}` : '')});
  const operations = {
    tasks_list: () => ({tasks: [], next_cursor: null}),
    tasks_get: args => ({task: task(args.task_id)}),
    timeline_view: args => ({item: args.item, title: 'T', revision: 1, further: {}, state: {questions: []}, closed_questions: [], links: {}, newest: true,
      next_cursor: !args.cursor && net.entries > 50 ? String(net.entries - 50) : null,
      entries: Array.from({length: net.entries}, (_, n) => n).filter(n => args.cursor ? n < args.cursor : n >= net.entries - 50).map(n => ({id: 'e' + n, sequence: n + 1, action: 'add', kind: 'fact', text: `Entry ${n} v${net.revision}`, created_at: new Date(Date.UTC(2026, 10, 13, 10, n)).toISOString(), sources: [], refs: []}))}),
    relationships_list: () => ({items: [], next_cursor: null}),
    assignees_list: () => ({assignees: [{id: 'owner', kind: 'human', display_name: 'Owner', is_owner: true}]}),
    tasks_config_get: () => ({record_types: []}),
  };
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url());
    const json = (body, status = 200) => route.fulfill({status, contentType: 'application/json', body: JSON.stringify(body)});
    if (url.pathname === '/') return route.fulfill({contentType: 'text/html', body: `<!doctype html><style>svg{width:16px;height:16px}</style><body><div class="content" id="content"></div><div class="toasts" id="toasts"></div><aside class="tasks agpad" id="agpad"><div class="tbody" id="agpad-body"></div></aside>
      ${SCRIPTS.map(name => `<script src="/js/${name}.js"></script>`).join('')}</body>`});
    if (url.pathname.startsWith('/js/')) return route.fulfill({contentType: 'text/javascript', body: fs.readFileSync(path.join(root, url.pathname))});
    if (!url.pathname.startsWith('/api/')) return route.fulfill({status: 404, body: ''});
    const operation = /\/operations\/(\w+)$/.exec(url.pathname)?.[1], args = request.postDataJSON?.() || {};
    net.calls.push(operation || url.pathname.slice(4));
    if (operation) { if (args.cursor) await net.older; return json(ok(operations[operation](args))); }
    if (url.pathname === '/api/root/agents') return json(ok({agents: []}));
    if (url.pathname === '/api/root/work') return json({scopes: [{project: null, tasks: {status: 'ok', rows: [task('g1')]}, routines: {status: 'ok', rows: []}}, {project: 'alpha', tasks: {status: 'ok', rows: [task('a1')]}, routines: {status: 'ok', rows: []}}]});
    if (url.pathname === '/api/root/task-view' && net.view) {
      const id = url.searchParams.get('task_id');
      const body = {task: ok({task: task(id)}), timeline: ok(operations.timeline_view({item: {type: 'task', id}})), related: ok(operations.relationships_list()), assignees: ok(operations.assignees_list()), record_types: null};
      await net.gate;
      return json(body);
    }
    return json({status: 'error', error: {code: 'not_found', message: 'Endpoint is not registered'}}, 404);
  });
  await page.goto('http://dashboard.test/');
  await page.evaluate(() => {
    state.projects = [{id: 'id-alpha', slug: 'alpha', name: 'Alpha'}]; state.scope = 'global'; state.session = {principal_id: 'owner', principal_kind: 'human', is_owner: true};
    _agpad = {workspaceRole: 'ordubashy', el: document.querySelector('#agpad'), view: 'work'};
    agentWorkMount(_agpad);
  });
  await page.locator('[data-task=":g1"]').waitFor();
  net.calls.length = 0;
  const settle = () => page.waitForTimeout(150);
  const asked = async count => { for (let n = 0; n < 100 && counted().length < count; n++) await page.waitForTimeout(50); await settle(); };
  const counted = () => net.calls.filter(name => name !== '/root/agents' && name !== 'tasks_config_get');
  return {page, net, settle, asked, counted, close: () => page.close()};
}
const browserTest = (name, fn) => test(name, {skip: !available}, async () => { const page = await open(); try { await fn(page); assert.deepEqual(page.net.errors, []); } finally { await page.close(); } });

for (const [key, title] of [[':g1', 'Global chore'], ['alpha:a1', 'Alpha work']])
  browserTest(`${key}: the press starts the one read, the opening shares it, and every part of the page comes from it`, async ({page, net, settle, asked, counted}) => {
    let release; net.gate = new Promise(resolve => { release = resolve; });
    const box = await page.locator(`[data-task="${key}"] .ttl`).boundingBox();
    await page.mouse.move(box.x + 5, box.y + 5); await settle();
    assert.deepEqual(counted(), [], 'nothing is read on hover');
    await page.mouse.down(); await asked(1);
    assert.deepEqual(counted(), ['/root/task-view']);
    await page.mouse.up(); release();
    await page.locator('.rw-timeline [data-entry-id="e0"]').waitFor();
    await page.click('.rw-tab[data-rw-tab="dashboard"]');
    await page.waitForFunction(title => [...document.querySelectorAll('.rw-dashboard input, .rw-dashboard textarea, .rw-dashboard .dtitle')].some(node => (node.value || node.textContent) === title), title);
    await page.locator('.rw-dashboard >> text=No related records.').waitFor(); await settle();
    assert.deepEqual(counted(), ['/root/task-view'], 'no part is read a second time');
  });

browserTest('a change between the read and the paint is read again; a server without the read is asked part by part', async ({page, net, asked, counted}) => {
  let release; net.gate = new Promise(resolve => { release = resolve; });
  await page.click('[data-task="alpha:a1"] .ttl'); await asked(1);
  net.revision = 2;
  await page.evaluate(() => receiveChanges({kinds: ['timeline'], project_id: null, scopes: {timeline: ['id-alpha']}})); release();
  await page.locator('.rw-timeline .agent-timeline-text').first().waitFor();
  assert.equal(await page.locator('.rw-timeline .agent-timeline-text').first().textContent(), 'Entry 0 v2');
  await page.click('.rw-tab[data-rw-tab="dashboard"]'); await page.locator('.rw-dashboard >> text=No related records.').waitFor(); await asked(2);
  assert.deepEqual(counted(), ['/root/task-view', '/root/task-view'], 'the whole view once more');
  await page.click('.rw-close'); await page.locator('[data-task=":g1"]').waitFor();
  net.view = false; net.gate = null; net.calls.length = 0;
  await page.click('[data-task=":g1"] .ttl');
  await page.locator('.rw-timeline .agent-timeline-text').first().waitFor();
  await page.click('.rw-tab[data-rw-tab="dashboard"]');
  await page.locator('.rw-dashboard [data-editor]').waitFor(); await asked(6);
  assert.deepEqual(counted().filter(name => name !== '/root/work'), ['/root/task-view', 'timeline_view', 'tasks_get', 'assignees_list', 'relationships_list']);
});

browserTest('a second change voids the second view too: each part is then asked by its reader', async ({page, net, asked, counted}) => {
  let release; net.gate = new Promise(resolve => { release = resolve; });
  await page.click('[data-task="alpha:a1"] .ttl'); await asked(1);
  const change = () => page.evaluate(() => receiveChanges({kinds: ['tasks'], project_id: null, scopes: {tasks: ['global']}}));
  await change(); const again = release; net.gate = new Promise(resolve => { release = resolve; }); again(); await asked(2);
  net.revision = 2; await change(); release();
  await page.locator('.rw-timeline .agent-timeline-text').first().waitFor();
  assert.equal(await page.locator('.rw-timeline .agent-timeline-text').first().textContent(), 'Entry 0 v2');
  assert.deepEqual(counted().slice(0, 3), ['/root/task-view', '/root/task-view', 'timeline_view']);
});

browserTest('a change of another kind or in another project during the press voids nothing', async ({page, net, asked, counted}) => {
  let release; net.gate = new Promise(resolve => { release = resolve; });
  await page.click('[data-task="alpha:a1"] .ttl'); await asked(1);
  await page.evaluate(() => { receiveChanges({kinds: ['context_queue', 'attention'], project_id: null}); receiveChanges({kinds: ['agents', 'tasks'], project_id: null, scopes: {agents: ['id-beta'], tasks: ['id-beta']}}); }); release();
  await page.locator('.rw-timeline .agent-timeline-text').first().waitFor();
  await page.click('.rw-tab[data-rw-tab="dashboard"]'); await page.locator('.rw-dashboard >> text=No related records.').waitFor(); await asked(1);
  assert.deepEqual(counted().filter(name => name !== '/root/work'), ['/root/task-view']);
});

browserTest('a tap makes one read, also when the click comes some time after the finger', async ({page, asked, counted}) => {
  const touch = await page.context().newCDPSession(page), box = await page.locator('[data-task=":g1"] .ttl').boundingBox();
  await touch.send('Emulation.setTouchEmulationEnabled', {enabled: true});
  await page.evaluate(() => { window.seen = []; for (const type of ['pointerdown', 'pointerup', 'click']) window.addEventListener(type, event => seen.push([type, event.pointerType, event.timeStamp]), true); });
  await touch.send('Input.dispatchTouchEvent', {type: 'touchStart', touchPoints: [{x: box.x + 5, y: box.y + 5}]}); await page.waitForTimeout(80);
  await touch.send('Input.dispatchTouchEvent', {type: 'touchEnd', touchPoints: []});
  await page.locator('.rw-timeline [data-entry-id="e0"]').waitFor(); await asked(1);
  const seen = await page.evaluate(() => seen);
  assert.deepEqual(seen.map(one => one.slice(0, 2)), [['pointerdown', 'touch'], ['pointerup', 'touch'], ['click', 'touch']]);
  assert.deepEqual(counted(), ['/root/task-view']);
  // The same with a click 100 ms after the finger left.
  await page.click('.rw-close'); await page.locator('[data-task="alpha:a1"]').waitFor();
  const before = counted().length;
  await page.evaluate(async () => {
    const row = document.querySelector('[data-task="alpha:a1"] .ttl'), fire = type => row.dispatchEvent(new PointerEvent(type, {bubbles: true, cancelable: true, pointerType: 'touch'}));
    fire('pointerdown'); fire('pointerup'); await new Promise(resolve => setTimeout(resolve, 100)); fire('click');
  });
  await page.locator('.rw-timeline [data-entry-id="e0"]').waitFor(); await asked(before + 1);
  assert.deepEqual(counted().slice(before).filter(name => name !== '/root/work'), ['/root/task-view']);
});

browserTest('a long timeline shows its newest page at once; the older page joins below without moving what is read', async ({page, net, counted}) => {
  let release; net.older = new Promise(resolve => { release = resolve; }); net.entries = 80;
  await page.click('[data-task="alpha:a1"] .ttl');
  await page.locator('.rw-timeline [data-entry-id="e79"]').waitFor();
  assert.equal(await page.locator('.rw-timeline [data-entry-id]').count(), 50);
  const top = () => page.evaluate(() => document.querySelector('.rw-timeline [data-entry-id="e40"]').getBoundingClientRect().top);
  await page.evaluate(() => { document.querySelector('.rw-timeline [data-entry-id="e40"]').scrollIntoView(); window.kept = document.querySelector('[data-entry-id="e40"]'); });
  const before = await top(); release();
  await page.locator('.rw-timeline [data-entry-id="e0"]').waitFor({state: 'attached'});
  assert.equal(await page.locator('.rw-timeline [data-entry-id]').count(), 80);
  assert.equal(await top(), before); assert.equal(await page.evaluate(() => window.kept.isConnected), true);
  assert.deepEqual(counted(), ['/root/task-view', 'timeline_view']);
});

browserTest('a press that ends elsewhere is dropped', async ({page, counted, asked}) => {
  const box = await page.locator('[data-task=":g1"] .ttl').boundingBox();
  await page.mouse.move(box.x + 5, box.y + 5); await page.mouse.down(); await page.mouse.move(5, 690); await page.mouse.up(); await asked(1); await page.waitForTimeout(500);
  assert.equal(await page.locator('.rw-record').count(), 0);
  assert.equal(await page.evaluate(() => rwTaskPressed), null);
  assert.deepEqual(counted(), ['/root/task-view']);
});
