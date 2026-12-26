'use strict';
// node --test qorqut-code/dashboard/tests/signoff-facts.test.js
// What a card shows beside the change: the facts the program read for the owner, with every time in the owner's zone;
// and which changed values it shows with what they were before.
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
test('what was written before waits closed under its own recipient; everything else stays in sight',()=>{
  const html=context.facts({facts:[{label:'Recipient',text:'Dana'},{label:'They wrote',text:'Friday?'},{label:'You wrote',text:'Yes'},
    {label:'Recipient',text:'Lee'},{label:'Earlier mail',text:'None with this address'},{label:'Number',text:'+1'},{label:'Ann wrote',text:'Hi'}]});
  const fold=rows=>`<details class="sg-earlier"><summary>Earlier messages</summary>${rows}</details>`;
  assert.ok(html.includes('[Recipient|Dana]'+fold('[They wrote|Friday?][You wrote|Yes]')
    +'[Recipient|Lee][Earlier mail|None with this address][Number|+1]'+fold('[Ann wrote|Hi]')));
});
test('only a value that is wholly an instant is shown as a time',()=>{
  assert.match(context.instant('2026-12-01T15:00:00Z'),/10:00\sAM EST/);
  for(const value of ['2026-12-01','2026-12-01T15:00:00','See 2026-12-01T15:00:00Z',null,5])assert.equal(context.instant(value),'');
});
test('a group with no earlier value shows only the new values',()=>{
  vm.runInContext(part('const SG_HIDDEN_KEY','function sgJobRows')
    +part('// Queue jobs are listed','// null unless exactly one')+'\nthis.changes=sgChangesHtml;',context);
  const change=(label,...fields)=>({kind:'structured',resource:{resource_id:'1',label},fields});
  const html=context.changes({changes:[change('Profile',{path:'name',before:null,after:'Dana'},{path:'work',after:'Design'}),
    change('Task',{path:'status',before:'open',after:'done'},{path:'due',before:null,after:'Friday'})]});
  const [profile,task]=html.split('<section').slice(1);
  assert.ok(profile.includes('Dana')&&!profile.includes('→')&&!profile.includes('None'));
  assert.equal(task.split('→').length,3);
});
