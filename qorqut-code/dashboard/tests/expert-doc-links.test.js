'use strict';
// A file an Expert links in its reply ([name](</absolute/path>)) is a viewer link, and opens in that session's work-folder pane.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const read = file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8');
const FOLDER = '/srv/qorqbot/operations/expert-agents/work/business-planner/ab3cd7';
const viewer = absolute => `/files/view?path=${encodeURIComponent(absolute)}`;

test('a file in an Expert work folder is a viewer link; other operations paths still are not', () => {
  const context = vm.createContext({URL, URLSearchParams, document: {addEventListener() {}}});
  vm.runInContext(read('js/safe-links.js'), context);
  const page = `${FOLDER}/client-one/client-one-page.html`;
  assert.equal(context.safeLinkUrl(`<${page}>`), viewer(page));
  assert.equal(context.safeLinkUrl(page), viewer(page));
  assert.equal(context.safeLinkUrl('</srv/qorqbot/operations/expert-agents/loaded-classes/x/class.yaml>'), null);
  assert.equal(context.safeLinkUrl(`<${FOLDER}/../../../../config/owner-token>`), null);
});

test('a link to the selected session\'s folder opens in its pane; anything else is left to the chat', () => {
  const shown = [];
  const context = vm.createContext({URL, URLSearchParams, location: {origin: 'https://qorqut.test'}, window: {},
    T_VIEW_LABEL: {}, T_VIEW_ICON: {}, AICONS: {zap: ''}, aicon: () => '', T_ORDER: [], T_STATES: [], T_LABEL: {}});
  vm.runInContext(read('js/expert-agents.js'), context);
  vm.runInContext(`xaScreen = {dead: false, files: {root: 'expert-agents/work/business-planner/ab3cd7', show: path => shown.push(path)}}`,
    Object.assign(context, {shown}));
  assert.equal(context.window.expertAgentsShowFile, context.expertAgentsShowFile);
  assert.equal(context.expertAgentsShowFile(viewer(`${FOLDER}/client-one/call-sheet.md`)), true);
  assert.equal(context.expertAgentsShowFile(`https://qorqut.test${viewer(`${FOLDER}/draft/onepager.pdf`)}`), true);
  assert.deepEqual(shown, ['expert-agents/work/business-planner/ab3cd7/client-one/call-sheet.md',
    'expert-agents/work/business-planner/ab3cd7/draft/onepager.pdf']);
  // Another session's folder, a non-viewer link, another origin: not this pane's.
  assert.equal(context.expertAgentsShowFile(viewer('/srv/qorqbot/operations/expert-agents/work/business-planner/other/a.md')), false);
  assert.equal(context.expertAgentsShowFile('/tables/view?table_id=x'), false);
  assert.equal(context.expertAgentsShowFile(`https://elsewhere.test${viewer(`${FOLDER}/a.md`)}`), false);
  vm.runInContext('xaScreen = null', context);
  assert.equal(context.expertAgentsShowFile(viewer(`${FOLDER}/a.md`)), false);
  assert.equal(shown.length, 2);
});
