'use strict';
// The Explorer's chart without a page: what stands on it, what each node lists, and where the nodes stand.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {model, places, settle} = require('../js/explorer-chart.js');

const NOW = Date.parse('2030-01-10T12:00:00Z'), LATER = '2030-02-01T00:00:00Z', PAST = '2030-01-01T00:00:00Z';
const task = (id, extra = {}) => ({id, title: id, status: 'open', task_type: 'task', parent_id: null, children: [], ...extra});
const PROJECTS = [{id: '1', slug: 'alpha', name: 'Alpha', parent: null}, {id: '2', slug: 'beta', name: 'Beta', parent: '1'}, {id: '3', slug: 'empty', name: 'Empty', parent: null}];
const LAYER = new Map([
  ['', [task('chore')]],
  ['alpha', [task('plan'), task('launch', {task_type: 'story', children: [{id: 'old', title: 'old', status: 'done'}]}), task('copy', {parent_id: 'launch', user_needed: true}), task('draft', {parent_id: 'copy'}),
    task('talk', {task_type: 'story', parent_id: 'launch', snoozed_until: LATER})]],
  ['beta', [task('asleep', {snoozed_until: LATER, user_needed: true}), task('awake', {snoozed_until: PAST, input_needed: true})]],
  ['empty', []],
]);
const chart = options => model(PROJECTS, LAYER, {now: NOW, ...options});
const list = node => node.rows.map(row => `${row.fold ? row.fold + ' ' : ''}${row.under ? '- ' : ''}${row.task.id}${row.asks ? ' !' : ''}`);

test('every Project, subproject and Story is a node under the one it belongs to', () => {
  const nodes = chart();
  assert.deepEqual([...nodes.values()].map(node => `${node.kind} ${node.title} < ${node.parent}`), ['global Global < null', 'project Alpha < null',
    'project Beta < p:alpha', 'story launch < p:alpha', 'story talk < t:alpha:launch', 'project Empty < null']);
});

test('a node lists its own Tasks: what needs the user first, a Task under its parent, then Later and Done', () => {
  const nodes = chart();
  assert.deepEqual(list(nodes.get('p:alpha')), ['plan']);
  assert.deepEqual(list(nodes.get('t:alpha:launch')), ['copy !', '- draft', 'Done old']);
  // What is snoozed asks for nothing until its time has come.
  assert.deepEqual(list(nodes.get('p:beta')), ['awake !', 'Later asleep']);
  assert.deepEqual([nodes.get('p:beta').open, nodes.get('p:beta').asks, nodes.get('p:beta').sub], [1, 1, '1 open']);
  assert.equal(nodes.get('t:alpha:launch').sub, '2 open, 1 done');
  assert.equal(nodes.get('t:alpha:talk').sub, 'Later');
  assert.equal(nodes.get('p:empty').sub, 'Nothing open');
});

test('a Task whose parent alone is put off is not drawn under another Task', () => {
  const rows = model([], new Map([['', [task('first'), task('parent', {snoozed_until: LATER}), task('child', {parent_id: 'parent'}), task('rest', {parent_id: 'parent', snoozed_until: LATER})]]]), {now: NOW}).get('global');
  assert.deepEqual(list(rows), ['first', 'child', 'Later parent', 'Later - rest']);
});

test('a Story that waits for the user says so in its own list', () => {
  const story = model([], new Map([['', [task('s', {task_type: 'story', input_needed: true, next_step: 'Answer the question'})]]]), {now: NOW}).get('t::s');
  assert.equal(story.asks, 1);
  assert.deepEqual(story.rows.map(row => [row.task.id, row.own]), [['s', true]]);
});

test('Open now leaves out what has no open work, and keeps the way to what has', () => {
  assert.deepEqual([...chart({all: false}).keys()], ['global', 'p:alpha', 'p:beta', 't:alpha:launch']);
  assert.deepEqual([...model(PROJECTS, new Map([['beta', [task('one')]]]), {all: false, now: NOW}).keys()], ['p:alpha', 'p:beta']);
  assert.equal(chart().get('p:empty').quiet, true);
});

test('parents that go round in a circle still give a chart with every node once', () => {
  const round = [{id: '1', slug: 'a', name: 'A', parent: '2'}, {id: '2', slug: 'b', name: 'B', parent: '1'}];
  const nodes = model(round, new Map([['a', [task('x', {parent_id: 'y'}), task('y', {parent_id: 'x'})]]]), {now: NOW});
  assert.deepEqual([...nodes.keys()].sort(), ['global', 'p:a', 'p:b']);
  for (const node of nodes.values()) assert.ok(!node.parent || nodes.has(node.parent));
});

// A larger synthetic layer: ten projects, some nested, with Stories.
const big = () => {
  const projects = Array.from({length: 10}, (_, i) => ({id: String(i), slug: 's' + i, name: 'Project ' + i, parent: i > 3 ? String(i % 4) : null}));
  const tasks = new Map(projects.map((project, i) => [project.slug, Array.from({length: (i * 3) % 8}, (_, n) => task(`${i}-${n}`, {task_type: 'story', parent_id: n > 5 ? `${i}-0` : null}))]));
  return model(projects, tasks, {now: NOW});
};
const clash = at => { const all = [...at]; for (let i = 0; i < all.length; i++) for (let j = 0; j < i; j++) if (Math.abs(all[i][1].x - all[j][1].x) < 151 && Math.abs(all[i][1].y - all[j][1].y) < 120) return `${all[i][0]} on ${all[j][0]}`; return null; };

test('nodes stand below their parent and never on each other, in a wide and in a narrow pane', () => {
  const nodes = big();
  for (const view of [{width: 1400, height: 800}, {width: 700, height: 850}, {width: 360, height: 640}]) {
    const at = places(nodes, view);
    assert.deepEqual([...at.keys()].sort(), [...nodes.keys()].sort());
    assert.equal(clash(at), null);
    for (const node of nodes.values()) if (node.parent) assert.ok(at.get(node.id).y > at.get(node.parent).y + 120, node.id);
  }
  assert.deepEqual(places(nodes, {width: 700, height: 850}), places(nodes, {width: 700, height: 850}));
});

test('once something was moved every node keeps its place, and a new one gets a free place under its parent', () => {
  const nodes = big(), held = Object.fromEntries([...places(nodes, {})].map(([id, at]) => [id, [at.x, at.y]]));
  held['p:s0'] = [4000, -300];
  const fresh = [...nodes.keys()].filter(id => id.startsWith('t:s5:'));
  const known = {...held};
  for (const id of fresh) delete known[id];
  const at = settle(nodes, known);
  for (const [id, [x, y]] of Object.entries(known)) assert.deepEqual([at.get(id).x, at.get(id).y], [x, y]);
  assert.ok(fresh.length > 3);
  assert.equal(clash(new Map([...at].filter(([id]) => id !== 'p:s0'))), null);
  for (const id of fresh) assert.ok(at.get(id).y > at.get(nodes.get(id).parent).y, id);
  // A place that is held for something no longer there is left alone.
  assert.equal(settle(nodes, {...known, gone: [0, 0]}).has('gone'), false);
});
