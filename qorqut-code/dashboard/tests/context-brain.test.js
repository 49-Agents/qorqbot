'use strict';
// The Context graph: every record on one map, the most linked ones as a chart, and what is known about a record as a list that
// drops down.
// The board itself is tested with the Explorer (tests/agent-explorer.test.js, tests/explorer-chart.test.js).
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Browser checks are optional. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const root = path.join(__dirname, '..');
const {cbrainStore, cbrainChart, cbrainExcerpt} = require('../js/context-brain.js');

// Synthetic records. Acme is the most linked; Widget is linked to it, Rival only shares Ann with it, and Loner is linked to nothing.
const DATA = {status: 'ready', revision: 'r1',
  nodes: [['bot', 'Helper', 'agent'], ['acme', 'Acme', 'company'], ['widget', 'Widget', 'product'], ['rival', 'Rival', 'organization'], ['ann', 'Ann Example', 'person'], ['bo', 'Bo Example', 'person'],
    ['n1', 'Kick-off notes', 'note'], ['n2', '', 'note'], ['lone', 'Loner', 'topic']].map(([id, name, type]) => ({id, name, type})),
  edges: [['widget', 'acme', 'made by'], ['ann', 'acme', 'works at'], ['bo', 'acme', 'works_at'], ['n1', 'acme', 'about'], ['n2', 'widget', 'about'], ['ann', 'rival', 'worked at'], ['bot', 'acme', 'checked the site'],
    ['bot', 'lone', 'filed'], ['ann', 'acme', 'founder of'], ['gone', 'acme', 'lost'], ['acme', 'acme', 'itself']].map(([from, to, name], i) => ({id: 'e' + i, from, to, name}))};

test('the chart holds the most linked records, each under the bigger one it is linked to or shares most with', () => {
  // Notes and agents are only listed, what an agent did does not count, and what is linked to nothing is left to the search.
  const nodes = cbrainChart(cbrainStore(DATA));
  assert.deepEqual([...nodes.keys()], ['acme', 'widget', 'ann', 'rival', 'bo']);
  assert.deepEqual([...nodes.values()].map(node => node.parent), [null, 'acme', 'acme', 'ann', 'acme']);
  assert.deepEqual([...nodes.values()].map(node => node.sub), ['4 links', '2 links', '2 links', '1 link', '1 link']);
  assert.equal(nodes.get('acme').big, true);
  // Without Ann on the chart, Rival still hangs from Acme, with which it shares her.
  const few = {...DATA, nodes: DATA.nodes.map(node => node.id === 'ann' ? {...node, type: 'event'} : node)};
  assert.equal(cbrainChart(cbrainStore(few)).get('rival').parent, 'acme');
  assert.deepEqual([...cbrainChart(cbrainStore(DATA), 2).keys()], ['acme', 'widget']);
  assert.equal(cbrainChart(cbrainStore({})).size, 0);
});

test('a link is read both ways, once per record, and an excerpt ends on a sentence', () => {
  const {records} = cbrainStore(DATA);
  assert.deepEqual(records.get('acme').links.get('ann'), ['works at', 'founder of']);
  assert.deepEqual(records.get('bo').links.get('acme'), ['works at']);
  assert.equal(records.get('acme').links.has('acme'), false);
  // A name made from both ends is not repeated.
  const named = tag => cbrainStore({nodes: DATA.nodes, edges: [{id: 'a', from: 'n1', to: 'acme', name: 'Kick-off notes ↔ Acme', tag}]}).records.get('n1').links.get('acme');
  assert.deepEqual([named('within'), named('related')], [['within'], []]);
  assert.equal(records.get('n2').name, 'Unnamed note');
  assert.deepEqual(cbrainExcerpt('Short.'), {text: 'Short.', cut: false});
  assert.deepEqual(cbrainExcerpt('One sentence here. ' + 'word '.repeat(20), 30), {text: 'One sentence here.', cut: true});
});

