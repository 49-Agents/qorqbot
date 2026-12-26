// Unsaved environment variables are never lost by leaving Settings: every way out asks, and the answer decides.
// node --test tests/settings-leave.test.js
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../js/settings.js'), 'utf8');
const between = (from, to) => source.slice(source.indexOf(from), source.indexOf(to));

// The saving and leaving parts of the real script. `asked` holds the open questions; `answer(label)` presses one of their buttons.
function page(rows, {refuse = false} = {}) {
  const state = {asked: [], posts: [], refuse};
  const context = {
    ENV_KEY_JS: /^[A-Za-z_][A-Za-z0-9_]*$/, envCurrent: p => p.pane.isConnected, envError: (p, text) => { state.error = text; }, paintEnv() {}, say() {},
    settingsShowSection: id => { state.section = id; }, ls: (key, value) => { state.saved = [key, value]; },
    location: {hash: '#/global/tables'}, history: {replaceState: (a, b, hash) => { state.address = hash; }},
    window: {addEventListener() {}}, modal: options => { state.asked.push(options); },
    post: async (url, body) => { state.posts.push(structuredClone(body)); if (state.refuse) throw new Error('The disk is full.'); return {pairs: body.pairs, inherited: []}; },
  };
  vm.createContext(context);
  vm.runInContext(`let envView = null;\n${between('// Resolves true when the rows are saved.', "window.addEventListener('beforeunload'")}
    this.open = p => { envView = p; }; this.leave = settingsCanLeave;`, context);
  const p = {pane: {isConnected: true}, global: true, url: '/root/env', rows, inherited: [], loaded: true, dirty: true, saving: false};
  context.open(p);
  const answer = label => {
    const question = state.asked.at(-1);
    question.actions.find(action => action.label === label).onClick(() => question.onClose());
  };
  return {p, state, leave: context.leave, answer};
}

test('nothing unsaved: leaving asks nothing', async () => {
  const {p, state, leave} = page([]);
  p.dirty = false;
  assert.equal(await leave(), true);
  assert.equal(state.asked.length, 0);
});

test('Stay and closing the question keep the page, the typed values and its address', async () => {
  for (const close of [ui => ui.answer('Stay'), ui => ui.state.asked[0].onClose()]) {
    const ui = page([{key: 'API_KEY', value: 'typed'}]), left = ui.leave();
    close(ui);
    assert.equal(await left, false);
    assert.deepEqual([ui.p.dirty, ui.p.rows[0].value, ui.state.posts.length], [true, 'typed', 0]);
    assert.deepEqual([ui.state.address, ui.state.section], ['#/global/settings', 'environment']);
  }
});

test('Save saves once and then leaves; two ways out at the same moment share one question', async () => {
  const ui = page([{key: ' API_KEY ', value: 'typed'}]), first = ui.leave(), second = ui.leave();
  assert.equal(ui.state.asked.length, 1);
  ui.answer('Save');
  assert.deepEqual([await first, await second], [true, true]);
  assert.deepEqual(ui.state.posts, [{pairs: [{key: 'API_KEY', value: 'typed'}]}]);
  assert.equal(ui.p.dirty, false);
});

test('a save that fails or a value without a name keeps the page, with what was typed', async () => {
  const refused = page([{key: 'API_KEY', value: 'typed'}], {refuse: true}), left = refused.leave();
  refused.answer('Save');
  assert.equal(await left, false);
  assert.deepEqual([refused.state.error, refused.p.dirty, refused.p.rows[0].value], ['The disk is full.', true, 'typed']);
  const nameless = page([{key: '', value: 'typed'}]), stays = nameless.leave();
  nameless.answer('Save');
  assert.equal(await stays, false);
  assert.deepEqual([nameless.state.posts.length, nameless.p.rows[0].value], [0, 'typed']);
});

test('Discard leaves without saving', async () => {
  const ui = page([{key: 'API_KEY', value: 'typed'}]), left = ui.leave();
  ui.answer('Discard');
  assert.equal(await left, true);
  assert.equal(ui.state.posts.length, 0);
});

test('every way out of the workspace page asks Settings first', () => {
  const workspace = fs.readFileSync(path.join(__dirname, '../js/agent-workspace.js'), 'utf8');
  const start = workspace.indexOf('async function agentWorkspaceCanLeave');
  assert.ok(start > 0);
  assert.match(workspace.slice(start, start + 400), /!await settingsCanLeave\(\)\) return false;/);
});
