'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'js', 'overseer.js'), 'utf8');
const open = {id: 'f1', agent: {id: 'a1', name: 'Agent <one>'}, conversation_id: null, raised_at: '2026-12-06T10:00:00Z', state: 'open', items: [{kind: 'task', id: 't1', title: 'A task'}], closed_at: null, closed_by: null, note: null, observations: []};
const closed = {...open, id: 'f2', state: 'closed', closed_at: '2026-12-06T11:00:00Z', closed_by: 'a2', note: 'Done <safely>\nSecond line', observations: ['obs<1>']};
const detail = {...closed, items: [{kind: 'task', id: 'missing<1>', title: null, state: null, found: false, events: ['event <one>']}], before: ['before <one>'], window_start: '2026-12-06T09:00:00Z', next_cursor: 'detail-next'};

function harness() {
  class Node {
    constructor() { this.html = ''; this.children = []; this.dataset = {}; this.nodes = {}; }
    set innerHTML(value) { this.html = value; this.children = []; this.nodes = {}; }
    get innerHTML() { return this.html; }
    insertAdjacentHTML(_where, value) { this.html += value; }
    append(child) { child.parent = this; this.children.push(child); }
    querySelector(selector) {
      if (selector === '[data-more]') return this.children.find(c => c.dataset.more);
      return this.nodes[selector] ||= new Node();
    }
    remove() { this.parent.children = this.parent.children.filter(c => c !== this); }
    after() {}
  }
  const calls = [], boxes = [], filters = [];
  const responses = {
    'flares_list:open:': {flares: [open], open_total: 1, next_cursor: 'list-next'},
    'flares_list:open:list-next': {flares: [closed], open_total: 1, next_cursor: null},
    'flares_list:closed:': {flares: [closed], open_total: 1, next_cursor: null},
    'flares_list:all:': {flares: [], open_total: 0, next_cursor: null},
    'flare_get:f2:': detail,
    'flare_get:f2:detail-next': {...detail, items: [{kind: 'document', id: 'd2', title: 'Next', state: 'open', found: true, events: ['later & event']}], before: ['later before'], next_cursor: null},
  };
  let pending;
  const context = {
    selected: null, document: {createElement: () => new Node(), createTextNode: value => value},
    e: value => String(value ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c])),
    when: value => value ? String(value).slice(0, 16).replace('T', ' ') + ' UTC' : '',
    count: (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`,
    button: (label, action) => Object.assign(new Node(), {textContent: label, onclick: action}),
    loadMore: action => Object.assign(new Node(), {dataset: {more: 'true'}, onclick: action}),
    choices: (_box, label, options, current, pick) => filters.push({label, options, current, pick}),
    op: async (name, args) => { calls.push({name, ...args}); const key = `${name}:${args.state || args.flare_id}:${args.cursor || ''}`; assert.ok(responses[key], key); return responses[key]; },
    run: (_tab, _title, loader, paint) => { const box = new Node(); boxes.push(box); pending = Promise.resolve().then(loader).then(data => paint(box, data)); },
  };
  const more = source.slice(source.indexOf('  function more('), source.indexOf('  const proposalLine'));
  const flares = source.slice(source.indexOf('  function flares('), source.indexOf('  function runs()'));
  vm.createContext(context);
  vm.runInContext(`${more}\n${flares}\nthis.showFlares = flares;`, context);
  return {context, calls, boxes, filters, responses, settle: () => pending};
}

test('Flares follows Observations, filters and pages the read-only list', async () => {
  assert.match(source, /\['clusters', 'Observations'\], \['flares', 'Flares'\]/);
  const h = harness(); h.context.showFlares(); await h.settle();
  const box = h.boxes.at(-1), list = box.children[0];
  assert.match(box.html, /1 open flare/);
  assert.equal(h.filters.at(-1).current, 'open');
  assert.match(list.children[0].textContent, /2026-12-06 10:00 UTC · Agent <one> · open · 1 item/);
  await list.children.at(-1).onclick();
  assert.match(list.children.at(-1).textContent, /closed · 1 item · 1 observation/);
  assert.deepEqual(h.calls.slice(0, 2).map(x => JSON.stringify(x)), [JSON.stringify({name: 'flares_list', state: 'open'}), JSON.stringify({name: 'flares_list', state: 'open', cursor: 'list-next'})]);
  h.filters.at(-1).pick('closed'); await h.settle();
  assert.equal(h.filters.at(-1).current, 'closed');
  h.responses['flares_list:closed:'].flares = [{...closed, observations: []}];
  h.context.showFlares('closed'); await h.settle();
  assert.match(h.boxes.at(-1).children[0].children[0].textContent, /Done <safely>$/);
  h.filters.at(-1).pick('all'); await h.settle();
  assert.match(h.boxes.at(-1).html, /No flares yet\./);
  h.responses['flares_list:open:'] = {flares: [], open_total: 0, next_cursor: null};
  h.context.showFlares(); await h.settle();
  assert.match(h.boxes.at(-1).html, /No open flares\./);
});

test('flare detail escapes values, shows missing items, trace and observations, and pages', async () => {
  const h = harness(); h.context.showFlares('closed'); await h.settle();
  h.boxes.at(-1).children[0].children[0].onclick(); await h.settle();
  const box = h.boxes.at(-1), items = box.querySelector('[data-items]'), trace = box.querySelector('[data-trace]'), pages = box.querySelector('[data-pages]');
  assert.match(box.html, /Agent &lt;one&gt;/);
  assert.match(box.html, /Done &lt;safely&gt;/);
  assert.match(box.html, /obs&lt;1&gt;/);
  assert.match(box.html, /<details><summary>What happened around it<\/summary>/);
  assert.match(items.html, /task · not found · missing&lt;1&gt;/);
  assert.match(trace.html, /<pre>event &lt;one&gt;<\/pre>/);
  assert.match(trace.html, /<pre>before &lt;one&gt;<\/pre>/);
  await pages.children[0].onclick();
  assert.match(items.html, /document · Next · d2/);
  assert.match(trace.html, /later &amp; event/);
  assert.equal(pages.children.length, 0);
  assert.deepEqual(JSON.parse(JSON.stringify(h.calls.at(-1))), {name: 'flare_get', flare_id: 'f2', cursor: 'detail-next'});
  assert.ok(h.calls.every(x => ['flares_list', 'flare_get'].includes(x.name)));
});
