'use strict';
// The Explorer tab: every Project, subproject and Story as one chart, their Tasks as a list that drops down, and the record reader in the
// chart's place. What stands where is tested in tests/explorer-chart.test.js.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Browser checks are optional. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const root = path.join(__dirname, '..');
const read = file => fs.readFileSync(path.join(root, file), 'utf8');

test('the Explorer is Ordubashy’s tab, and sits just before Files', () => {
  const context = vm.createContext({window: {}, T_VIEW_LABEL: {}, T_VIEW_ICON: {}, setInterval() {}});
  vm.runInContext(read('js/testing-mode.js'), context);
  vm.runInContext(read('js/agentpane.js'), context);
  context.testingModeSetState(true);
  const views = context.agentPaneViews('global', 'ordubashy');
  assert.equal(views.indexOf('explorer'), views.indexOf('files') - 1);
  for (const role of ['global-worker', 'learning-applier', null]) {
    assert.ok(!context.agentPaneViews('global', role, ['explorer']).includes('explorer'));
    assert.equal(context.agentPaneViewAllowed(role, 'explorer'), false);
  }
  // Calendar and Journal lead it in the rail.
  assert.match(read('js/agentpane.js'), /\['calendar', 'context_graph', 'journal'\]\.includes\(view\)\), \.\.\.\(roleId === "ordubashy" \? \["work", "explorer", "files", "expert_agents"\] : \[\]\)/);
  const html = read('index.html');
  for (const asset of ['/js/explorer-chart.js', '/js/agent-explorer.js', '/css/agent-explorer.css']) assert.ok(html.includes(asset), asset);
  assert.ok(html.indexOf('/js/agent-files.js') < html.indexOf('/js/explorer-chart.js') && html.indexOf('/js/explorer-chart.js') < html.indexOf('/js/agent-explorer.js'));
});

test('the Explorer’s reader pairs with the Chat area the way Focus does, and leaving it is guarded', () => {
  const pane = read('js/agentpane.js'), workspace = read('js/agent-workspace.js');
  assert.match(pane, /const agpadPairedView = p => p\?\.view === 'focus' \|\| p\?\.view === 'explorer' \|\| p\?\.view === 'work';/);
  assert.equal((pane.match(/agpadPairedView\((_agpad|p)\) && typeof agentWorkspacePairedRecord === 'function'/g) || []).length, 3);
  assert.match(workspace, /\(p\.view === 'explorer' \? p\.explorerMount : p\.view === 'work' \? p\.workMount : p\.focusMount\)\?\.isConnected === true/);
  assert.match(workspace, /p\?\.view === 'explorer' && p\.explorerCanLeave && !await p\.explorerCanLeave\(\)/);
});

