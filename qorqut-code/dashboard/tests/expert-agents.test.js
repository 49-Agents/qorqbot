'use strict';
// The Expert agents tab: the owner's sessions beside Ordubashy's own chat, each with its work folder.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
let chromium;
try { ({chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright')); } catch (_) { /* Browser checks are optional. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const root = path.join(__dirname, '..');
const read = file => fs.readFileSync(path.join(root, file), 'utf8');
const script = () => read('js/expert-agents.js');

// The task ball's tables, as tasks.js defines them, and the two icons the tab draws.
function context() {
  const stored = new Map();
  return vm.createContext({window: {}, localStorage: {
      getItem: key => stored.has(String(key)) ? stored.get(String(key)) : null,
      setItem: (key, value) => { stored.set(String(key), String(value)); },
      removeItem: key => { stored.delete(String(key)); }},
    T_VIEW_LABEL: {}, T_VIEW_ICON: {}, AICONS: {zap: '<path d="zap"/>'},
    aicon: name => `<svg data-icon="${name}"></svg>`,
    T_ORDER: ['open', 'working', 'waiting', 'done'],
    T_STATES: ['open', 'working', 'blocked', 'needs_input', 'waiting', 'done', 'cancelled'],
    T_LABEL: {open: 'Open', working: 'Working', blocked: 'Blocked', needs_input: 'Needs your input', waiting: 'Waiting', done: 'Done', cancelled: 'Cancelled'}});
}

test('the tab is Ordubashy’s: named Expert agents, and the lightning glyph', () => {
  const loaded = context();
  vm.runInContext(script(), loaded);
  assert.equal(loaded.T_VIEW_LABEL.expert_agents, 'Expert agents');
  assert.match(String(loaded.T_VIEW_ICON.expert_agents), /data-icon="zap"/);
  // The pane's own two one-line declarations allow it, beside the Explorer's.
  const pane = read('js/agentpane.js');
  assert.match(pane, /roleId === "ordubashy" \? \["work", "explorer", "files", "expert_agents"\]/);
  assert.match(pane, /if \(view === "expert_agents"\) \{ expertAgentsMount\(p\); return; \}/);
  // The page loads the tab's file and style sheet after the Files ones it reuses.
  const html = read('index.html');
  for (const asset of ['/js/expert-agents.js', '/css/expert-agents.css']) assert.ok(html.includes(asset), asset);
  assert.ok(html.indexOf('/js/agent-files.js') < html.indexOf('/js/expert-agents.js'));

  const paneContext = vm.createContext({window: {}, T_VIEW_LABEL: {}, T_VIEW_ICON: {}, setInterval() {}});
  vm.runInContext(read('js/testing-mode.js'), paneContext);
  vm.runInContext(read('js/agentpane.js'), paneContext);
  paneContext.testingModeSetState(true);
  const views = paneContext.agentPaneViews('global', 'ordubashy');
  assert.equal(views.indexOf('expert_agents'), views.indexOf('files') + 1);
  for (const role of ['global-worker', 'learning-applier', null])
    assert.ok(!paneContext.agentPaneViews('global', role, [], false, 'agent-1').includes('expert_agents'), String(role));
  // The left-hand chat is one hook in and one hook out; the chat itself belongs to the other file.
  assert.match(script(), /window\.expertAgentsOpenChat\?\.\(session\)/);
  assert.match(script(), /window\.expertAgentsCloseChat\?\.\(\)/);
});

test('the row model, the ball’s cycle and the bodies the routes take', () => {
  const loaded = context();
  vm.runInContext(script(), loaded);
  const row = {...loaded.expertAgentsRowModel({id: 'abc234', class: 'business-planner', group: 'business-planner',
    name: '  Growth plan ', display_name: ' Growth plan ', summary: ' Plan\n the  quarter ', state: 'waiting',
    unread: true, active_at: '2026-12-15T10:00:00.000Z', folder: 'expert-agents/work/business-planner/abc234'})};
  assert.deepEqual(row, {id: 'abc234', classId: 'business-planner', groupId: 'business-planner', name: 'Growth plan',
    summary: 'Plan the quarter', second: 'Plan the quarter', state: 'waiting', unread: true, movable: false,
    elsewhere: null, folder: 'expert-agents/work/business-planner/abc234',
    activeAt: Date.parse('2026-12-15T10:00:00.000Z')});
  // The second line is the summary, or else the day it was last active; where another client holds the conversation the
  // line says so, and a row may be moved only when Qorqbot found it in no class folder.
  const bare = {...loaded.expertAgentsRowModel({id: 'abc236', group: null, name: '', title: '',
    active_at: '2026-12-15T10:00:00.000Z', movable: true, elsewhere: {app: 'claude-app', busy: true}})};
  assert.equal(bare.name, 'Untitled');
  assert.equal(bare.groupId, '');
  assert.match(bare.second, /open in Claude app$/);
  assert.equal(bare.movable, true);
  assert.deepEqual({...bare.elsewhere}, {app: 'claude-app', busy: true});
  assert.equal(loaded.expertAgentsRowModel({elsewhere: {app: 'terminal'}}).second, ' · open in terminal');
  // A session the model has not named reads as Untitled; a state the ball does not know reads as Open.
  const unnamed = {...loaded.expertAgentsRowModel({id: 'abc235', class: 'business-planner'})};
  assert.equal(unnamed.name, 'Untitled');
  assert.equal(unnamed.summary, '');
  assert.equal(unnamed.second, '');
  assert.equal(unnamed.state, 'open');
  assert.equal(unnamed.unread, false);
  assert.equal(loaded.expertAgentsRowModel({id: 'abc236', state: 'not_a_state'}).state, 'open');
  // Unread is exactly the route's flag: a new reply after the last time the owner saw the chat.
  assert.equal(loaded.expertAgentsRowModel({id: 'a', unread: 'true'}).unread, false);
  assert.equal(loaded.expertAgentsRowModel({id: 'a', unread: true}).unread, true);
  // A click cycles the task ball's four states; a right-click offers the picker's six, without needs_input.
  const cycle = [];
  let state = 'open';
  for (let step = 0; step < 4; step++) { cycle.push(state); state = loaded.expertAgentsBallNext(state); }
  assert.deepEqual(cycle, ['open', 'working', 'waiting', 'done']);
  assert.equal(state, 'open');
  assert.equal(loaded.expertAgentsBallNext('not_a_state'), 'open');
  assert.deepEqual([...loaded.xaStateMenu()], ['open', 'working', 'blocked', 'waiting', 'done', 'cancelled']);
  // The state save carries the state alone; the rename carries the owner's trimmed name; a move names only its group.
  assert.deepEqual({...loaded.expertAgentsStateBody('done')}, {state: 'done'});
  assert.deepEqual({...loaded.expertAgentsNameBody('  Quarterly plan  ')}, {name: 'Quarterly plan'});
  assert.deepEqual({...loaded.expertAgentsCreateBody({classId: 'business-planner', provider: 'claude', name: ' Q4 '})},
    {class: 'business-planner', provider: 'claude', name: 'Q4'});
  assert.deepEqual({...loaded.expertAgentsCreateBody({classId: 'business-planner', provider: '', name: '  '})},
    {class: 'business-planner'});
  assert.deepEqual({...loaded.expertAgentsGroupBody('researcher')}, {group: 'researcher'});
  assert.deepEqual({...loaded.expertAgentsGroupBody('')}, {group: null});
});

test('the groups are the loaded classes in their order, then everything else, newest active first', () => {
  const loaded = context();
  vm.runInContext(script(), loaded);
  const groups = loaded.expertAgentsGroupList({groups: [
      {id: 'business-planner', title: 'Business planner'}, {id: 'researcher', title: 'Researcher'}]},
    [{id: 'a', group: 'business-planner', active_at: '2026-12-15T09:00:00.000Z'},
     {id: 'b', group: 'business-planner', active_at: '2026-12-15T10:00:00.000Z'},
     {id: 'c', group: null, active_at: '2026-12-15T11:00:00.000Z'},
     {id: 'd', group: 'not-loaded', active_at: '2026-12-15T12:00:00.000Z'}]);
  assert.deepEqual(Array.from(groups, group => [group.id, group.title, Array.from(group.rows, row => row.id)]), [
    ['business-planner', 'Business planner', ['b', 'a']],
    ['researcher', 'Researcher', []],
    ['', 'Other', ['d', 'c']]]);
  // With every session in a loaded class, the group of everything else is not drawn at all.
  assert.deepEqual(Array.from(loaded.expertAgentsGroupList({groups: [{id: 'researcher', title: 'Researcher'}]},
    [{id: 'a', group: 'researcher'}]), group => group.id), ['researcher']);
  // A folded group is remembered by the browser, across the tab being left and opened again.
  loaded.expertAgentsSaveFolded(new Set(['researcher']));
  assert.deepEqual(Array.from(loaded.expertAgentsFolded()), ['researcher']);
  const fresh = context();
  vm.runInContext(script(), fresh);
  assert.deepEqual(Array.from(fresh.expertAgentsFolded()), []);
});

async function fixture(browser, {pane = false} = {}) {
  const page = await browser.newPage({viewport: {width: 1100, height: 700}});
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  // The reference elements the tab copies: the Journal's notes nav and the Files tab's list and reader, inside the
  // same `.tasks` host so the same rules reach both. Hidden, so only their computed styles are read.
  await page.setContent(`<body style="margin:0"><aside class="tasks agpad" id="agpad" style="display:flex;flex-direction:column;height:700px;width:1100px">
    <div class="tbody" id="agpad-body" style="flex:1;min-height:0"></div>
    <div id="xa-refs" hidden>
      <section class="agent-journal-host nt"><div class="nted"><div class="ntside">
        <div class="ntsidectrl"><button class="nticon ntnewpage" data-ref="new"><svg data-icon="plus"></svg></button></div>
        <div class="ntlist"><div class="ntrow"><span class="ntrttl" data-ref="name">Title</span><span class="ntrtime" data-ref="time">Dec</span></div></div>
        <div class="ntfoot" data-ref="foot">3 pages</div>
      </div></div></section>
      <section class="agfiles">
        <header class="agfiles-head"><div><strong data-ref="strong">Operations files</strong><span data-ref="span">projects</span></div></header>
        <div class="agfiles-layout"><div class="agfiles-tree"><div class="agfiles-row"><button class="agfiles-name"><span data-ref="fname">plan.md</span></button></div></div>
          <section class="agfiles-detail"><div class="agfiles-folder-head"><h2 data-ref="h2">Folder</h2><p data-ref="p">text</p><div class="agfiles-folder-path" data-ref="path">projects</div></div></section></div>
      </section>
    </div>
  </aside></body>`);
  for (const file of ['app.css', 'css/notes.css', 'css/tasks.css', 'css/agent-files.css', 'css/expert-agents.css'])
    await page.addStyleTag({path: path.join(root, file)});
  await page.evaluate(() => {
    // A blank test page has no storage; a plain in-memory one stands in for it. The draggable dividers read and write
    // `localStorage` directly (as the Explorer's split does), so it gets the same stand-in.
    const stored = new Map();
    Object.defineProperty(window, 'localStorage', {configurable: true, value: {
      getItem: key => stored.has(String(key)) ? stored.get(String(key)) : null,
      setItem: (key, value) => { stored.set(String(key), String(value)); },
      removeItem: key => { stored.delete(String(key)); },
    }});
    window.ls = (key, value) => {
      if (value === undefined) return stored.has(key) ? stored.get(key) : null;
      stored.set(key, String(value));
      return null;
    };
    window.esc = value => String(value ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
    window.$ = (selector, host = document) => host.querySelector(selector);
    window.T_VIEW_LABEL = {};
    window.T_VIEW_ICON = {};
    window.AICONS = {zap: '<path d="zap"/>'};
    window.aicon = name => `<svg data-icon="${name}"></svg>`;
    window.T_ORDER = ['open', 'working', 'waiting', 'done'];
    window.T_STATES = ['open', 'working', 'blocked', 'needs_input', 'waiting', 'done', 'cancelled'];
    window.T_LABEL = {open: 'Open', working: 'Working', blocked: 'Blocked', needs_input: 'Needs your input', waiting: 'Waiting', done: 'Done', cancelled: 'Cancelled'};
    window.ICO_PLUS = '<svg data-icon="plus"></svg>';
    window.ICO_PENCIL = '<svg data-icon="pencil"></svg>';
    window.toast = message => { (window.toasts ||= []).push(message); };
    window.coreData = answer => {
      if (!answer || !['ok', 'accepted'].includes(answer.status) || answer.error || !answer.data) throw new Error('The stub refused this request.');
      return answer.data;
    };
    window.uiFailure = error => error?.message || 'This did not work.';
    // The real menu and dialog components draw into the page; here their items are what a test reads.
    window.menus = [];
    window.dropdowns = [];
    window.ctxMenu = (x, y, items) => { window.menus.push(items.map(item => item.label)); };
    window.dropdown = (anchor, items, pick, current) => { window.dropdowns.push({items: items.map(item => item.label), current, pick}); };
    window.modals = [];
    window.modal = options => { window.modals.push({title: options?.title || '', body: String(options?.body || '')}); return {el: document.body, close() {}}; };
    window.opened = [];
    window.closeCalls = 0;
    window.expertAgentsOpenChat = session => { window.opened.push(session.id); };
    window.expertAgentsCloseChat = () => { window.closeCalls += 1; };
    window.groups = [{id: 'business-planner', title: 'Business planner'}, {id: 'researcher', title: 'Researcher'}];
    window.sessions = [
      {id: 's1', class: 'business-planner', group: 'business-planner', name: 'Growth plan', display_name: 'Growth plan',
        summary: 'Plans the quarter with the owner.', state: 'waiting', unread: true, open: true, turn_running: false,
        origin: 'own', folder: 'expert-agents/work/business-planner/s1', active_at: '2026-12-15T10:00:00.000Z',
        movable: false, elsewhere: null},
      {id: 's2', class: 'business-planner', group: 'business-planner', name: '', display_name: 'Untitled', summary: '',
        state: 'open', unread: false, open: false, turn_running: false, origin: 'own',
        folder: 'expert-agents/work/business-planner/s2', active_at: '2026-12-14T09:00:00.000Z', movable: false,
        elsewhere: null},
    ];
    window.workfolder = {
      'expert-agents/work/business-planner/s1': [
        {path: 'expert-agents/work/business-planner/s1/plan.md', name: 'plan.md', kind: 'file', size: 2048},
        {path: 'expert-agents/work/business-planner/s1/notes', name: 'notes', kind: 'directory'},
      ],
      'expert-agents/work/business-planner/s1/notes': [
        {path: 'expert-agents/work/business-planner/s1/notes/today.md', name: 'today.md', kind: 'file', size: 12},
      ],
    };
    window.reads = [];
    window.writes = [];
    window.api = async url => {
      window.reads.push(url);
      if (url === '/root/expert-agents/sessions')
        return {status: 'ok', data: {sessions: sessions.map(row => ({...row})), groups: groups.map(group => ({...group}))}};
      if (url === '/root/expert-agents/classes')
        return {status: 'ok', data: {classes: [{id: 'business-planner', title: 'Business planner'},
          {id: 'researcher', title: 'Researcher'}], providers: [{id: 'claude', name: 'Claude Code', ready: true}],
          default_provider: 'claude'}};
      if (url.startsWith('/root/files/directory?')) {
        const params = new URLSearchParams(url.slice(url.indexOf('?') + 1));
        const entries = (workfolder[params.get('path')] || []).map(entry => ({...entry}));
        return {status: 'ok', data: {entries, total: entries.length, next_cursor: null}};
      }
      throw new Error('Unexpected read: ' + url);
    };
    window.post = async (url, body) => {
      window.writes.push([url, body]);
      if (url === '/root/expert-agents/sessions/s1/archive') return {status: 'ok', data: {...sessions[0]}};
      const held = sessions.find(row => `/root/expert-agents/sessions/${row.id}` === url);
      if (held) {
        // The route answers the row as it now stands: an owner's name is also the name the row reads as.
        const answer = {...held, ...body};
        if ('name' in body) answer.display_name = body.name || held.display_name;
        return {status: 'ok', data: answer};
      }
      throw new Error('Unexpected write: ' + url);
    };
  });
  if (pane) await preparePane(page);
  // The Files script registers its own tab on load; only its icon helpers and classes are reused here. The Explorer's
  // script carries the work folder's tree/reader divider (`agentSplitMount`), which the tab reuses.
  await page.addScriptTag({path: path.join(root, 'js/feedback.js')});
  await page.addScriptTag({path: path.join(root, 'js/agent-files.js')});
  await page.addScriptTag({path: path.join(root, 'js/agent-explorer.js')});
  await page.addScriptTag({path: path.join(root, 'js/expert-agents.js')});
  await page.evaluate(pane => {
    if (pane) return agpadMount('Ordubashy', $('#agpad'), {
      agentId: 'agent-1', workspaceRole: 'ordubashy', initialView: 'expert_agents', isCurrent: () => window.currentAgent,
    });
    window.p = {workspaceRole: 'ordubashy', el: document.querySelector('#agpad'), view: 'expert_agents'};
    expertAgentsMount(p);
  }, pane);
  await page.locator('.xa-row').first().waitFor();
  return {page, errors};
}

// Stop time before agentpane.js registers its interval. Keep the pane's own mount, view changes and visibility checks.
async function preparePane(page) {
  await page.clock.install({time: new Date('2026-01-01T00:00:00Z')});
  await page.clock.pauseAt(new Date('2026-01-01T00:01:00Z'));
  await page.evaluate(() => {
    document.body.classList.add('agsplit');
    window.state = {scope: 'global', project: null};
    window.currentAgent = true;
    window.tHead = () => '<div class="tbody" id="agpad-body" style="flex:1;min-height:0"></div>';
    window.tWireHead = window.moveTInd = window.agfocusMount = () => {};
    window.focusTicks = 0;
    window.agfocusTick = () => { window.focusTicks++; };
    const schedule = window.setInterval.bind(window);
    window.intervals = [];
    window.setInterval = (fn, ms, ...args) => {
      intervals.push(ms);
      return schedule(fn, ms, ...args);
    };
    const read = window.api, write = window.post;
    window.start = Date.now();
    window.sessionReads = [];
    window.api = async url => {
      if (url === '/root/extensions') return {status: 'ok', data: {extensions: []}};
      if (url === '/root/expert-agents/sessions') sessionReads.push(Date.now() - start);
      return read(url);
    };
    window.post = async (url, body) => url === '/root/operations/workspace_types'
      ? {status: 'ok', data: {types: WORKSPACE_SEED}} : write(url, body);
  });
  // The tab shows only in Testing mode.
  await page.evaluate(() => { window.testingModeEnabled = () => true; });
  await page.addScriptTag({path: path.join(root, 'js/agentpane.js')});
}

async function paneFixture(browser, t) {
  const {page, errors} = await fixture(browser, {pane: true});
  const advance = async (ms, expected) => {
    await page.clock.runFor(ms);
    const {time, reads} = await page.evaluate(() => ({time: Date.now() - start, reads: sessionReads}));
    t.diagnostic(`At ${time} ms, GET /root/expert-agents/sessions at [${reads.join(', ')}] ms`);
    assert.deepEqual(reads, expected, `session reads at ${time} ms`);
  };
  return {page, errors, advance};
}

test('the pane timer refreshes visible Expert agents rows every three seconds and stops on disposal', {skip: !available}, async t => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors, advance} = await paneFixture(browser, t);
    const title = page.locator('.xa-row[data-id="s1"] .ntrttl');
    assert.ok(await title.isVisible());
    await page.evaluate(() => { sessions[0].name = 'Changed elsewhere'; sessions[0].display_name = 'Changed elsewhere'; });
    await advance(2999, [0]);
    assert.equal(await title.textContent(), 'Growth plan');
    assert.equal(await page.evaluate(() => focusTicks), 3); // Mount and two shared ticks.
    await advance(1, [0, 3000]);
    assert.equal(await title.textContent(), 'Changed elsewhere');
    const first = [0, 3000, 6000];
    await advance(3000, first);

    await page.evaluate(() => { Object.defineProperty(document, 'hidden', {configurable: true, value: true}); });
    await advance(6000, first);
    await page.evaluate(() => { delete document.hidden; });
    const resumed = [...first, 13000];
    await advance(1000, resumed);
    await page.evaluate(() => { window.currentAgent = false; });
    await advance(3000, resumed);
    await page.evaluate(() => { window.currentAgent = true; _agpad.open = false; agpadVisibility(_agpad); });
    await advance(3000, resumed);
    await page.evaluate(() => { _agpad.open = true; agpadVisibility(_agpad); _agpad.el.remove(); });
    await advance(3000, resumed);
    await page.evaluate(() => { document.body.append(_agpad.el); agpadSetView(_agpad, 'focus'); });
    assert.equal(await title.count(), 0);
    await advance(3000, resumed);

    await page.evaluate(() => agpadSetView(_agpad, 'expert_agents'));
    const remounted = [...resumed, 25000];
    await advance(2999, remounted);
    assert.ok(await title.isVisible());
    await advance(1, [...remounted, 28000]);

    // Hold a scheduled answer until the pane is disposed, with its old DOM still connected.
    await page.evaluate(() => {
      sessions[0].name = 'Late answer';
      sessions[0].display_name = 'Late answer';
      const read = window.api;
      window.api = async url => {
        const answer = read(url);
        if (url === '/root/expert-agents/sessions') await new Promise(resolve => { window.release = resolve; });
        return answer;
      };
    });
    const last = [...remounted, 28000, 31000];
    await advance(3000, last);
    await page.evaluate(() => { agpadDispose(); release(); });
    await advance(6000, last);
    assert.equal(await title.textContent(), 'Changed elsewhere');
    assert.deepEqual(await page.evaluate(() => intervals), [1000]);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('the pane timer counts three seconds from the immediate refresh when chat marks a reply seen', {skip: !available}, async t => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors, advance} = await paneFixture(browser, t);
    // Use the chat controller's own seen timer and callback with a finished reply at the bottom of the view.
    await page.evaluate(() => {
      document.body.insertAdjacentHTML('afterbegin', '<div id="global-agent-chat"><div class="gchat-view-host"></div></div>');
      window.globalAgentViewActive = {};
      window.mountChatView = () => ({render() {}, isAtBottom: () => true, getDraft: () => '', setDraft() {}, dispose() {}});
      window.evUrl = url => url;
      window.EventSource = class extends EventTarget { close() {} };
      const read = window.api;
      window.api = async url => {
        if (url === '/root/expert-agents/classes') return {status: 'ok', data: {classes: []}};
        if (url === '/root/expert-agents/sessions/s1/chat?limit=30')
          return {status: 'ok', data: {entries: [{key: 'reply', speaker: 'agent', partial: false, text: 'Ready'}]}};
        return read(url);
      };
      window.post = async (url, body) => {
        writes.push([url, body]);
        if (url !== '/root/expert-agents/sessions/s1/seen') throw new Error('Unexpected write: ' + url);
        sessions[0].unread = false;
        return {status: 'ok', data: {}};
      };
    });
    await page.addScriptTag({path: path.join(root, 'js/expert-chat.js')});
    const row = page.locator('.xa-row[data-id="s1"]');
    await advance(3000, [0, 3000]);
    await row.dispatchEvent('click');
    await advance(399, [0, 3000]);
    assert.equal(await row.getAttribute('data-unread'), 'true');
    await advance(1, [0, 3000, 3400]);
    assert.equal(await row.getAttribute('data-unread'), null);
    // The next poll counts from the refresh the mark asked for, not from the poll before it: three seconds later is
    // the pane's tick at 7000 ms, since the one after the mark is at 3400 ms.
    await advance(3599, [0, 3000, 3400]);
    await advance(1, [0, 3000, 3400, 7000]);
    assert.deepEqual(await page.evaluate(() => writes), [['/root/expert-agents/sessions/s1/seen', {}]]);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('the nav lists sessions with the ball, the name, one summary line and the unread dot', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    assert.deepEqual(await page.evaluate(() => [...document.querySelectorAll('.xa-row')].map(row => ({
      name: row.querySelector('.ntrttl').textContent,
      summary: row.querySelector('.xa-sum').textContent,
      ball: row.querySelector('.ball').getAttribute('class'),
      unread: row.hasAttribute('data-unread'),
    }))), [
      {name: 'Growth plan', summary: 'Plans the quarter with the owner.', ball: 'ball waiting', unread: true},
      // A session with no summary shows the day it was last active instead.
      {name: 'Untitled', summary: '14 Dec', ball: 'ball open', unread: false},
    ]);
    assert.equal(await page.locator('#xa-foot').textContent(), '2 sessions');

    // A click opens that session's chat through the one hook and selects its row.
    await page.click('[data-id="s2"]');
    assert.deepEqual(await page.evaluate(() => opened), ['s2']);
    assert.equal(await page.locator('[data-id="s2"]').getAttribute('aria-current'), 'true');
    assert.equal(await page.locator('[data-id="s1"]').getAttribute('aria-current'), 'false');

    // The ball cycles on a click and saves that state alone.
    await page.click('[data-ball="s2"]');
    await page.waitForFunction(() => window.writes.some(([url, body]) => url === '/root/expert-agents/sessions/s2' && body.state === 'working'));
    assert.equal(await page.locator('[data-ball="s2"]').getAttribute('class'), 'ball working');
    assert.deepEqual(await page.evaluate(() => writes.filter(([url]) => url === '/root/expert-agents/sessions/s2').at(-1)), ['/root/expert-agents/sessions/s2', {state: 'working'}]);

    // Right-clicking the ball offers the six states; right-clicking a row offers Rename and Archive.
    await page.click('[data-ball="s1"]', {button: 'right'});
    const picker = await page.evaluate(() => ({items: dropdowns.at(-1).items, current: dropdowns.at(-1).current}));
    assert.deepEqual(picker, {items: ['Open', 'Working', 'Blocked', 'Waiting', 'Done', 'Cancelled'], current: 'waiting'});
    await page.click('[data-id="s1"]', {button: 'right'});
    assert.deepEqual(await page.evaluate(() => menus.at(-1)), ['Rename', 'Archive']);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a group folds its rows away, keeps the unread dot, and stays folded when the tab is opened again', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    // The loaded classes in their order, each header with its count; the group of everything else is not drawn here.
    assert.deepEqual(await page.evaluate(() => [...document.querySelectorAll('.xa-group')].map(node => [
      node.dataset.group, node.querySelector('.xa-gtitle').textContent, node.querySelector('.xa-gcount').textContent])),
      [['business-planner', 'Business planner', '2'], ['researcher', 'Researcher', '0']]);
    const header = page.locator('.xa-group[data-group="business-planner"]');
    await header.click();
    assert.equal(await header.getAttribute('aria-expanded'), 'false');
    assert.equal(await page.locator('.xa-row').count(), 0);
    // A folded group with something new in it keeps the row's own unread dot.
    assert.equal(await header.getAttribute('data-unread'), 'true');
    // The group's + starts a new chat with that group's class chosen, and does not fold the group.
    await page.click('.xa-group[data-group="researcher"] .xa-gnew');
    await page.waitForFunction(() => window.modals.length === 1);
    assert.equal(await page.evaluate(() => window.modals[0].title), 'New chat');
    assert.match(await page.evaluate(() => window.modals[0].body), /<option value="researcher" selected>Researcher<\/option>/);
    assert.equal(await page.locator('.xa-group[data-group="researcher"]').getAttribute('aria-expanded'), 'true');
    // Leaving the tab and coming back keeps the fold.
    await page.evaluate(() => { p.workspaceDispose(); expertAgentsMount(p); });
    await page.locator('.xa-group[data-group="business-planner"]').waitFor();
    assert.equal(await page.locator('.xa-group[data-group="business-planner"]').getAttribute('aria-expanded'), 'false');
    assert.equal(await page.locator('.xa-row').count(), 0);
    // Space on a focused header folds and unfolds it as a click does.
    await page.locator('.xa-group[data-group="business-planner"]').focus();
    await page.keyboard.press(' ');
    assert.equal(await page.locator('.xa-group[data-group="business-planner"]').getAttribute('aria-expanded'), 'true');
    assert.equal(await page.locator('.xa-row').count(), 2);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('the rows come back after one failed read, though nothing in them changed', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await page.locator('.xa-row').first().waitFor();
    await page.evaluate(async () => {
      const read = window.api;
      window.api = async () => { throw new Error('Could not read the sessions.'); };
      await p.expertAgentsState.poll();
      window.api = read;
    });
    assert.match(await page.locator('#xa-list').textContent(), /Could not read the sessions\./);
    await page.evaluate(() => p.expertAgentsState.poll());
    assert.equal(await page.locator('.xa-row').count(), 2);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('answers slower than the poll still reach the rows, and an older one never replaces a newer one', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await page.locator('.xa-row').first().waitFor();
    await page.evaluate(() => {
      window.answers = [];
      const read = window.api;
      window.api = async url => { const answer = await read(url); await new Promise(resolve => answers.push(resolve)); return answer; };
      window.call = value => { sessions[0].name = sessions[0].display_name = value; };
      window.polls = ['First', 'Second', 'Third'].map(value => { call(value); return p.expertAgentsState.poll(); });
    });
    await page.waitForFunction(() => answers.length === 3);
    const shown = index => page.evaluate(async index => { answers[index](); await polls[index]; return document.querySelector('.xa-row[data-id="s1"] .ntrttl').textContent; }, index);
    assert.equal(await shown(0), 'First');
    assert.equal(await shown(2), 'Third');
    assert.equal(await shown(1), 'Third');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a double-click renames in the row; a poll while typing keeps the text and Escape restores the name', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await page.locator('.xa-row[data-id="s1"]').dblclick();
    const field = page.locator('.xa-row[data-id="s1"] .xa-namein');
    await field.waitFor();
    await field.fill('Quarterly plan');
    // An answer with another session's change arrives while the name is being typed: the field keeps its text.
    await page.evaluate(() => { sessions[1].summary = 'Changed elsewhere'; p.expertAgentsState.polledAt = 0; expertAgentsTick(p); });
    await page.waitForFunction(() => document.querySelector('.xa-row[data-id="s2"] .xa-sum')?.textContent === 'Changed elsewhere');
    assert.equal(await page.locator('.xa-row[data-id="s1"] .xa-namein').inputValue(), 'Quarterly plan');
    // Escape puts the stored name back and sends nothing.
    await page.keyboard.press('Escape');
    await page.locator('.xa-row[data-id="s1"] .ntrttl').waitFor();
    assert.equal(await page.locator('.xa-row[data-id="s1"] .ntrttl').textContent(), 'Growth plan');
    assert.deepEqual(await page.evaluate(() => writes.filter(([url]) => url === '/root/expert-agents/sessions/s1')), []);
    // Enter saves the owner's name, in the row too.
    await page.locator('.xa-row[data-id="s1"]').dblclick();
    await page.locator('.xa-row[data-id="s1"] .xa-namein').fill('Quarterly plan');
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => window.writes.some(([url, body]) => url === '/root/expert-agents/sessions/s1' && body.name === 'Quarterly plan'));
    await page.locator('.xa-row[data-id="s1"] .ntrttl').waitFor();
    assert.equal(await page.locator('.xa-row[data-id="s1"] .ntrttl').textContent(), 'Quarterly plan');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a refused rename or New chat keeps the typed name and says why where it was asked', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await page.evaluate(() => {
      const write = window.post;
      window.refuse = true;
      window.post = async (url, body) => {
        if (!refuse) return url === '/root/expert-agents/sessions' ? {status: 'ok', data: {...sessions[1]}} : write(url, body);
        writes.push([url, body]);
        throw new Error('The service is not answering.');
      };
      // A dialog that draws its body and its last button, as the page's own does.
      window.modal = ({body, actions}) => {
        const el = document.createElement('div'); el.id = 'dialog';
        el.innerHTML = `<div>${body}</div><div class="mfoot"><button type="button" class="primary"></button></div>`;
        const button = el.querySelector('.primary'), action = actions.at(-1);
        button.textContent = action.label;
        button.onclick = () => action.onClick(() => el.remove(), el);
        document.body.append(el);
      };
    });
    await page.locator('.xa-row[data-id="s1"]').dblclick();
    await page.locator('.xa-row[data-id="s1"] .xa-namein').fill('Quarterly plan');
    await page.keyboard.press('Enter');
    await page.locator('#xa-note', {hasText: 'The service is not answering.'}).waitFor();
    assert.equal(await page.locator('.xa-row[data-id="s1"] .xa-namein').inputValue(), 'Quarterly plan');
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('#xa-note').isHidden(), true);

    await page.click('#xa-new');
    await page.locator('#dialog #xa-newin').fill('Budget');
    await page.click('#dialog .primary');
    await page.locator('#dialog .xa-error', {hasText: 'The service is not answering.'}).waitFor();
    assert.equal(await page.locator('#dialog #xa-newin').inputValue(), 'Budget');
    assert.equal(await page.locator('#dialog .primary').textContent(), 'Start');
    await page.evaluate(() => { window.refuse = false; });
    await page.click('#dialog .primary');
    await page.waitForFunction(() => !document.querySelector('#dialog') && document.querySelector('.xa-row.on')?.dataset.id === 's2');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a session that appears in the answer is drawn by the next poll, and a found one is dragged to a group', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    // A conversation Qorqbot found on disk: no class folder, so it is drawn in the group of everything else and may be
    // dragged. The answer changes; the next poll draws it without a reload.
    await page.evaluate(() => {
      sessions.push({id: 's3', class: null, group: null, name: '', display_name: 'A terminal chat', summary: '',
        title: '', state: 'open', unread: false, open: false, turn_running: false, origin: 'found', movable: true,
        folder: 'expert-agents', active_at: '2026-12-15T12:00:00.000Z', elsewhere: null});
      p.expertAgentsState.polledAt = 0;
      expertAgentsTick(p);
    });
    await page.locator('.xa-row[data-id="s3"]').waitFor();
    assert.equal(await page.locator('.xa-row[data-id="s3"] .ntrttl').textContent(), 'A terminal chat');
    assert.equal(await page.locator('.xa-group[data-group=""] .xa-gtitle').textContent(), 'Other');
    assert.equal(await page.locator('.xa-row[data-id="s3"]').getAttribute('draggable'), 'true');
    assert.equal(await page.locator('.xa-row[data-id="s1"]').getAttribute('draggable'), null,
      'a session Qorqbot created is not dragged');
    // Dropping it on another group's header saves that group and nothing else.
    await page.evaluate(() => {
      const source = document.querySelector('.xa-row[data-id="s3"]');
      const target = document.querySelector('.xa-group[data-group="researcher"]');
      const data = new DataTransfer();
      source.dispatchEvent(new DragEvent('dragstart', {bubbles: true, dataTransfer: data}));
      target.dispatchEvent(new DragEvent('dragover', {bubbles: true, cancelable: true, dataTransfer: data}));
      target.dispatchEvent(new DragEvent('drop', {bubbles: true, cancelable: true, dataTransfer: data}));
      source.dispatchEvent(new DragEvent('dragend', {bubbles: true, dataTransfer: data}));
    });
    await page.waitForFunction(() => window.writes.some(([url, body]) => url === '/root/expert-agents/sessions/s3' && body.group === 'researcher'));
    assert.deepEqual(await page.evaluate(() => writes.filter(([url]) => url === '/root/expert-agents/sessions/s3')),
      [['/root/expert-agents/sessions/s3', {group: 'researcher'}]]);
    // The row is drawn under the group it was dropped on, and the group of everything else is gone with its last row.
    await page.waitForFunction(() => document.querySelector('.xa-row[data-id="s3"]')?.previousElementSibling?.dataset.group === 'researcher');
    assert.equal(await page.locator('.xa-group[data-group=""]').count(), 0);
    // A row of a group is a target too: dropping on one moves the conversation into that row's group.
    await page.evaluate(() => {
      const source = document.querySelector('.xa-row[data-id="s3"]');
      const target = document.querySelector('.xa-row[data-id="s1"]');
      const data = new DataTransfer();
      source.dispatchEvent(new DragEvent('dragstart', {bubbles: true, dataTransfer: data}));
      target.dispatchEvent(new DragEvent('dragover', {bubbles: true, cancelable: true, dataTransfer: data}));
      target.dispatchEvent(new DragEvent('drop', {bubbles: true, cancelable: true, dataTransfer: data}));
      source.dispatchEvent(new DragEvent('dragend', {bubbles: true, dataTransfer: data}));
    });
    await page.waitForFunction(() => window.writes.filter(([url]) => url === '/root/expert-agents/sessions/s3').length === 2);
    await page.waitForFunction(() => document.querySelector('.xa-row[data-id="s3"]')?.previousElementSibling?.dataset.group === 'business-planner');
    assert.deepEqual(await page.evaluate(() => writes.filter(([url]) => url === '/root/expert-agents/sessions/s3').map(([, body]) => body)),
      [{group: 'researcher'}, {group: 'business-planner'}]);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('the work folder is the selected session’s, read with the Files route and shown in its viewer', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    assert.match(await page.locator('.xa-empty').textContent(), /Select a session/);

    await page.click('[data-id="s1"]');
    await page.locator('[data-file-row]').first().waitFor();
    assert.ok(await page.evaluate(() => reads.some(url => url.startsWith('/root/files/directory?')
      && new URLSearchParams(url.slice(url.indexOf('?') + 1)).get('path') === 'expert-agents/work/business-planner/s1')));
    assert.equal(await page.locator('[data-files-title]').textContent(), 'Growth plan');
    assert.deepEqual(await page.evaluate(() => [...document.querySelectorAll('[data-file-row]')].map(row => row.dataset.fileRow)),
      ['expert-agents/work/business-planner/s1/plan.md', 'expert-agents/work/business-planner/s1/notes']);

    // A folder opens inside the tree; a file is previewed beside it through the viewer page.
    await page.click('[data-file-toggle="expert-agents/work/business-planner/s1/notes"]');
    await page.locator('[data-file-row="expert-agents/work/business-planner/s1/notes/today.md"]').waitFor();
    await page.click('[data-file-select="expert-agents/work/business-planner/s1/plan.md"]');
    assert.equal(await page.locator('.agfiles-viewer').getAttribute('src'),
      '/files/view?path=expert-agents%2Fwork%2Fbusiness-planner%2Fs1%2Fplan.md#explorer');
    assert.equal(await page.locator('.agfiles-viewer').getAttribute('title'), 'Preview: plan.md');

    // Leaving the tab hands the left side back once, and stops the client's mark on the pane.
    await page.evaluate(() => { p.workspaceDispose(); });
    assert.equal(await page.evaluate(() => closeCalls), 1);
    assert.equal(await page.evaluate(() => document.querySelector('#agpad-body').classList.contains('xagents-host')), false);

    // Returning reopens the session that was open, and reads the list again at the poll cadence only.
    await page.evaluate(() => expertAgentsMount(p));
    await page.locator('.xa-row.on').waitFor();
    assert.equal(await page.locator('.xa-row.on').getAttribute('data-id'), 's1');
    assert.deepEqual(await page.evaluate(() => opened), ['s1', 's1']);
    const reads = () => page.evaluate(() => window.reads.filter(url => url === '/root/expert-agents/sessions').length);
    const before = await reads();
    await page.evaluate(() => expertAgentsTick(p));
    assert.equal(await reads(), before);
    await page.evaluate(() => { p.expertAgentsState.polledAt -= 3000; expertAgentsTick(p); });
    await page.waitForFunction(count => window.reads.filter(url => url === '/root/expert-agents/sessions').length === count + 1, before);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
// The sizes the existing views use, read from their own elements in the same page: the Journal's notes nav, the Files
// tab's head, tree and reader, and (in tests/expert-chat.test.js) the thread head.
const XA_BEFORE_PAIRS = {
  'the session’s name': ['.xa-row .ntrttl', '[data-ref="name"]'],
  'the “New chat” control': ['#xa-new', '[data-ref="new"]'],
  'its icon': ['#xa-new svg', '[data-ref="new"] svg'],
  'the footer count': ['#xa-foot', '[data-ref="foot"]'],
  'the reader’s empty state': ['.xa-empty h2', '[data-ref="h2"]'],
  'its text': ['.xa-empty p', '[data-ref="p"]'],
};
const XA_AFTER_PAIRS = {
  'the work folder head': ['.xa-files .agfiles-head strong', '[data-ref="strong"]'],
  'the session name in it': ['[data-files-title]', '[data-ref="span"]'],
  'a tree row': ['.xa-files .agfiles-row', '[data-ref="fname"]'],
  'the path line': ['.xa-files .agfiles-folder-path', '[data-ref="path"]'],
};
const XA_BOX_PAIRS = new Set(['the “New chat” control', 'its icon']);

test('every text in the tab keeps the size of the view it copies', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    const read = pairs => page.evaluate(pairs => {
      const font = selector => {
        const el = document.querySelector(selector);
        if (!el) throw new Error('Missing: ' + selector);
        const s = getComputedStyle(el);
        return {size: s.fontSize, weight: s.fontWeight, width: s.width, height: s.height};
      };
      return Object.fromEntries(Object.entries(pairs).map(([label, [ours, reference]]) =>
        [label, {ours: font(ours), reference: font(reference)}]));
    }, pairs);
    // The reader's empty state is what the pane shows before a session is chosen; the work folder follows a click.
    const before = await read(XA_BEFORE_PAIRS);
    await page.click('[data-id="s1"]');
    await page.locator('.xa-files .agfiles-row').first().waitFor();
    const after = await read(XA_AFTER_PAIRS);

    for (const [label, pair] of Object.entries({...before, ...after})) {
      assert.equal(pair.ours.size, pair.reference.size, `${label}: font size`);
      assert.equal(pair.ours.weight, pair.reference.weight, `${label}: font weight`);
      if (XA_BOX_PAIRS.has(label)) {
        assert.equal(pair.ours.width, pair.reference.width, `${label}: width`);
        assert.equal(pair.ours.height, pair.reference.height, `${label}: height`);
      }
    }
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('two dividers resize the three areas, within their minimums, and the widths survive a remount', {skip: !available}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const {page, errors} = await fixture(browser);
    await page.click('[data-id="s1"]');
    await page.locator('.xa-files .agfiles-row').first().waitFor();
    await page.locator('.xa-files .agfiles-split').waitFor();
    const box = selector => page.evaluate(selector => {
      const r = document.querySelector(selector).getBoundingClientRect();
      return {x: r.x, y: r.y, width: r.width, height: r.height, right: r.right};
    }, selector);
    const dragTo = async (selector, clientX) => {
      const handle = await box(selector), y = handle.y + handle.height / 2;
      await page.mouse.move(handle.x + handle.width / 2, y);
      await page.mouse.down();
      await page.mouse.move(clientX, y, {steps: 5});
      await page.mouse.up();
    };
    const widths = () => page.evaluate(() => ({
      nav: document.querySelector('.xagents .xa-nav').getBoundingClientRect().width,
      work: document.querySelector('.xagents .xa-work').getBoundingClientRect().width,
      tree: document.querySelector('.xa-files .agfiles-tree').getBoundingClientRect().width,
      reader: document.querySelector('.xa-files .agfiles-detail').getBoundingClientRect().width,
    }));
    const stored = key => page.evaluate(key => localStorage.getItem(key), key);

    // The session list's divider: dragging right widens the list and narrows the work folder.
    const nted = await box('.xagents .nted');
    const navBefore = (await widths()).nav;
    await dragTo('.xagents .xa-split', nted.x + 400);
    const navWide = (await widths()).nav;
    assert.ok(navWide > navBefore + 40, `nav ${navBefore} -> ${navWide}`);
    assert.ok(Math.abs(Number(await stored('qorqut.expertAgents.navWidth')) - navWide) < 1.5);

    // The work folder's divider: tree and reader, kept under this tab's own key.
    const layout = await box('.xa-files .agfiles-layout');
    const treeBefore = (await widths()).tree;
    await dragTo('.xa-files .agfiles-split', layout.x + layout.width - 60);
    const treeWide = (await widths()).tree;
    assert.ok(treeWide > treeBefore + 40, `tree ${treeBefore} -> ${treeWide}`);
    assert.ok(Math.abs(Number(await stored('qorqut.expertAgents.workWidth')) - treeWide) < 1.5);

    // The tree keeps the Explorer's minimums, and the reader never closes under its own.
    for (let pass = 0; pass < 3; pass++) await dragTo('.xa-files .agfiles-split', layout.x + 2);
    let shown = await widths();
    assert.ok(shown.tree >= 200 - .5, JSON.stringify(shown));
    assert.ok(shown.reader >= 320 - .5, JSON.stringify(shown));
    await dragTo('.xa-files .agfiles-split', layout.right - 2);
    shown = await widths();
    assert.ok(shown.reader >= 320 - .5, JSON.stringify(shown));
    assert.ok(shown.tree <= layout.width - 320 + .5, JSON.stringify(shown));

    // Past its end: the list keeps its minimum and the work folder keeps its own. Less room than both minimums
    // (a very narrow pane) is split by the same bounds; the pane here is wide enough for both.
    for (let pass = 0; pass < 3; pass++) await dragTo('.xagents .xa-split', nted.x + 2);
    shown = await widths();
    assert.ok(shown.nav >= 160 - .5, JSON.stringify(shown));
    assert.ok(shown.work >= 240 - .5, JSON.stringify(shown));
    await dragTo('.xagents .xa-split', nted.right - 2);
    shown = await widths();
    assert.ok(shown.nav <= nted.width - 240 + .5, JSON.stringify(shown));
    assert.ok(shown.work >= 240 - .5, JSON.stringify(shown));

    // Leaving the tab and coming back reopens the session with the widths it had.
    await dragTo('.xagents .xa-split', nted.x + 300);
    await page.waitForTimeout(50);
    const kept = await widths();
    await page.evaluate(() => { p.workspaceDispose(); expertAgentsMount(p); });
    await page.locator('.xa-files .agfiles-split').waitFor();
    // The list's width eases in (css/notes.css `transition: width .2s`); let it settle before measuring.
    await page.waitForTimeout(300);
    const again = await widths();
    assert.ok(Math.abs(again.nav - kept.nav) < 1.5, `nav ${kept.nav} -> ${again.nav}`);
    assert.ok(Math.abs(again.tree - kept.tree) < 1.5, `tree ${kept.tree} -> ${again.tree}`);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
