'use strict';
// node --test qorqut-code/dashboard/tests/signoff-connector-card.test.js
// A connector call held for approval is shown as a card: an event reads like an event and every submitted field stays on screen.
const {test}=require('node:test'), assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm'), path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../js/signoffs.js'),'utf8');
const start=source.indexOf('function sgConnectorCard'),end=source.indexOf('// Overseer binds its exact saved delta/plan');
const esc=s=>String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
const context={esc};vm.createContext(context);vm.runInContext(source.slice(start,end)+'\nthis.card=sgConnectorCard;',context);
const gate=(service,action,body)=>`An agent wants to use ${service} (${action}). Nothing happens unless you approve. Exactly what it will submit:\n\n${body}`;
const event=[
  'Addgooglemeeturl: true','Attendees: [{"email": "dana@example.com"}, {"email": "omar@example.com"}]','Calendarid: robin@example.com',
  'Description: Bring the green song book (page 4 first).\n    Sing along by video.','Endtime: 2026-12-16T17:45:00','Notificationlevel: ALL',
  'Overridereminders: [{"method": "popup", "minutes": 30}]','Starttime: 2026-12-16T17:00:00','Summary: Choir practice: Dana & Omar','Timezone: America/Denver'].join('\n');
test('a calendar event reads like an event, with every field still shown',()=>{
  const html=context.card(gate('Google Calendar','create event',event));
  assert.match(html,/sg-cal-title">Choir practice: Dana &amp; Omar</);
  assert.match(html,/<strong>Wed, Dec 16, 2026<\/strong> · 5:00 PM – 5:45 PM/);assert.match(html,/sg-cal-zone">America\/Denver</);
  assert.match(html,/sg-cal-guest">dana@example\.com</);assert.match(html,/sg-cal-guest">omar@example\.com</);
  assert.match(html,/Google Meet<\/dt><dd>A Meet link is added/);assert.match(html,/Reminder<\/dt><dd>Popup, 30 min before/);assert.match(html,/Notify guests<\/dt><dd>Everyone/);
  assert.match(html,/Calendar<\/dt><dd>robin@example\.com/);assert.match(html,/Sing along by video\./);assert.match(html,/Nothing happens unless you approve/);
});
test('a field the card does not know is still shown, and a line that is not a field is refused',()=>{
  const html=context.card(gate('Google Calendar','create event',event+'\nLocation: Room 4\nExtra: <b>x</b>'));
  assert.match(html,/Location<\/dt><dd>Room 4/);assert.match(html,/Extra<\/dt><dd>&lt;b&gt;x&lt;\/b&gt;/);
  assert.equal(context.card(gate('Google Calendar','create event','no colon here')),null);
  assert.equal(context.card('An ordinary explanation'),null);
});
test('any other connector call shows its labeled fields as a grid',()=>{
  const html=context.card(gate('Slack','post message','Channel: general\nText: hello\n    there'));
  assert.match(html,/sg-gate-rows"><dt>Channel<\/dt><dd>general<\/dd><dt>Text<\/dt><dd>hello<br>there<\/dd>/);assert.doesNotMatch(html,/sg-cal/);
});
test('unparseable times and guests are shown as submitted',()=>{
  const html=context.card(gate('Google Calendar','create event','Attendees: nobody\nStarttime: tomorrow\nSummary: Lunch'));
  assert.match(html,/sg-cal-guest">nobody</);assert.match(html,/sg-cal-when">tomorrow/);
});