async function fixture(browser, {paired = false, kept = null, mount = true} = {}) {
  const page = await browser.newPage({viewport: {width: 1100, height: 700}});
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.setContent('<body style="margin:0"><aside class="tasks agpad" id="agpad" style="display:flex;flex-direction:column;height:700px;width:1100px"><div class="tbody" id="agpad-body" style="flex:1;min-height:0"></div></aside></body>');
  for (const file of ['app.css', 'css/shared.css', 'css/search-field.css', 'css/tasks.css', 'css/agent-files.css', 'css/agent-explorer.css', 'css/status-ball.css', 'css/record-workspace.css', 'css/agent-timeline.css'])
    await page.addStyleTag({path: path.join(root, file)});
  await page.evaluate(({paired, kept}) => {
    window.esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
    window.$ = (selector, host = document) => host.querySelector(selector);
    window.coreData = value => value;
    // This server has no read of a whole Task page, so the reader asks for each part itself.
    window.dataChanges = 0; window.dataChangedSince = () => false; window.cloneJson = value => structuredClone(value); window.api = async () => { throw new Error('404'); };
    window.T_VIEW_LABEL = {}; window.T_VIEW_ICON = {tasks: '<svg data-icon="tasks"></svg>', signoffs: '', timeline: '<svg data-icon="timeline"></svg>'};
    window.TASK_TYPE_LABELS = {task: 'Task', story: 'Story', customer: 'Customer', email: 'Email'};
    window.taskTypeIcon = type => ['story', 'customer', 'email'].includes(type) ? `<span class="task-type-icon task-type-icon-${type}"></span>` : '';
    window.agentPaneViewAllowed = (role, view) => role === 'ordubashy' && view === 'explorer';
    // A blank test page has no storage; a plain in-memory one stands in.
    const data = new Map(kept ? [['qorqut.explorer.chart', JSON.stringify(kept)]] : []);
    Object.defineProperty(window, 'localStorage', {configurable: true, value: {getItem: k => data.has(k) ? data.get(k) : null, setItem: (k, v) => data.set(k, String(v)), removeItem: k => data.delete(k)}});
    // Gamma is a subproject of Alpha; the helpers stand in for core.js's and store.js's.
    window.state = {projects: [{id: 'id-alpha', project_id: 'id-alpha', slug: 'alpha', name: 'Alpha'}, {id: 'id-beta', project_id: 'id-beta', slug: 'beta', name: 'Beta'},
      {id: 'id-gamma', project_id: 'id-gamma', slug: 'gamma', name: 'Gamma', parent_id: 'id-alpha'}]};
    window.workspaceProjectParent = b => b.parent_id && state.projects.some(x => x.id === b.parent_id) ? b.parent_id : null;
    window.workspaceProjectPath = b => { const names = []; for (let at = b; at; at = state.projects.find(x => x.id === at.parent_id)) names.unshift(at.name); return names.join(' › '); };
    window.watching = [];
    window.onChange = (kinds, scope, handler) => { const sub = {kinds, scope, handler}; watching.push(sub); return () => { watching = watching.filter(one => one !== sub); }; };
    window.sjToday = () => '2030-01-10';
    window.conversationMount = host => { host.textContent = 'Thread'; return {expand() {}, collapse() {}, refresh() {}, canLeave: () => true, dispose() { host.replaceChildren(); }}; };
    const task = (id, title, extra = {}) => ({id, title, status: 'open', task_type: 'task', parent_id: null, children: [], children_has_more: false, ...extra});
    // The synthetic layer, each scope's Tasks flat, as tasks_list gives them without a parent.
    window.LAYER = {
      '/root': [task('g1', 'Global chore')],
      '/project/alpha': [task('a1', 'Launch plan', {status: 'working', due: '2030-01-08'}), task('a2', 'Write copy', {parent_id: 'a1'}), task('a3', 'Pick a name', {user_needed: true, due: '2030-01-10'}),
        task('a4', 'Acme Ltd', {task_type: 'customer'}), task('a5', 'Shipped thing', {status: 'done'}), task('a6', 'Next spring', {snoozed_until: '2999-01-01T00:00:00Z'}),
        task('s1', 'The big story', {task_type: 'story', children: [{id: 's3', title: 'First step', status: 'done'}]}), task('s2', 'Second step', {parent_id: 's1'})],
      '/project/beta': [],
      '/project/gamma': [task('c1', 'Gamma chore', {status: 'blocked'})],
    };
    window.calls = []; window.failing = null;
    window.post = async (url, body) => {
      calls.push([url, body]);
      if (url.endsWith('/project_record_get')) return {project: {id: body.project_id, name: 'Alpha', summary: ''}};
      if (url.endsWith('/project_items_list')) return {items: [], next_cursor: null};
      if (url.endsWith('/timeline_view')) return {item: body.item, title: 'T', revision: 1, further: {}, state: {goal: {id: 'g', text: 'Goal of ' + body.item.type + ' ' + body.item.id}, decisions: [], facts: [], progress: null, questions: []},
        entries: [{id: 'g', sequence: 1, action: 'add', kind: 'goal', text: 'Goal of ' + body.item.type + ' ' + body.item.id, created_at: '2026-11-13T10:00:00Z', sources: [], refs: []}], links: {}, closed_questions: [], next_cursor: null};
      const match = /^(\/root|\/project\/[^/]+)\/operations\/tasks_list$/.exec(url);
      if (!match) throw new Error('unexpected ' + url);
      if (failing === match[1]) throw new Error('not now');
      let rows = LAYER[match[1]].filter(row => body.include_closed || !['done', 'cancelled'].includes(row.status));
      if ('parent_id' in body) rows = rows.filter(row => row.parent_id === body.parent_id);
      const from = Number(body.cursor || 0), size = window.pageSize || body.limit;
      return {tasks: rows.slice(from, from + size).map(row => ({...row})), next_cursor: from + size < rows.length ? String(from + size) : null};
    };
    if (paired) {
      window.agfocusLeftChatReady = () => true;
      window.pairedCalls = [];
      window.agfocusPairedSource = (record, parent) => { pairedCalls.push(record ? record.source : null); return true; };
    }
  }, {paired, kept});
  for (const file of ['feedback', 'search-field', 'agent-files', 'explorer-chart', 'agent-explorer', 'timeline-panel', 'record-workspace']) {
    // The Files script registers its tab on load; only its icon helper is used here.
    await page.addScriptTag({path: path.join(root, 'js', file + '.js')});
  }
  if (mount) {
    await page.evaluate(() => {
      window._agpad = window.p = {workspaceRole: 'ordubashy', el: document.querySelector('#agpad'), view: 'explorer'};
      agentExplorerMount(p);
    });
    await page.locator('[data-node="p:alpha"]').waitFor();
  }
  return {page, errors};
}
const nodes = page => page.evaluate(() => [...document.querySelectorAll('.agx-node')].map(node => [...node.querySelectorAll('span')].map(part => part.textContent).join(' | ')));
const listed = page => page.evaluate(() => [...document.querySelectorAll('.agexplorer-list .agexplorer-rows > button')].map(row =>
  `${row.dataset.fold ? '> ' : row.dataset.finished !== undefined ? '? ' : row.classList.contains('under') ? '- ' : ''}${[...row.querySelectorAll(row.dataset.task ? '.agexplorer-text, .agx-flag, small' : 'span, small')].map(part => part.textContent).join(' | ')}`));
