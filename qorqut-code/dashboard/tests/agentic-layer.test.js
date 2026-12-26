'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test, before, after} = require('node:test');
let chromium;
try { ({chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright')); } catch (_) {}
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const browserOnly = {skip: !available && 'Local Playwright Chromium is unavailable'};
const dashboard = path.resolve(__dirname, '..');
const skillPath = path.resolve(dashboard, '../../qorqut-agentic/examples/packages/email-composition/skills/compose/SKILL.md');
const filePath = 'plugins/demo/skills/compose/SKILL.md';
const secondPath = 'plugins/demo/notes.md';
const coreSource = fs.readFileSync(path.join(dashboard, 'js/core.js'), 'utf8');
const adapterSource = (() => {
  const start = coreSource.indexOf('const ETAG_CACHE_MAX'), end = coreSource.indexOf('// A read that fails', start);
  assert.ok(start >= 0 && end > start, 'the dashboard adapter is present');
  return coreSource.slice(start, end);
})();
let browser;
before(async () => { if (available) browser = await chromium.launch({headless: true, executablePath: executable}); });
after(async () => { await browser?.close(); });

async function fixture(t) {
  const page = await browser.newPage({viewport: {width: 900, height: 700}});
  t.after(() => page.close());
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.setContent('<div id="host"></div><div id="pane"><div id="agpad-body"></div></div>');
  for (const file of ['css/status-ball.css', 'css/notes.css', 'css/agentic-layer.css'])
    await page.addStyleTag({path: path.join(dashboard, file)});
  await page.addStyleTag({content: '#pane{width:390px;height:600px}#agpad-body{height:100%}'});
  await page.addScriptTag({content: `
    const T_VIEW_LABEL = {}, T_VIEW_ICON = {notes:'', tasks:''}, SVG_BRAIN = '';
    let _agpad = null;
    const $ = (selector, root = document) => root.querySelector(selector);
    const filePath = 'plugins/demo/skills/compose/SKILL.md';
    const secondPath = 'plugins/demo/notes.md';
    const rulePath = 'user-preferences/scoped/skills/plugin/demo/compose.md';
    window.fileContent = '---\\nname: compose\\n---\\n- bullet\\n';
    window.secondContent = 'Second file body';
    window.files = { 'roles/role/SKILL.md': {content:'---\\nname: compose\\n---\\nprotected', editable:false},
      [rulePath]: {content:'Owner rule', editable:true}, 'user-preferences/SKILL.md': {content:'All agents preferences', editable:true} };
    window.ruleStatus = 'applied'; window.ruleReason = null;
    window.requests = []; window.conflict = false; window.createConflict = false; window.allowDiscard = false; window.confirmations = [];
    window.deleteError = null; window.deleteResult = null; window.saveError = null;
    window.confirm = text => { window.confirmations.push(text); return window.allowDiscard; };
    window.holds = {};
    window.hold = key => { let release; const promise = new Promise(resolve => release = resolve); window.holds[key] = {promise, release}; };
    window.finishHold = (key, override) => { const held = window.holds[key]; delete window.holds[key]; held.release(override); };
    const answer = (status, body) => ({status, ok:status >= 200 && status < 300, headers:new Headers(), json:async () => structuredClone(body)});
    const ok = data => answer(200, {status:'ok', data});
    const refused = (status, code, message) => answer(status, {status:'error', error:{code, message}});
    window.fetch = async (url, options = {}) => {
      const method = (options.method || 'GET').toUpperCase();
      const body = options.body ? JSON.parse(options.body) : undefined;
      window.requests.push({url, method, body});
      const requested = url.includes('/root/agentic-layer/file?') ? new URL('https://test' + url).searchParams.get('path') : null;
      const key = method === 'GET' && requested ? 'get:' + requested
        : method === 'POST' && url.endsWith('/delete') ? 'delete'
        : method === 'POST' && url.endsWith('/create') ? 'create'
        : method === 'POST' && /\\/agentic-layer\\/file$/.test(url) ? 'save' : null;
      const held = key && window.holds[key];
      if (held) { const override = await held.promise; if (override) return answer(override.status, override.body); }
      if (url.endsWith('/tree')) return ok({areas: [
        {type:'folder', name:'roles', path:'roles', protected:true, children:[{type:'file',name:'README.md',path:'roles/role/README.md',editable:false}, {type:'file',name:'SKILL.md',path:'roles/role/SKILL.md',editable:false}]},
        {type:'folder', name:'plugins', path:'plugins', protected:false, children:[{type:'folder',name:'demo',path:'plugins/demo',children:[{type:'file',name:'notes.md',path:secondPath,editable:true}, {type:'folder',name:'skills',path:'plugins/demo/skills',children:[{type:'folder',name:'compose',path:'plugins/demo/skills/compose',children:[{type:'file',name:'SKILL.md',path:filePath,editable:true}]}]}]}]},
        {type:'folder', name:'user-preferences', path:'user-preferences', children:[]}
      ]});
      if (method === 'GET' && requested) {
        if (requested === filePath) return ok({path:requested, content:window.fileContent, sha256:'old', text:true, editable:true, extension:'demo'});
        if (requested === secondPath) return ok({path:requested, content:window.secondContent, sha256:'bsha', text:true, editable:true, extension:null});
        const found = window.files[requested] || {content:'protected text', editable:false};
        return ok({path:requested, content:found.content, sha256:found.sha256 || 'protected', text:true, editable:found.editable, extension:null});
      }
      if (url.endsWith('/preferences_list')) return ok({skills:[{name:'compose',key:'plugin/demo/compose',has_preferences:!!window.files[rulePath]}, {name:'calendar',key:'role/demo/calendar',has_preferences:false}],
        preferences:window.files[rulePath] ? [{path:rulePath,key:'plugin/demo/compose',status:window.ruleStatus,reason:window.ruleReason}] : []});
      if (url.endsWith('/create')) {
        if (window.createConflict) return refused(409, 'revision_conflict', 'A file already exists at this path');
        window.files[body.path] = {content:body.content, editable:true, sha256:'new'}; return ok({sha256:'new'});
      }
      if (url.endsWith('/delete')) {
        if (window.deleteError) return refused(window.deleteError.status, window.deleteError.code, window.deleteError.message);
        if (window.deleteResult) return ok(window.deleteResult);
        delete window.files[body.path]; return ok({deleted:true});
      }
      if (window.conflict) return refused(409, 'revision_conflict', 'This file has uncommitted changes in the layer');
      if (window.saveError) return refused(window.saveError.status, window.saveError.code, window.saveError.message);
      if (body.path === filePath) window.fileContent = body.content;
      else window.files[body.path] = {content:body.content, editable:true, sha256:'new'};
      return ok({sha256:'new'});
    };
  `});
  await page.addScriptTag({content: adapterSource});
  for (const file of ['js/feedback.js', 'js/status-ball.js', 'js/lines-editor.js', 'js/agentic-layer.js', 'js/agent-workspace.js'])
    await page.addScriptTag({path: path.join(dashboard, file)});
  return page;
}

test('plain mode round trips a real skill and keeps journal task behavior', browserOnly, async t => {
  const page = await fixture(t);
  const source = fs.readFileSync(skillPath, 'utf8') + '\n- bullet\n  indentation\n```yaml\nkey: value\n```\n⸻\nzero\u200bwidth\u2028text';
  await page.evaluate(text => {
    window.model = {lines:text.split('\n'), statuses:{}};
    window.savedText = null;
    window.editor = ntLinesEditor({host:document.querySelector('#host'), state:window.model, plain:true,
      save:() => window.savedText = window.model.lines.join('\n')});
  }, source);
  assert.equal(await page.evaluate(() => model.lines.join('\n')), source);
  assert.equal(await page.locator('#host .ntball, #host .ntrule, #host .ntgutter').count(), 0);
  await page.evaluate(() => editor.focusLine(0, 0));
  await page.keyboard.press('Control+s');
  assert.equal(await page.evaluate(() => savedText), source);
  await page.keyboard.type('-');
  assert.equal(await page.evaluate(() => model.lines[0].startsWith('-')), true);
  assert.equal(await page.locator('#host .nttask').count(), 0);
  await page.keyboard.press('Shift+Enter');
  assert.equal(await page.evaluate(() => model.lines.slice(0, 2).join('\n').startsWith('-\n')), true);
  await page.keyboard.press('Control+z'); await page.keyboard.press('Control+z');
  assert.equal(await page.evaluate(() => model.lines.join('\n')), source);
  await page.evaluate(() => {
    editor.destroy();
    window.journal = {lines:['- task', '⸻'], statuses:{}};
    window.editor = ntLinesEditor({host:document.querySelector('#host'), state:window.journal});
  });
  assert.equal(await page.locator('#host .ntball').count(), 1);
  assert.equal(await page.locator('#host .ntrule').count(), 1);
});

test('Ordubashy mounts the tree, guards drafts, offers conflict reload and locks protected files on a narrow pane', browserOnly, async t => {
  const page = await fixture(t);
  const mounted = await page.evaluate(() => {
    _agpad = {el:document.querySelector('#pane'), workspaceScope:'global', workspaceRole:'ordubashy', view:'agentic_layer'};
    return {views:agentWorkspaceViews('global', 'ordubashy'), label:T_VIEW_LABEL.agentic_layer,
      other:agentWorkspaceViews('global', 'global-worker'), mounted:agentWorkspaceMount(_agpad, 'agentic_layer')};
  });
  assert.equal(mounted.label, 'Agentic layer');
  assert.ok(mounted.views.includes('agentic_layer'));
  assert.ok(!mounted.other.includes('agentic_layer'));
  assert.equal(mounted.mounted, true);
  for (const name of ['plugins', 'demo', 'skills', 'compose'])
    await page.locator('summary').filter({hasText:name}).click();
  await page.getByRole('button', {name:'SKILL.md'}).click();
  assert.equal(await page.getByText("Comes from extension demo. Its next update replaces this text; the old text stays in the layer's history.").count(), 1);
  assert.equal(await page.locator('.agentic-layer-tree').isVisible(), false);
  const save = page.getByRole('button', {name:'Save', exact:true});
  assert.equal(await save.isDisabled(), true);
  await page.locator('.agentic-layer-surface .ntdoc').click();
  await page.keyboard.type('new');
  assert.equal(await save.isEnabled(), true);
  assert.match(await page.locator('[data-file-name]').innerText(), /unsaved/);
  assert.equal(await page.evaluate(() => _agpad.agenticLayerMount.canLeave()), false);
  await page.evaluate(() => { window.conflict = true; window.fileContent = 'changed elsewhere'; });
  const draft = await page.locator('.agentic-layer-surface .ntdoc').innerText();
  await save.click();
  assert.match(await page.locator('.agentic-layer-message').innerText(), /This file changed since you opened it/);
  assert.equal(await page.locator('.agentic-layer-surface .ntdoc').innerText(), draft);
  await page.getByRole('button', {name:'Reload', exact:true}).click();
  await page.getByText('changed elsewhere').waitFor();
  assert.equal(await save.isDisabled(), true);
  await page.getByRole('button', {name:'← Files'}).click();
  await page.locator('summary').filter({hasText:'roles'}).click();
  await page.getByRole('button', {name:/README.md/}).click();
  assert.equal(await page.locator('.agentic-layer-surface .ntdoc').getAttribute('contenteditable'), 'false');
  assert.equal(await page.getByRole('button', {name:'Save', exact:true}).count(), 0);
});

async function mountLayer(page) {
  await page.evaluate(() => {
    _agpad = {el:document.querySelector('#pane'), workspaceScope:'global', workspaceRole:'ordubashy', view:'agentic_layer'};
    agentWorkspaceMount(_agpad, 'agentic_layer');
  });
  await page.getByRole('button', {name:'Preferences for a skill'}).waitFor();
}

test('new files create on save, preserve drafts on conflict and reload the existing file', browserOnly, async t => {
  const page = await fixture(t); await mountLayer(page);
  await page.locator('summary').filter({hasText:'roles'}).click();
  assert.equal(await page.locator('details[data-path="roles"] .agentic-layer-tree-action').count(), 0);
  await page.locator('summary').filter({hasText:'plugins'}).click();
  assert.equal(await page.locator('details[data-path="plugins"] > .agentic-layer-children > button').count(), 0);
  await page.locator('summary').filter({hasText:'demo'}).click();
  await page.locator('summary').filter({hasText:'skills'}).click();
  assert.equal(await page.locator('details[data-path="plugins/demo/skills"] > .agentic-layer-children > .agentic-layer-tree-action').count(), 1);
  await page.locator('details[data-path="plugins/demo"] > .agentic-layer-children > .agentic-layer-tree-action').click();
  await page.getByLabel('File name').fill('new.md');
  await page.getByRole('button', {name:'Open', exact:true}).click();
  assert.equal(await page.getByRole('button', {name:'Save', exact:true}).isDisabled(), true);
  await page.locator('.agentic-layer-surface .ntdoc').click(); await page.keyboard.type('draft');
  await page.evaluate(() => { window.createConflict = true; window.files['plugins/demo/new.md'] = {content:'other copy', editable:true}; });
  await page.getByRole('button', {name:'Save', exact:true}).click();
  assert.match(await page.locator('.agentic-layer-message').innerText(), /already exists/);
  assert.equal(await page.locator('.agentic-layer-surface .ntdoc').innerText(), 'draft');
  assert.deepEqual(await page.evaluate(() => requests.find(r => r.url.endsWith('/create')).body), {path:'plugins/demo/new.md', content:'draft'});
  await page.getByRole('button', {name:'Reload', exact:true}).click();
  await page.getByText('other copy').waitFor();
  await page.getByRole('button', {name:'← Files'}).click();
  await page.locator('details[data-path="plugins/demo"] > .agentic-layer-children > .agentic-layer-tree-action').click();
  await page.getByLabel('File name').fill('fresh.md'); await page.getByRole('button', {name:'Open', exact:true}).click();
  await page.locator('.agentic-layer-surface .ntdoc').click(); await page.keyboard.type('fresh');
  await page.evaluate(() => window.createConflict = false);
  await page.getByRole('button', {name:'Save', exact:true}).click();
  await page.getByRole('button', {name:'Delete', exact:true}).waitFor();
  assert.deepEqual(await page.evaluate(() => requests.filter(r => r.url.endsWith('/create')).at(-1).body), {path:'plugins/demo/fresh.md', content:'fresh'});
  await page.getByRole('button', {name:'← Files'}).click();
  await page.locator('summary').filter({hasText:'user-preferences'}).click();
  await page.locator('details[data-path="user-preferences"] > .agentic-layer-children > button').click();
  await page.getByLabel('File name').fill('pref.md'); await page.getByRole('button', {name:'Open', exact:true}).click();
  assert.equal(await page.locator('[data-file-name]').innerText(), 'user-preferences/pref.md');
});

test('delete confirms and sends the current revision, then clears the pane', browserOnly, async t => {
  const page = await fixture(t); await mountLayer(page);
  for (const name of ['plugins', 'demo', 'skills', 'compose']) await page.locator('summary').filter({hasText:name}).click();
  await page.getByRole('button', {name:'SKILL.md'}).click();
  await page.getByRole('button', {name:'Delete'}).click();
  assert.equal(await page.evaluate(() => requests.filter(r => r.url.endsWith('/delete')).length), 0);
  await page.evaluate(() => window.allowDiscard = true);
  await page.getByRole('button', {name:'Delete'}).click();
  await page.locator('.agentic-layer-empty').waitFor({state:'attached'});
  assert.deepEqual(await page.evaluate(() => requests.find(r => r.url.endsWith('/delete')).body), {path:'plugins/demo/skills/compose/SKILL.md', expected_sha256:'old'});
  assert.match(await page.evaluate(() => confirmations.at(-1)), /Delete plugins\/demo/);
});

test('failed deletes keep the draft, path and old revision, and only a deleted reply clears the pane', browserOnly, async t => {
  const page = await fixture(t); await mountLayer(page);
  for (const name of ['plugins', 'demo', 'skills', 'compose']) await page.locator('summary').filter({hasText:name}).click();
  await page.getByRole('button', {name:'SKILL.md'}).click();
  await page.locator('.agentic-layer-surface .ntdoc').click(); await page.keyboard.type('draft');
  const draft = await page.locator('.agentic-layer-surface .ntdoc').innerText();
  await page.evaluate(() => { window.allowDiscard = true; window.deleteError = {status:409, code:'revision_conflict', message:'This file has uncommitted changes in the layer'}; });
  await page.getByRole('button', {name:'Delete'}).click();
  await page.locator('.agentic-layer-message').getByText('This file changed since you opened it.').waitFor();
  assert.equal(await page.locator('[data-file-name]').innerText(), 'plugins/demo/skills/compose/SKILL.md • unsaved');
  assert.equal(await page.locator('.agentic-layer-surface .ntdoc').innerText(), draft);
  assert.equal(await page.getByRole('button', {name:'Delete'}).count(), 1);
  assert.equal(await page.getByRole('button', {name:'Reload', exact:true}).count(), 1);
  await page.getByRole('button', {name:'Delete'}).click();
  assert.equal(await page.locator('.agentic-layer-surface .ntdoc').innerText(), draft);
  assert.deepEqual(await page.evaluate(() => requests.filter(r => r.url.endsWith('/delete')).at(-1).body), {path:'plugins/demo/skills/compose/SKILL.md', expected_sha256:'old'});
  await page.evaluate(() => { window.deleteError = {status:500, code:'internal_error', message:'The file could not be committed; nothing was changed'}; });
  await page.getByRole('button', {name:'Delete'}).click();
  await page.locator('.agentic-layer-message').getByText('The file could not be committed; nothing was changed').waitFor();
  assert.equal(await page.locator('.agentic-layer-surface .ntdoc').innerText(), draft);
  assert.equal(await page.locator('.agentic-layer-surface .ntdoc').getAttribute('contenteditable'), 'plaintext-only');
  assert.equal(await page.evaluate(() => window.fileContent), '---\nname: compose\n---\n- bullet\n');
  await page.evaluate(() => { window.deleteError = null; window.deleteResult = {deleted:false}; });
  await page.getByRole('button', {name:'Delete'}).click();
  await page.locator('.agentic-layer-message').getByText('The file was not deleted.').waitFor();
  assert.equal(await page.locator('.agentic-layer-surface .ntdoc').innerText(), draft);
  await page.evaluate(() => { window.deleteResult = null; });
  await page.getByRole('button', {name:'Delete'}).click();
  await page.locator('.agentic-layer-empty').waitFor({state:'attached'});
});

test('an open that lands during a write neither repaints nor replaces the action message', browserOnly, async t => {
  const page = await fixture(t); await mountLayer(page);
  await page.addStyleTag({content: '#pane{width:900px}'});
  for (const name of ['plugins', 'demo', 'skills', 'compose']) await page.locator('summary').filter({hasText:name}).click();
  await page.getByRole('button', {name:'notes.md'}).click();
  await page.getByText('Second file body').waitFor();
  await page.getByRole('button', {name:'SKILL.md'}).click();
  await page.evaluate(() => { window.allowDiscard = true; window.confirm = () => true; window.hold('get:' + secondPath); });
  await page.getByRole('button', {name:'notes.md'}).click();
  await page.waitForFunction(() => !!(window.holds['get:' + secondPath]));
  await page.evaluate(() => window.hold('delete'));
  await page.getByRole('button', {name:'Delete'}).click();
  await page.waitForFunction(() => !!(window.holds.delete));
  await page.evaluate(() => window.finishHold('get:' + secondPath));
  await page.waitForTimeout(50);
  assert.match(await page.locator('[data-file-name]').innerText(), /^plugins\/demo\/skills\/compose\/SKILL\.md/);
  assert.equal(await page.locator('.agentic-layer-message').innerText(), '');
  await page.evaluate(() => window.finishHold('delete'));
  await page.locator('.agentic-layer-empty').waitFor({state:'attached'});
  await page.getByRole('button', {name:'notes.md'}).click();
  await page.getByText('Second file body').waitFor();
  await page.locator('.agentic-layer-surface .ntdoc').click(); await page.keyboard.type('typed');
  assert.match(await page.locator('[data-file-name]').innerText(), /notes\.md.*unsaved/);
});

test('a failed write keeps an editable file after the stale open is discarded', browserOnly, async t => {
  const page = await fixture(t); await mountLayer(page);
  await page.addStyleTag({content: '#pane{width:900px}'});
  for (const name of ['plugins', 'demo', 'skills', 'compose']) await page.locator('summary').filter({hasText:name}).click();
  await page.getByRole('button', {name:'notes.md'}).click();
  await page.getByText('Second file body').waitFor();
  await page.getByRole('button', {name:'SKILL.md'}).click();
  await page.locator('.agentic-layer-surface .ntdoc').click(); await page.keyboard.type('draft');
  const draft = await page.locator('.agentic-layer-surface .ntdoc').innerText();
  await page.evaluate(() => {
    window.confirm = () => true; window.hold('get:' + secondPath);
    window.saveError = {status:500, code:'internal_error', message:'The file could not be committed; nothing was changed'};
  });
  await page.getByRole('button', {name:'notes.md'}).click();
  await page.waitForFunction(() => !!(window.holds['get:' + secondPath]));
  await page.evaluate(() => window.hold('save'));
  await page.getByRole('button', {name:'Save', exact:true}).click();
  await page.waitForFunction(() => !!(window.holds.save));
  await page.evaluate(() => window.finishHold('get:' + secondPath, {status:500, body:{status:'error', error:{code:'internal_error', message:'Load failed'}}}));
  await page.waitForTimeout(50);
  assert.equal(await page.locator('.agentic-layer-surface .ntdoc').innerText(), draft);
  assert.equal(await page.locator('.agentic-layer-message').innerText(), '');
  await page.evaluate(() => window.finishHold('save'));
  await page.locator('.agentic-layer-message').getByText('The file could not be committed; nothing was changed').waitFor();
  assert.doesNotMatch(await page.locator('.agentic-layer-message').innerText(), /Load failed/);
  assert.equal(await page.locator('.agentic-layer-surface .ntdoc').innerText(), draft);
  assert.equal(await page.locator('.agentic-layer-surface .ntdoc').getAttribute('contenteditable'), 'plaintext-only');
  await page.locator('.agentic-layer-surface .ntdoc').click(); await page.keyboard.type(' more');
  assert.match(await page.locator('[data-file-name]').innerText(), /unsaved/);
  await page.getByRole('button', {name:'notes.md'}).click();
  await page.getByText('Second file body').waitFor();
  await page.locator('.agentic-layer-surface .ntdoc').click(); await page.keyboard.type('typed');
  assert.match(await page.locator('[data-file-name]').innerText(), /notes\.md.*unsaved/);
});

test('skill picker, protected skill link and rule status follow the rule catalogue', browserOnly, async t => {
  const page = await fixture(t); await mountLayer(page);
  await page.getByRole('button', {name:'Preferences for a skill'}).click();
  await page.getByLabel('Search skills').fill('calendar');
  await page.getByRole('button', {name:'calendar · role/demo/calendar'}).click();
  assert.equal(await page.locator('[data-file-name]').innerText(), 'user-preferences/scoped/skills/role/demo/calendar.md');
  await page.locator('.agentic-layer-surface .ntdoc').click(); await page.keyboard.type('draft');
  await page.getByRole('button', {name:'← Files'}).click();
  await page.locator('summary').filter({hasText:'roles'}).click();
  await page.getByRole('button', {name:'SKILL.md', exact:true}).click();
  assert.match(await page.locator('[data-file-name]').innerText(), /calendar.md.*unsaved/);
  await page.evaluate(() => { window.allowDiscard = true; window.ruleStatus = 'invalid'; window.ruleReason = 'Bad rule'; });
  await page.getByRole('button', {name:'SKILL.md', exact:true}).click();
  await page.getByRole('button', {name:'Preferences', exact:true}).click();
  assert.equal(await page.locator('[data-file-name]').innerText(), 'user-preferences/scoped/skills/plugin/demo/compose.md');
  assert.equal(await page.locator('[data-rule-status]').innerText(), 'Status: applied');
  await page.locator('.agentic-layer-surface .ntdoc').click(); await page.keyboard.type('x');
  await page.getByRole('button', {name:'Save', exact:true}).click();
  await page.getByText('Status: invalid — Bad rule').waitFor();
  await page.getByRole('button', {name:'Delete'}).click();
  await page.locator('.agentic-layer-empty').waitFor({state:'attached'});
  await page.getByRole('button', {name:'Preferences for a skill'}).click();
  await page.getByRole('button', {name:'compose · plugin/demo/compose', exact:true}).waitFor();
});

test('preferences shortcuts open the global file and skill picker at desktop and phone widths', browserOnly, async t => {
  for (const width of [1200, 390]) {
    const page = await fixture(t);
    for (const css of ['app.css', 'css/theme-light.css']) await page.addStyleTag({path:path.join(dashboard, css)});
    await page.setViewportSize({width, height:800});
    await page.evaluate(width => { const pane = document.querySelector('#pane'); pane.style.width = width === 390 ? '100%' : '900px'; }, width);
    await mountLayer(page);
    await page.getByRole('button', {name:'Preferences for all agents'}).click();
    assert.equal(await page.locator('[data-file-name]').innerText(), 'user-preferences/SKILL.md');
    if (width === 390) await page.getByRole('button', {name:'← Files'}).click();
    await page.getByRole('button', {name:'Preferences for a skill'}).click();
    await page.getByRole('button', {name:'compose · plugin/demo/compose · has preferences'}).waitFor();
    if (process.env.PREFERENCES_SHOTS) await page.screenshot({path:path.join(process.env.PREFERENCES_SHOTS, `agentic-layer-${width}.png`)});
  }
});
