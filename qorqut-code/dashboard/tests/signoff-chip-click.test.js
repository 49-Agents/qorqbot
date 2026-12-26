'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Browser checks are optional. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const browserTest = (name, fn) => test(name, {skip: (!chromium || !fs.existsSync(executable)) && 'Local Playwright Chromium is unavailable'}, fn);
const source = fs.readFileSync(path.join(__dirname, '..', 'js', 'attention-queue.js'), 'utf8');
const helper = source.slice(source.indexOf('  const CHIP_KEYS='), source.indexOf('  function paintSignoffs(){'));

const chip = (key, unread) => `<button type="button" data-signoff-key="${key}" data-unread="${unread}" style="width:40px;height:40px"><svg width="18" height="18"><path d="M1 1h10"/></svg></button>`;

browserTest('a Signoff chip keeps its click when the row repaints between press and release', async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await browser.newPage();
    await page.setContent('<div id="row" style="display:flex;gap:8px"></div>');
    await page.addScriptTag({content: helper + ';window.patchChips=patchChips;'});
    for (const before of ['', '<button type="button" data-reminder-key="R1" style="width:40px;height:40px">r</button>']) {
      await page.evaluate(html => {
        const host = document.getElementById('row'); host.innerHTML = html; window.clicked = [];
        host.onclick = event => window.clicked.push(event.target.closest('[data-signoff-key]')?.dataset.signoffKey || 'row');
      }, chip('A', true) + chip('B', false));
      const pressed = await page.locator('[data-signoff-key="B"]').boundingBox();
      await page.mouse.move(pressed.x + 20, pressed.y + 20); await page.mouse.down();
      // The reply refresh after opening A clears its dot (and a due reminder may appear in front) while B is held down.
      await page.evaluate(html => patchChips(document.getElementById('row'), html), before + chip('A', false) + chip('B', false));
      const released = await page.locator('[data-signoff-key="B"]').boundingBox();
      await page.mouse.move(released.x + 20, released.y + 20); await page.mouse.up();
      assert.deepEqual(await page.evaluate(() => window.clicked), ['B']);
      assert.equal(await page.getAttribute('[data-signoff-key="A"]', 'data-unread'), 'false');
      assert.equal(await page.evaluate(() => document.getElementById('row').children.length), before ? 3 : 2);
    }
  } finally { await browser.close(); }
});

// The page of the Signoff speed tests with the real agent pane and Focus shell in place of its stand-in: only what the pane needs from
// other files is a stub. `lateTypes.release()` lets the answer that adds a tab to the pane arrive.
const {browserTest: paneTest, open} = require('./signoff-speed-harness');
async function paneWithLateTab(page) {
  await page.evaluate(() => {
    queueDispose(); currentSession = null;
    document.querySelector('.agpad').outerHTML = '<div class="agsplit"><aside id="agpad" class="agpad" style="height:600px"></aside></div>';
    Object.assign(window, {matchMedia: () => ({matches: true}), testingModeEnabled: () => false, recordWorkspaceMount: () => ({isOpen: () => false, alive: () => true, dispose() {}}),
      T_VIEW_LABEL: {focus: 'Focus', work: 'Work'}, moveTInd() {}, tEmptyHtml: () => '', refreshTasks: async () => {}, agbrowserSurfaces: async p => ({agentId: p.agentId, browsers: [], desktop: null}),
      tHead: ({view, views, bodyId}) => `<div class="thead">${views.map(v => `<button type="button" class="ttab${v === view ? ' on' : ''}" data-v="${v}">${v}</button>`).join('')}</div><div class="tbody" id="${bodyId}"></div>`,
      tWireHead: (p, from, onTab) => p.querySelectorAll('.ttab').forEach(tab => { tab.onclick = () => onTab(tab.dataset.v); })});
    state.scope = 'global'; state.globalTab = 'agents';
    const send = window.fetch;
    window.fetch = async (url, init) => {
      if (String(url) !== '/api/root/operations/workspace_types') return send(url, init);
      await new Promise(resolve => { window.lateTypes = {release: resolve}; });
      return new Response(JSON.stringify({status: 'ok', data: {types: [...WORKSPACE_SEED, {key: 'ext_example', display_name: 'Example', supported_roles: ['ordubashy'], renderer: 'record_lists', lists: []}]}}),
        {status: 200, headers: {'content-type': 'application/json'}});
    };
  });
  for (const file of ['agentpane.js', 'agent-focus-surfaces.js', 'agent-focus.js']) await page.addScriptTag({path: path.join(__dirname, '..', 'js', file)});
  await page.evaluate(() => agpadMount('Ordubashy', document.getElementById('agpad'), {agentId: 'a1', workspaceScope: 'global', workspaceRole: 'ordubashy', isCurrent: () => true}));
  await page.waitForFunction(() => window.lateTypes);
}

paneTest('one click on an icon ends in the open card or list when the pane gets another tab while the page still loads', async () => {
  const {page, errors, close} = await open(rig => {
    rig.add(rig.make.approval('s1')); rig.add(rig.make.approval('s2')); rig.add(rig.make.questionnaire('q1')); rig.add(rig.make.questionnaire('q2'));
  });
  try {
    for (const [icon, title, shown] of [['[data-signoff-key="s1"]', 'Change s1', '.sg-detail-footer [data-sg="approve"]:not([disabled])'], ['[data-signoff-group="question"]', 'Questions · 2', '.focus-queue-row']]) {
      await page.reload();
      await paneWithLateTab(page);
      await page.click(icon);
      await page.waitForSelector(shown);
      await page.evaluate(() => lateTypes.release());
      await page.waitForFunction(() => _agpad.views.includes('ext_example'));
      await page.waitForTimeout(200);
      assert.equal(await page.locator('.agfocus-surface').isVisible(), true, `${title} stays open`);
      assert.equal(await page.locator('.agfocus-surface-title').textContent(), title);
      assert.equal(await page.locator(shown).first().isVisible(), true);
      assert.equal(await page.locator(icon).getAttribute('aria-current'), 'true');
      assert.equal(await page.locator('.agfocus-expansion-content').count(), 1, 'opened once');
      // The new tab is there and the tab row still works: Focus closes the card, as before.
      assert.equal(await page.locator('.ttab[data-v="ext_example"]').count(), 1);
      await page.click('.ttab[data-v="focus"]');
      await page.waitForSelector('.agfocus-surface', {state: 'hidden'});
    }
    assert.deepEqual(errors, []);
  } finally { await close(); }
});