const reads = page => page.evaluate(() => calls.filter(([url]) => url.endsWith('/tasks_list')).map(([url, body]) => [url.split('/operations')[0], body]));
const where = (page, id) => page.evaluate(id => { const box = document.querySelector(`[data-node="${id}"]`).getBoundingClientRect(); return [Math.round(box.x + box.width / 2), Math.round(box.y)]; }, id);
const drag = async (page, id, dx, dy) => { const [x, y] = await where(page, id); await page.mouse.move(x, y + 12); await page.mouse.down(); await page.mouse.move(x + dx / 2, y + 12 + dy / 2); await page.mouse.move(x + dx, y + 12 + dy); await page.mouse.up(); };
const remount = async page => { await page.evaluate(() => { p.workspaceDispose(); agentExplorerMount(p); }); await page.locator('[data-node="p:alpha"]').waitFor(); };
async function each(options, run) {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try { const {page, errors} = await fixture(browser, options); await run(page); assert.deepEqual(errors, []); } finally { await browser.close(); }
}

test('the chart is drawn from one read of every scope: Projects, subprojects and Stories, with a line from each to its parent', {skip: !available}, () => each({}, async page => {
  assert.deepEqual(await nodes(page), ['Global | 1 open', 'Alpha | 4 open | Needs you', 'Gamma | 1 open', 'The big story | 1 open, 1 done']);
  assert.equal(await page.locator('.agx-line').count(), 2);
  assert.equal(await page.locator('.agx-line.agx-to-story').count(), 1);
  assert.deepEqual((await reads(page)).map(([scope]) => scope).sort(), ['/project/alpha', '/project/beta', '/project/gamma', '/root']);
  for (const [, body] of await reads(page)) assert.deepEqual(body, {snooze_filter: 'all', include_closed: false, limit: 100});
  // Everything adds the Project with nothing open, faded.
  await page.click('[data-view="all"]');
  assert.equal((await nodes(page)).at(-1), 'Beta | Nothing open');
  assert.equal(await page.locator('[data-node="p:beta"].agx-quiet').count(), 1);
  assert.equal(await page.locator('[data-view="all"]').getAttribute('aria-pressed'), 'true');
}));