async function each(run, {ref = '', mount = true, view = 'main'} = {}) {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await browser.newPage({viewport: {width: 1000, height: 700}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.setContent('<body style="margin:0"><div id="host" style="display:flex;flex-direction:column;width:1000px;height:700px"></div></body>');
    for (const file of ['app.css', 'css/shared.css', 'css/search-field.css', 'css/agent-files.css', 'css/agent-explorer.css', 'css/context-brain.css']) await page.addStyleTag({path: path.join(root, file)});
    await page.evaluate(({data, view}) => {
      window.esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
      window.coreData = value => value; window.T_VIEW_LABEL = {}; window.T_VIEW_ICON = {};
      const kept = new Map([['qorqut.context.chart', JSON.stringify({view})]]);
      Object.defineProperty(window, 'localStorage', {configurable: true, value: {getItem: k => kept.get(k) ?? null, setItem: (k, v) => kept.set(k, String(v)), removeItem: k => kept.delete(k)}});
      window.DATA = data; window.calls = []; window.failing = false; window.answers = {};
      window.sjDateTime = window.sjDayLabel = value => String(value).slice(0, 10);
      window.pageReadPost = async (url, body) => {
        calls.push([url, body]);
        if (failing) throw new Error('not now');
        if (url === '/root/operations/context_overview') return DATA;
        if (answers[url.split('/').at(-1)]) return answers[url.split('/').at(-1)](body);
        if (url === '/root/operations/context_object') return {status: 'ready', object: {summary: '', attributes: {definition: ['About **' + body.ref + '**.']}}};
        throw new Error('unexpected ' + url);
      };
    }, {data: DATA, view});
    for (const file of ['feedback', 'context-published', 'search-field', 'agent-files', 'explorer-chart', 'vendor/force-graph.min', 'context-map', 'context-brain']) await page.addScriptTag({path: path.join(root, 'js', file + '.js')});
    await page.evaluate(() => { const make = contextMap; window.contextMap = (host, on) => window.map = make(host, on); });
    if (mount) {
      await page.evaluate(ref => { window.leave = contextBrainMount(document.querySelector('#host'), {ref}); }, ref);
      if (view === 'main') await page.locator('[data-node="acme"]').waitFor(); else await drawn(page);
    }
    await run(page);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
}
// The map is a canvas: it is ready once it says how large it is drawn, and a record is clicked where it stands.
const drawn = page => page.waitForFunction(() => document.querySelector('[data-fit]').textContent && !document.querySelector('.agexplorer-note').textContent.includes('Loading'));
const spot = (page, id) => page.evaluate(id => { const box = map.boxOf(id), stage = document.querySelector('.agexplorer-board').getBoundingClientRect(); return [stage.x + box.x, stage.y + (box.top + box.bottom) / 2]; }, id);
// The map knows what is under the pointer a moment after it is drawn.
const over = async (page, id) => { const [x, y] = await spot(page, id); await page.mouse.move(x - 3, y); await page.mouse.move(x, y); await page.waitForFunction(() => document.querySelector('.cbrain-map').style.cursor === 'pointer'); return [x, y]; };
const place = (page, id) => page.evaluate(id => { const {x, y} = map.places().get(id); return [Math.round(x), Math.round(y)]; }, id);
const list = page => page.evaluate(() => [...document.querySelectorAll('.agexplorer-list h2, .agexplorer-list header p, .agexplorer-list .cbrain-text, .agexplorer-list .agexplorer-rows > button')].map(part => [...(part.children.length ? part.querySelectorAll('.agexplorer-text, small, span:not([class])') : [part])].map(word => word.textContent).join(' | ')));

test('a click drops down what is known about a record; a record in it opens in its place, and Back returns', {skip: !available}, () => each(async page => {
  await page.click('[data-node="acme"]');
  await page.getByText('About node:acme.').waitFor();
  assert.deepEqual(await list(page), ['Acme', 'Company, 4 links', 'About node:acme.', 'People | 2', 'Ann Example | works at, founder of', 'Bo Example | works at', 'Products and services | 1', 'Widget | made by', 'Notes and documents | 1', 'Kick-off notes | about', 'Agents | 1', 'Sources and history']);
  // What an agent did is folded until it is asked for.
  await page.click('[data-fold="agent"]');
  assert.equal((await list(page)).at(-2), 'Helper | checked the site');
  // A note does not stand on the chart, so its list stays where the click was.
  await page.click('[data-record="n1"]');
  assert.deepEqual((await list(page)).slice(0, 2), ['Kick-off notes', 'Note, 1 link']);
  assert.equal(await page.getAttribute('[data-node="acme"]', 'aria-expanded'), 'true');
  await page.click('[data-back]');
  assert.equal((await list(page))[0], 'Acme');
  // One that does stand there takes the list along.
  await page.click('.agexplorer-list [data-record="ann"]');
  assert.equal(await page.getAttribute('[data-node="ann"]', 'aria-expanded'), 'true');
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('.agexplorer-list').isVisible(), false);
}));

test('search reaches every record, also one that is linked to nothing', {skip: !available}, () => each(async page => {
  await page.fill('input[type=search]', 'exam');
  assert.deepEqual(await page.locator('.agexplorer-found .agexplorer-text').allTextContents(), ['Ann Example', 'Bo Example']);
  await page.fill('input[type=search]', 'lone');
  await page.keyboard.press('Enter');
  assert.deepEqual((await list(page)).slice(0, 2), ['Loner', 'Topic, 0 links']);
  await page.fill('input[type=search]', 'zz');
  assert.equal(await page.locator('.agexplorer-found').textContent(), 'No record matches.');
}));

test('a search that no name matches looks in the text of the records', {skip: !available}, () => each(async page => {
  const words = () => page.locator('.agexplorer-found').textContent();
  await page.evaluate(() => { answers.context_find = ({query, limit}) => ({status: 'ready', revision: 'a'.repeat(40), query, match: 'all_words',
    items: query === 'deposit' ? [{kind: 'node', id: 'rival', ref: 'node:rival', summary: 'Holds the deposit', attributes: {}, truncated: false}] : [],
    page: {limit, returned: query === 'deposit' ? 1 : 0, has_more: false, next_cursor: null}}); });
  await page.fill('input[type=search]', 'deposit');
  assert.equal(await words(), 'No name matches. Searching the text…');
  await page.locator('.agexplorer-found [data-record="rival"]').waitFor();
  assert.match(await words(), /^No name matches\. Found in the text:Rival/);
  await page.keyboard.press('Enter');
  assert.equal((await list(page))[0], 'Rival');
  await page.fill('input[type=search]', 'nothing');
  await page.getByText('No record matches.').waitFor();
  await page.evaluate(() => { answers.context_find = () => { throw new Error('not now'); }; });
  await page.fill('input[type=search]', 'nothing at all');
  await page.getByText('No name matches, and the text could not be searched.').waitFor();
}));

test('a record’s sources and history are read when asked for, and a source shows its text in their place', {skip: !available}, () => each(async page => {
  await page.evaluate(() => {
    const revision = 'a'.repeat(40), when = '2026-12-01T10:00:00Z', source = {id: 'src01', ref: 'source:src01', title: 'Call with Ann', source_kind: 'chat', origin: 'chat', origin_ref: null, created_at: when};
    answers.context_object = ({ref, history_limit: limit, text_limit}) => {
      const history = items => ({total: items.length, items, page: {limit, returned: items.length, has_more: false, next_cursor: null}});
      if (ref === source.ref) return {status: 'ready', revision, object: {...source, kind: 'source', input_mode: 'GENERAL', operation: 'add', withdrawn: false}, supports: {count: 0, items: [], truncated: false}, history: history([]),
        content: {text: 'Ann said Acme <moved>.', offset: 0, limit: text_limit, total_characters: 22, has_more: false, next_cursor: null}};
      return {status: 'ready', revision, object: {kind: 'node', id: 'acme1', ref: 'node:acme1', summary: 'Acme', attributes: {definition: ['Makes widgets.']}}, relationship_count: 0, relationships: [], relationships_truncated: false,
        support: {count: 1, items: [{commit: revision, event_id: 'evt01', recorded_at: when, input_mode: 'GENERAL', source}], truncated: false},
        history: history([{event_id: 'evt01', commit: revision, recorded_at: when, input_mode: 'GENERAL', operation: 'add', explanation: 'Named on the call.', citations: [], support_after: [], developments: [], source, before: null, after: null}])};
    };
  });
  const facts = page.locator('.cbrain-facts'), reads = () => page.evaluate(() => calls.filter(([url]) => url.endsWith('/context_object')).length);
  await page.click('[data-node="acme"]');
  await page.getByText('Makes widgets.').waitFor();
  assert.equal(await facts.textContent(), '');
  const before = await reads();
  await page.click('[data-facts]');
  await facts.getByText('Named on the call.').waitFor();
  assert.equal(await reads(), before + 1);
  await facts.locator('.pub-evidence .pub-ref').click();
  await facts.locator('.pub-source-text').waitFor();
  assert.equal(await facts.locator('.pub-source-text').textContent(), 'Ann said Acme <moved>.');
  await facts.locator('[data-facts-back]').click();
  await facts.getByText('Named on the call.').waitFor();
  // Another record starts with them closed.
  await page.click('.agexplorer-list [data-record="ann"]');
  assert.equal(await page.getAttribute('[data-facts]', 'aria-expanded'), 'false');
  assert.equal(await facts.textContent(), '');
}));

test('an address opens its record, and says so when the graph does not hold it', {skip: !available}, async () => {
  await each(async page => assert.equal((await list(page))[0], 'Rival'), {ref: 'node:rival'});
  await each(async page => assert.equal(await page.locator('.agexplorer-note').textContent(), 'That record is not in the Context graph.'), {ref: 'node:nowhere'});
});

test('a moved node keeps its place when context changes, and Tidy up lays the chart out again', {skip: !available}, () => each(async page => {
  // Its place on the board: the view itself is centred again when the graph is opened.
  const where = id => page.evaluate(id => document.querySelector(`[data-node="${id}"]`).style.transform, id);
  const first = await where('widget'), box = await page.locator('[data-node="widget"]').boundingBox();
  await page.mouse.move(box.x + 40, box.y + 10); await page.mouse.down(); await page.mouse.move(box.x + 90, box.y + 60); await page.mouse.move(box.x + 140, box.y + 110); await page.mouse.up();
  const moved = await where('widget');
  assert.notEqual(moved, first);
  // The next opening draws the copy it has at once, reads again because that copy is old, and shows what is new.
  await page.evaluate(() => { leave(); DATA.revision = 'r2'; DATA.nodes.push({id: 'new', name: 'Newcomer', type: 'company'}); DATA.edges.push({id: 'x', from: 'new', to: 'acme', name: 'buys from'});
    cbrainCache.at = 0; const every = window.setInterval; window.setInterval = (run, ms) => every(run, Math.min(ms, 20)); leave = contextBrainMount(document.querySelector('#host')); });
  await page.locator('[data-node="new"]').waitFor();
  assert.equal(await where('widget'), moved);
  await page.click('[data-tidy]');
  assert.notEqual(await where('widget'), moved);
}));

test('context that cannot be read says so and can be tried again', {skip: !available}, () => each(async page => {
  await page.evaluate(() => { failing = true; contextBrainMount(document.querySelector('#host')); });
  await page.getByText('Context could not be read.').waitFor();
  await page.evaluate(() => { failing = false; });
  await page.click('[data-retry]');
  await page.locator('[data-node="acme"]').waitFor();
}, {mount: false}));

test('the map holds every record, also agents and what is linked to nothing, and a click on one opens its list', {skip: !available}, () => each(async page => {
  assert.equal(await page.evaluate(() => map.places().size), DATA.nodes.length);
  await page.mouse.click(...await over(page, 'acme'));
  await page.getByText('About node:acme.').waitFor();
  assert.deepEqual((await list(page)).slice(0, 2), ['Acme', 'Company, 4 links']);
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('.agexplorer-list').isVisible(), false);
  await page.fill('input[type=search]', 'lone'); await page.keyboard.press('Enter');
  assert.equal((await list(page))[0], 'Loner');
  const [x, y] = await spot(page, 'lone');
  assert.ok(x > 0 && x < 1000 && y > 0 && y < 700, 'the record is brought into view');
}, {view: 'all'}));

