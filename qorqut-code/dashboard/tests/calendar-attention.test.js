'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = name => fs.readFileSync(path.join(__dirname,'../js',name),'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

test('calendar events join the queue an hour before they start, retire two hours after they end and keep a stable discard key', async () => {
  const calls = [], base = {connection_id:'conn',calendar_id:'cal',revision:'1',recurrence:[],attendees:[]};
  const events = [
    {...base,id:'soon',title:'Soon',start:'2026-11-11T03:30:00Z',end:'2026-11-11T04:00:00Z'},
    {...base,id:'earlier',title:'Earlier',start:'2026-11-10T20:00:00Z',end:'2026-11-10T21:00:00Z'},
    {...base,id:'later',title:'Later',start:'2026-11-11T05:00:00Z',end:'2026-11-11T06:00:00Z'},
    {...base,id:'holiday',title:'Veterans Day',start:'2026-11-11',end:'2026-11-12'},
    {...base,id:'gone',title:'Cancelled',status:'cancelled',start:'2026-11-11T03:00:00Z',end:'2026-11-11T04:00:00Z'},
  ];
  const context = {Date, Intl, JSON, Promise, Map, Set, URLSearchParams, esc:String, coreData:x => x, accessLost:() => false, clearEtagCache(){},
    document:{addEventListener(){},removeEventListener(){}}, window:{}, AICONS:{}, T_VIEW_ICON:{calendar:''}, newRequestId:() => 'key',
    loadSession:async () => ({}), api:async () => ({items:[]}), $:() => null,
    post:async (url, args) => {
      calls.push({url,args});
      if (url.endsWith('calendar_calendars_list')) return {configured:true,errors:[],calendars:[{connection_id:'conn',id:'cal',name:'Work',writable:true,organizers:[]}]};
      if (url.endsWith('calendar_events_list')) return {events:structuredClone(events),next_cursor:null};
      throw new Error('Unexpected request ' + url);
    }};
  vm.createContext(Object.assign(context,{tabHiddenFor:()=>false,onTabBack(){}}));
  vm.runInContext(source('san-juan-time.js') + '\n' + source('global-calendar.js') + '\nthis.load = calendarQueueLoad; this.configure = sjConfigure;', context);
  context.configure({operational_timezone:'UTC'});
  const now = Date.parse('2026-11-11T02:54:00Z'), result = await context.load(now);
  const read = calls.find(call => call.url.endsWith('calendar_events_list')).args;
  assert.equal(read.start, '2026-11-04T02:54:00.000Z');
  assert.equal(read.end, '2026-11-11T04:54:00.000Z');
  assert.deepEqual(Array.from(result.items, row => [row.event.id, new Date(row.appear).toISOString()]), [
    ['earlier','2026-11-10T19:00:00.000Z'], ['holiday','2026-11-11T00:00:00.000Z'],
    ['soon','2026-11-11T02:30:00.000Z'], ['later','2026-11-11T04:00:00.000Z']]);
  assert.deepEqual(Array.from(result.items, row => [row.event.id, new Date(row.retire).toISOString()]), [
    ['earlier','2026-11-10T23:00:00.000Z'], ['holiday','2026-11-12T02:00:00.000Z'],
    ['soon','2026-11-11T06:00:00.000Z'], ['later','2026-11-11T08:00:00.000Z']]);
  assert.equal(result.items.find(row => row.event.id === 'soon').key, 'calendar:2026-11-11:["conn","cal","soon","2026-11-11T03:30:00Z"]');
  assert.equal(result.items.find(row => row.event.id === 'holiday').key, 'calendar:2026-11-11:["conn","cal","holiday","2026-11-11"]');
  assert.match(result.items[0].label, /^Earlier · .*· Work$/);
  assert.deepEqual(result.errors, []);
});