test('a scope with more than a page of Tasks is read to its end', {skip: !available}, () => each({mount: false}, async page => {
  await page.evaluate(() => { window.pageSize = 3; window._agpad = window.p = {workspaceRole: 'ordubashy', el: document.querySelector('#agpad'), view: 'explorer'}; agentExplorerMount(p); });
  await page.locator('[data-node="t:alpha:s1"]').waitFor();
  assert.equal((await nodes(page))[1], 'Alpha | 4 open | Needs you');
  assert.deepEqual((await reads(page)).filter(([scope]) => scope === '/project/alpha').map(([, body]) => body.cursor || null), [null, '3', '6']);
}));

test('a click on a node drops down its Tasks; another click, the empty board or Escape closes it', {skip: !available}, () => each({}, async page => {
  const list = page.locator('.agexplorer-list');
  assert.equal(await list.isVisible(), false);
  await page.click('[data-node="p:alpha"]');
  assert.equal(await list.locator('h2').textContent(), 'Alpha');
  assert.deepEqual(await listed(page), ['Pick a name | Needs you | due today', 'Launch plan | overdue since Jan 8', '- Write copy', 'Acme Ltd', '> Later | 1', '? Show finished']);
  assert.equal(await page.locator('[data-node="p:alpha"]').getAttribute('aria-expanded'), 'true');
  assert.equal(await list.locator('[data-task="a1"] .ntball.ntb-in_progress').count(), 1);
  assert.equal(await list.locator('[data-task="a4"] .task-type-icon-customer').count(), 1);
  await list.locator('[data-fold="Later"]').click();
  assert.ok((await listed(page)).includes('Next spring'));
  // The list hangs under its node, inside the board.
  const [box, board, node] = await Promise.all([list.boundingBox(), page.locator('.agexplorer-board').boundingBox(), page.locator('[data-node="p:alpha"]').boundingBox()]);
  assert.ok(box.y >= node.y + node.height && box.x >= board.x && box.x + box.width <= board.x + board.width && box.y + box.height <= board.y + board.height, JSON.stringify([box, board, node]));
  await page.click('[data-node="p:alpha"]', {position: {x: 70, y: 12}});
  assert.equal(await list.isVisible(), false);
  // A Story lists its own Tasks, the finished ones folded.
  await page.click('[data-node="t:alpha:s1"]');
  assert.deepEqual(await listed(page), ['Second step', '> Done | 1']);
  await page.keyboard.press('Escape');
  assert.equal(await list.isVisible(), false);
  assert.equal(await page.evaluate(() => document.activeElement.dataset.node), 't:alpha:s1');
  await page.keyboard.press('Enter');
  assert.equal(await list.isVisible(), true);
  await page.mouse.click(30, 660);
  assert.equal(await list.isVisible(), false);
}));

test('a Project’s finished Tasks are read when they are asked for', {skip: !available}, () => each({}, async page => {
  await page.click('[data-node="p:alpha"]');
  await page.evaluate(() => { calls.length = 0; });
  await page.click('[data-finished]');
  await page.locator('.agexplorer-list [data-task="a5"]').waitFor();
  assert.deepEqual(await reads(page), [['/project/alpha', {snooze_filter: 'all', include_closed: true, limit: 100, parent_id: null}]]);
  assert.deepEqual((await listed(page)).slice(-2), ['> Done | 1', 'Shipped thing']);
  assert.equal(await page.evaluate(() => getComputedStyle(document.querySelector('[data-task="a5"] .agexplorer-text')).textDecorationLine), 'line-through');
}));