test('the map keeps its places when context changes, also a moved one, and the chosen view stays', {skip: !available}, () => each(async page => {
  const first = await place(page, 'widget'), still = await place(page, 'rival'), [x, y] = await over(page, 'widget');
  await page.mouse.down(); await page.mouse.move(x + 30, y + 30); await page.mouse.move(x + 90, y + 60); await page.mouse.up();
  const moved = await place(page, 'widget');
  assert.notDeepEqual(moved, first);
  await page.locator('[data-tidy]').waitFor();
  await page.evaluate(() => { leave(); DATA.revision = 'r2'; DATA.nodes.push({id: 'new', name: 'Newcomer', type: 'company'}); DATA.edges.push({id: 'x', from: 'new', to: 'acme', name: 'buys from'});
    cbrainCache.at = 0; const every = window.setInterval; window.setInterval = (run, ms) => every(run, Math.min(ms, 20)); leave = contextBrainMount(document.querySelector('#host')); });
  await page.waitForFunction(() => map.places().get('new')?.fx !== undefined);
  assert.deepEqual([await place(page, 'widget'), await place(page, 'rival')], [moved, still]);
  await page.click('[data-tidy]');
  await page.waitForFunction(was => { const node = map.places().get('widget'); return node?.fx !== undefined && Math.round(node.x) !== was; }, moved[0]);
  await page.click('[data-view="main"]');
  await page.locator('[data-node="acme"]').waitFor();
  await page.evaluate(() => { leave(); leave = contextBrainMount(document.querySelector('#host')); });
  assert.equal(await page.getAttribute('[data-view="main"]', 'aria-pressed'), 'true');
}, {view: 'all'}));

test('an address opens its record on the map', {skip: !available}, () => each(async page => {
  await page.getByText('About node:rival.').waitFor();
  assert.equal((await list(page))[0], 'Rival');
}, {ref: 'node:rival', view: 'all'}));
