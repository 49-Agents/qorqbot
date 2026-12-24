'use strict';
// node --test qorqut-code/dashboard/tests/signoff-facts.test.js
// What a card shows beside the change: the facts the program read for the owner, with every time in the owner's zone.
const {test}=require('node:test'), assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm'), path=require('node:path');
const read=file=>fs.readFileSync(path.join(__dirname,'../js',file),'utf8');
const source=read('signoffs.js');
const part=(from,to)=>{const start=source.indexOf(from),end=source.indexOf(to,start);assert.ok(start>=0&&end>start,from);return source.slice(start,end);};
const context={esc:s=>String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;'),sgNonblank:v=>typeof v==='string'&&!!v.trim(),
  sgField:(label,html)=>`[${label}|${html}]`};
vm.createContext(context);
vm.runInContext(read('san-juan-time.js')+read('relative-time.js')+part('// An instant on a card','function sgValue')
  +part('// Why it is proposed, then what','// Only selected same-origin')+'\nsjConfigure("America/New_York");this.facts=sgFactsHtml;this.instant=sgInstant;',context);

test('facts are listed in order, escaped, with their age and the time in the owner\'s zone',()=>{
  const at=new Date(Date.now()-3*3600000).toISOString();
  const html=context.facts({facts:[{label:'Recipient',text:'Dana <x>'},{label:'They wrote',text:'Friday?',at},{label:'You last wrote here',text:'',at}]});
  assert.ok(html.indexOf('[Recipient|Dana &lt;x>]')<html.indexOf('[They wrote|Friday? · '));
  assert.match(html,/3 hours ago, .*E[SD]T/);
  assert.match(html,/\[You last wrote here\|<span/);
  assert.equal(context.facts({changes:[]}),'');
});
test('only a value that is wholly an instant is shown as a time',()=>{
  assert.match(context.instant('2026-12-01T15:00:00Z'),/10:00\sAM EST/);
  for(const value of ['2026-12-01','2026-12-01T15:00:00','See 2026-12-01T15:00:00Z',null,5])assert.equal(context.instant(value),'');
});