test('search finds Projects, Stories and open Tasks by title, and goes to them', {skip: !available}, () => each({}, async page => {
  const found = () => page.evaluate(() => [...document.querySelectorAll('.agexplorer-found button')].map(row => [...row.querySelectorAll('.agexplorer-text, small')].map(part => part.textContent).join(' | ')));
  await page.fill('.agexplorer-top input[type=search]', 'gamma');
  assert.deepEqual(await found(), ['Gamma | Subproject of Alpha', 'Gamma chore | blocked, Alpha › Gamma']);
  await page.fill('.agexplorer-top input[type=search]', 'STOR');
  assert.deepEqual(await found(), ['The big story | Story in Alpha']);
  // A Project that Open now leaves out turns the chart to Everything.
  await page.fill('.agexplorer-top input[type=search]', 'beta');
  await page.keyboard.press('Enter');
  assert.equal(await page.locator('.agexplorer-found').isVisible(), false);
  assert.equal(await page.locator('[data-view="all"]').getAttribute('aria-pressed'), 'true');
  assert.equal(await page.locator('.agexplorer-list h2').textContent(), 'Beta');
  assert.equal(await page.locator('.agexplorer-list .agfiles-status').textContent(), 'No open tasks.');
  await page.fill('.agexplorer-top input[type=search]', 'zzz');
  assert.match(await page.locator('.agexplorer-found').textContent(), /No project or open task matches/);
}));

test('a Task and a Project open in the record reader in place of the chart, paired with the Chat area, and closing brings the chart back', {skip: !available}, () => each({paired: true}, async page => {
  const chart = page.locator('.agexplorer-board'), record = page.locator('.agexplorer-record');
  await page.click('[data-zoom="in"]');
  const before = await where(page, 'p:alpha');
  await page.click('[data-node="t:alpha:s1"]');
  await page.click('[data-task="s2"]');
  await record.locator('.rw-title').waitFor();
  assert.equal(await record.locator('.rw-title').textContent(), 'Second step');
  assert.equal(await chart.isVisible(), false);
  await page.waitForFunction(() => calls.some(([url]) => url.endsWith('/timeline_view')));
  assert.deepEqual(await page.evaluate(() => calls.filter(([url]) => url.endsWith('/timeline_view')).at(-1)[1].item), {type: 'task', id: 's2', project_id: 'id-alpha'});
  // While a record is open the chart is not read again; closing it reads once.
  await page.evaluate(() => { calls.length = 0; watching[0].handler(); });
  await page.waitForTimeout(80);
  assert.equal((await reads(page)).length, 0);
  await record.locator('.rw-close').click();
  await chart.waitFor();
  await page.waitForFunction(() => calls.filter(([url]) => url.endsWith('/tasks_list')).length === 4);
  assert.deepEqual(await where(page, 'p:alpha'), before);
  // A Project opens on its Folder tab, and its thread is the Chat area's.
  await page.click('[data-node="p:alpha"]');
  await page.click('.agexplorer-list [data-open]');
  await record.locator('.rw-project-name').waitFor();
  assert.equal(await record.locator('.rw-record').getAttribute('data-tab'), 'dashboard');
  assert.equal(await record.locator('[data-rw-tab="chat"]').count(), 0);
  await record.locator('.rw-open-thread').click();
  assert.deepEqual(await page.evaluate(() => pairedCalls.at(-1)), {type: 'project', id: 'id-alpha', project_id: 'id-alpha'});
  // Global has no record page.
  await record.locator('.rw-close').click();
  await page.click('[data-node="global"]');
  assert.equal(await page.locator('.agexplorer-list [data-open]').count(), 0);
}));