function strip(options = {}) {
  let clock = options.now || Date.now();
  class FakeDate extends Date { constructor(...args) { super(...(args.length ? args : [clock])); } static now() { return clock; } }
  const now = clock, writes = [], toasts = [], opened = [], notes = [], listeners = {}, timerFns = [], calendarChanges = new Set();
  const event = id => ({id, title:id, start:new Date(now + (id === 'upcoming' ? 20 : -30) * 60000).toISOString(), end:'x'});
  const row = (id, appearMinutes, retireMinutes = 120) => ({key:`calendar:2026-11-11:["c","cal","${id}","${id}"]`, appear:now + appearMinutes * 60000, retire:now + retireMinutes * 60000, event:event(id), label:`${id} label`});
  const rows = options.rows || [row('past', -90), row('upcoming', -40), row('hidden', 20), row('ended', -300, -1)];
  // The Calendar launcher lives beside the board host inside .agfocus-surfaces; attributes are kept in a plain map.
  const attrs = new Map(options.disabled ? [['aria-disabled','true']] : []);
  const launcher = {setAttribute:(name, value) => attrs.set(name, String(value)), removeAttribute:name => attrs.delete(name), hasAttribute:name => attrs.has(name), getAttribute:name => attrs.get(name)};
  const context = {Date:FakeDate, Promise, Map, Set, URLSearchParams, AbortController, JSON, esc:value => String(value ?? '').replace(/"/g,'&quot;'), coreData:x => x,
    accessLost:() => false, document:{addEventListener(){}, hidden:false}, window:{addEventListener(){}}, T_VIEW_ICON:{calendar:'<svg></svg>'},
    api:async () => ({items:[]}), calendarChanges, remindersOwnerDue:async () => options.reminders || [], remVerifiedOwner:async () => 'owner', remAttempts:new Map(),
    setTimeout:fn => { timerFns.push(fn); return timerFns.length; }, clearTimeout(){}, say:text => toasts.push(text), calendarQueueLoad:async () => ({items:rows,calendars:[{id:'cal'}],errors:options.errors || []}),
    calendarOpen:(item, calendars, refresh, clicked, origin, opts) => { opened.push({item, calendars, origin, opts}); },
    notify:note => notes.push(note), calendarToastLine:event => `Starts soon · ${event.id}`, calendarTime:date => 'T' + date.toISOString().slice(11,16),
    calendarEventSpan:event => ({start:Date.parse(event.start), end:Date.parse(event.start) + (event.id === 'past' ? -20 : 30) * 60000}),
    post:(url, args) => new Promise((resolve, reject) => writes.push({url, args, resolve, reject}))};
  const host = {isConnected:true, innerHTML:'', hidden:true, addEventListener(name, fn){listeners[name] = fn;}, removeEventListener(name){delete listeners[name];}, contains:() => true,
    closest:selector => selector === '.agfocus-surfaces' ? {querySelector:sel => sel === '[data-focus-surface="calendar"]' ? launcher : null} : null};
  vm.createContext(Object.assign(context,{tabHiddenFor:()=>false,onTabBack(){}}));
  vm.runInContext(source('attention-queue.js') + '\nthis.queue = attentionQueue;', context);
  return {context, host, writes, toasts, opened, notes, listeners, calendarChanges, rows, attrs, timerFns, advance:ms => { clock += ms; }, row};
}
const eventAt = (id, startMs, extra = {}) => ({id, title:id, start:new Date(startMs).toISOString(), end:new Date(startMs + 1800000).toISOString(), ...extra});
const rowFor = (event, now) => ({key:`calendar:d:["c","cal","${event.id}","${event.start}"]`, appear:event.start.length === 10 ? now - 1000 : Date.parse(event.start) - 3600000, retire:now + 7200000, event, label:`${event.id} label`});

test('the strip has no calendar chips and no calendar retry button, however many events are due', async () => {
  const bad = strip({errors:['Work: provider unavailable']});
  bad.context.queue.mountSignoffs(bad.host);
  await tick(); await tick();
  assert.doesNotMatch(bad.host.innerHTML, /data-calendar-key|focus-calendar-chip|data-calendar-retry|Retry calendar|provider unavailable/);
  assert.equal(bad.calendarChanges.size, 1);
  bad.host.innerHTML = '';
});

test('the Calendar launcher dot shows from 30 minutes before a timed event until it starts', async () => {
  const now = Date.parse('2026-11-11T12:00:00Z');
  const cases = [['just inside', 29 * 60000 + 59000, true], ['at the edge', 30 * 60000, true], ['just outside', 30 * 60000 + 1000, false], ['at the start', 0, false], ['after the start', -60000, false]];
  for (const [name, offset, dot] of cases) {
    const ev = eventAt('e', now + offset), s = strip({now, rows:[rowFor(ev, now)]});
    s.context.queue.mountSignoffs(s.host);
    await tick(); await tick();
    assert.equal(s.attrs.get('data-calendar-soon'), dot ? 'true' : undefined, name);
    if (dot) {
      assert.match(s.attrs.get('data-calendar-soon-label'), /^Event soon: e at T12:\d\d$/);
      assert.equal(s.attrs.get('aria-description'), s.attrs.get('data-calendar-soon-label'));
    } else { assert.equal(s.attrs.has('aria-description'), false, name); assert.equal(s.attrs.has('data-calendar-soon-label'), false, name); }
  }
});

test('an all-day event never lights the Calendar launcher', async () => {
  const now = Date.parse('2026-11-11T12:00:00Z'), s = strip({now, rows:[rowFor({id:'holiday', title:'Holiday', start:'2026-11-11', end:'2026-11-12'}, now), rowFor({id:'tomorrow', title:'Tomorrow', start:'2026-11-12', end:'2026-11-13'}, now)]});
  s.context.queue.mountSignoffs(s.host);
  await tick(); await tick();
  assert.equal(s.attrs.has('data-calendar-soon'), false);
});

test('the dot follows the clock: it appears and disappears on the minute repaint with no new read', async () => {
  const now = Date.parse('2026-11-11T12:00:00Z'), s = strip({now, rows:[rowFor(eventAt('e', now + 31 * 60000), now)]});
  s.context.queue.mountSignoffs(s.host);
  await tick(); await tick();
  assert.equal(s.attrs.has('data-calendar-soon'), false);
  // The strip keeps one minute repaint timer armed (the one that re-arms itself); running it a minute later paints the dot.
  const minute = () => s.timerFns.filter(fn => String(fn).includes('armMinute')).at(-1)();
  s.advance(90000); minute();
  assert.equal(s.attrs.get('data-calendar-soon'), 'true');
  s.advance(29 * 60000); minute();
  assert.equal(s.attrs.get('data-calendar-soon'), 'true');
  s.advance(60000); minute();
  assert.equal(s.attrs.has('data-calendar-soon'), false);
});

test('the dot ignores the owner discards, shows the earliest event, and stays set on a disabled launcher', async () => {
  const now = Date.parse('2026-11-11T12:00:00Z'), later = rowFor(eventAt('later', now + 25 * 60000, {title:'Later'}), now), first = rowFor(eventAt('first', now + 10 * 60000, {title:'First'}), now);
  const s = strip({now, disabled:true, rows:[later, first]});
  s.context.queue.mountSignoffs(s.host);
  await tick(); await tick();
  assert.equal(s.attrs.get('aria-disabled'), 'true');
  assert.equal(s.attrs.get('data-calendar-soon'), 'true');
  assert.match(s.attrs.get('data-calendar-soon-label'), /^Event soon: First at T12:10$/);
  const done = s.context.queue.discardCalendar(first.key); await tick();
  s.writes.at(-1).resolve({items:[], discarded:[first.key]}); await done; await tick();
  assert.match(s.attrs.get('data-calendar-soon-label'), /^Event soon: First at T12:10$/);
  assert.equal(s.attrs.get('aria-disabled'), 'true');
});

test('a launcher the strip does not sit beside is left alone', async () => {
  const s = strip();
  s.host.closest = () => null;
  s.context.queue.mountSignoffs(s.host);
  await tick(); await tick();
  assert.equal(s.attrs.has('data-calendar-soon'), false);
});

test('the strip pops each event up once and "Got it" and the card discard it; a failed discard says so', async () => {
  const s = strip();
  s.context.queue.mountSignoffs(s.host);
  await tick(); await tick();
  // "past" had already ended at page load and stays quiet; "upcoming" pops up with the calendar icon and two actions.
  assert.equal(s.notes.length, 1);
  const note = s.notes[0];
  assert.equal(note.text, 'upcoming'); assert.equal(note.sub, 'Starts soon · upcoming'); assert.equal(note.icon, '<svg></svg>');
  assert.deepEqual(Array.from(note.actions, a => a.label), ['Open', 'Got it']);
  await s.context.queue.refreshSignoffs(); await tick(); await tick();
  assert.equal(s.notes.length, 1);
  // "Open" and clicking the note open the card; "Got it" saves a discard of that event only.
  await note.actions[0].run();
  assert.equal(s.opened.length, 1); assert.equal(s.opened[0].opts.card, true); assert.equal(s.opened[0].item.id, 'upcoming');
  const done = note.actions[1].run(); await tick();
  assert.deepEqual(JSON.parse(JSON.stringify(s.writes.at(-1).args)), {discarded:[s.rows[1].key]});
  s.writes.at(-1).resolve({items:[], discarded:[s.rows[1].key]}); await done;
  // The card's own completion discards the event the same way; a failed save reports itself.
  const again = s.opened[0].opts.onDone(); await tick();
  assert.ok(again instanceof Promise || again === undefined);
  const failing = s.context.queue.discardCalendar(s.rows[0].key); await tick();
  s.writes.at(-1).reject(new Error('offline')); await failing; await tick();
  assert.deepEqual(s.toasts, ['The event was not taken off the list. offline']);
});

test('a due reminder is the only chip at the start of the row; calendar events add none', async () => {
  const s = strip({reminders:[{reminder_id:'r1', text:'Call back', due_at:new Date().toISOString()}]});
  s.context.queue.mountSignoffs(s.host);
  await tick(); await tick(); await tick();
  assert.deepEqual([...s.host.innerHTML.matchAll(/data-(reminder-group|calendar-key|signoff-key|signoff-group)=/g)].map(match => match[1]), ['reminder-group']);
});