test('a dragged node keeps its place, with all the others, until Tidy up', {skip: !available}, () => each({}, async page => {
  const start = await where(page, 'p:gamma'), other = await where(page, 'p:alpha');
  assert.equal(await page.locator('[data-tidy]').isVisible(), false);
  await drag(page, 'p:gamma', -120, 60);
  assert.deepEqual(await where(page, 'p:gamma'), [start[0] - 120, start[1] + 60]);
  assert.equal(await page.locator('.agexplorer-list').isVisible(), false, 'the end of a drag is not a click');
  // Another visit of the tab, and a new Project: nothing that stood somewhere has moved.
  await page.evaluate(() => { state.projects.push({id: 'id-new', project_id: 'id-new', slug: 'new', name: 'New', parent_id: 'id-alpha'}); LAYER['/project/new'] = [{id: 'n1', title: 'First', status: 'open', task_type: 'task'}]; });
  await remount(page);
  await page.locator('[data-node="p:new"]').waitFor();
  const gap = async (a, b) => { const [p, q] = [await where(page, a), await where(page, b)]; return [p[0] - q[0], p[1] - q[1]]; };
  // Another view of the board may round a place to the next pixel.
  const near = (a, b) => Math.abs(a[0] - b[0]) < 2 && Math.abs(a[1] - b[1]) < 2, moved = [start[0] - 120 - other[0], start[1] + 60 - other[1]];
  assert.ok(near(await gap('p:gamma', 'p:alpha'), moved));
  await page.click('[data-tidy]');
  assert.equal(await page.locator('[data-tidy]').isVisible(), false);
  assert.equal(await page.evaluate(() => JSON.parse(localStorage.getItem('qorqut.explorer.chart')).places.now), null);
  assert.ok(!near(await gap('p:gamma', 'p:alpha'), moved));
}));

test('the wheel moves the board, with Ctrl it zooms at the pointer, and the percentage shows the whole chart', {skip: !available}, () => each({}, async page => {
  const [x, y] = await where(page, 'p:alpha');
  await page.mouse.move(x, y);
  await page.mouse.wheel(0, 50);
  assert.deepEqual(await where(page, 'p:alpha'), [x, y - 50]);
  const zoom = () => page.locator('[data-fit]').textContent().then(text => parseInt(text, 10));
  const before = await zoom();
  await page.mouse.move(x, y - 50);
  await page.keyboard.down('Control'); await page.mouse.wheel(0, 200); await page.keyboard.up('Control');
  assert.ok(await zoom() < before);
  assert.deepEqual(await where(page, 'p:alpha'), [x, y - 50]);
  await page.click('[data-fit]');
  const board = await page.locator('.agexplorer-board').boundingBox();
  for (const box of await page.evaluate(() => [...document.querySelectorAll('.agx-node')].map(node => node.getBoundingClientRect().toJSON()))) assert.ok(box.top >= board.y && box.bottom <= board.y + board.height && box.left >= board.x && box.right <= board.x + board.width);
}));

test('Tasks that change are read again for their own scope, not more than every 20 seconds, and the view stays where it is', {skip: !available}, () => each({mount: false}, async page => {
  await page.clock.install();
  await page.evaluate(() => { window._agpad = window.p = {workspaceRole: 'ordubashy', el: document.querySelector('#agpad'), view: 'explorer'}; agentExplorerMount(p); });
  await page.locator('[data-node="p:alpha"]').waitFor();
  assert.deepEqual(await page.evaluate(() => watching.map(one => [one.kinds.join(), one.scope])), [['tasks', ''], ['tasks', 'id-alpha'], ['tasks', 'id-beta'], ['tasks', 'id-gamma']]);
  await page.click('[data-zoom="in"]');
  const before = await where(page, 'p:alpha');
  await page.evaluate(() => { calls.length = 0; LAYER['/project/beta'].push({id: 'b1', title: 'New work', status: 'open', task_type: 'task'}); const beta = watching.find(one => one.scope === 'id-beta'); beta.handler(); beta.handler(); });
  await page.clock.runFor(15000);
  assert.equal((await reads(page)).length, 0);
  await page.clock.runFor(6000);
  await page.locator('[data-node="p:beta"]').waitFor();
  assert.deepEqual((await reads(page)).map(([scope]) => scope), ['/project/beta']);
  assert.equal((await where(page, 'p:alpha'))[1], before[1]);
  await page.evaluate(() => { p.workspaceDispose(); });
  assert.equal(await page.evaluate(() => watching.length), 0);
}));

test('a scope that cannot be read keeps what it showed, says so, and is tried again', {skip: !available}, () => each({}, async page => {
  await page.evaluate(() => { failing = '/project/alpha'; LAYER['/root'].push({id: 'g2', title: 'Another', status: 'open', task_type: 'task'}); });
  await remount(page);
  await page.locator('.agexplorer-note [data-retry]').waitFor();
  assert.deepEqual((await nodes(page)).slice(0, 2), ['Global | 2 open', 'Alpha | 4 open | Needs you']);
  assert.match(await page.locator('.agexplorer-note').textContent(), /One project could not be read\./);
  await page.evaluate(() => { failing = null; });
  await page.click('[data-retry]');
  await page.waitForFunction(() => !document.querySelector('.agexplorer-note').textContent);
}));

test('nothing on the chart moves or fades under the pointer, in either theme', {skip: !available}, () => each({}, async page => {
  await page.addStyleTag({path: path.join(root, 'css/theme-light.css')});
  for (const theme of ['dark', 'light']) {
    await page.evaluate(theme => { document.documentElement.dataset.theme = theme; }, theme);
    const look = () => page.evaluate(() => [...document.querySelectorAll('.agx-node')].map(node => { const css = getComputedStyle(node), box = node.getBoundingClientRect(); return [css.backgroundColor, css.color, css.opacity, box.x, box.y, box.width]; }));
    await page.mouse.move(5, 5);
    const still = await look();
    await page.hover('[data-node="p:alpha"]');
    await page.waitForTimeout(200);
    assert.deepEqual(await look(), still, theme);
  }
}));

test('the list divider that Settings and the work folder use drags, clamps, resets and is remembered', {skip: !available}, () => each({mount: false}, async page => {
  const mount = () => page.evaluate(() => {
    document.querySelector('#agpad-body').innerHTML = '<section class="agfiles" style="height:600px"><div class="agfiles-layout"><div class="agfiles-tree"></div><section class="agfiles-detail"></section></div></section>';
    agentSplitMount(document.querySelector('.agfiles-layout'), 'test.listWidth');
  });
  await mount();
  const listWidth = () => page.evaluate(() => Math.round(document.querySelector('.agfiles-tree').getBoundingClientRect().width));
  const kept = () => page.evaluate(() => localStorage.getItem('test.listWidth'));
  const handle = page.locator('.agfiles-split');
  assert.equal(await handle.getAttribute('role'), 'separator');
  assert.equal(await handle.getAttribute('aria-orientation'), 'vertical');
  const start = await listWidth();
  const box = await handle.boundingBox();
  const y = box.y + 100, x = box.x + box.width / 2;
  await page.mouse.move(x, y); await page.mouse.down(); await page.mouse.move(x + 100, y); 
  assert.equal(await page.evaluate(() => document.querySelector('.agfiles-layout').classList.contains('agfiles-resizing')), true);
  await page.mouse.up();
  assert.equal(await listWidth(), start + 100);
  assert.equal(await kept(), String(start + 100));
  // Clamps: far left stops at 200, far right leaves the reader 320.
  let b = await handle.boundingBox();
  await page.mouse.move(b.x + 3, y); await page.mouse.down(); await page.mouse.move(0, y); await page.mouse.up();
  assert.equal(await listWidth(), 200);
  b = await handle.boundingBox();
  await page.mouse.move(b.x + 3, y); await page.mouse.down(); await page.mouse.move(1090, y); await page.mouse.up();
  assert.equal(await listWidth(), await page.evaluate(() => document.querySelector('.agfiles-layout').clientWidth) - 320);
  // Keyboard, then double-click reset.
  await handle.focus(); await page.keyboard.press('ArrowLeft');
  const afterKey = await listWidth();
  await page.keyboard.press('ArrowRight');
  assert.equal(await listWidth(), afterKey + 16);
  await handle.dblclick();
  assert.equal(await listWidth(), start);
  assert.equal(await kept(), null);
  // Remembered across a fresh mount.
  await page.evaluate(() => { localStorage.setItem('test.listWidth', '300'); });
  await mount();
  assert.equal(await listWidth(), 300);
  // A window too narrow for the stored width keeps both sides within their limits.
  await page.setViewportSize({width: 700, height: 700});
  await page.evaluate(() => { document.querySelector('#agpad').style.width = '700px'; });
  await page.waitForFunction(() => document.querySelector('.agfiles-tree').getBoundingClientRect().width <= 380);
  assert.ok(await listWidth() >= 200);
}));
