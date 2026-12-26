'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const read=name=>fs.readFileSync(require.resolve('../js/'+name),'utf8');
function load(extra={}) {
  const ctx={window:{},document:{},T_VIEW_LABEL:{},T_VIEW_ICON:{},state:{projects:[{id:'p1',slug:'example'}]},coreData:x=>x,...extra};
  vm.createContext(ctx);
  vm.runInContext(read('timeline-panel.js')+'\n'+read('workflow-panel.js')
    +'\nglobalThis.api={timelineJournalRows,timelineJournalRow,timelineJournalMount};',ctx);
  return {api:ctx.api,ctx};
}
const entry=(id,text,more={})=>({id,text,created_at:'2026-11-13T10:00:00.000000Z',sequence:1,...more});
const STATE={goal:entry('g','Pay every creator.'),decisions:[entry('d','One provider <only>.')],facts:[entry('f','The hold was cleared.')],
  progress:entry('p','9 of 14 paid.',{created_at:'2026-11-15T09:00:00Z'}),
  questions:[{id:'q1',text:'Dollars or local currency?',blocking:true,raised_by:'coordinator'},{id:'q2',text:'Which month next?',blocking:false,raised_by:'owner'}]};
const DATA={item:{type:'task',id:'t1',project_id:null},title:'Pay creators',revision:7,state:STATE,further:{}};
const HISTORY={entries:[
  {id:'a',sequence:1,action:'add',kind:'decision',text:'Old way.',created_at:'2026-11-13T10:00:00Z',removed_by:'r',sources:[{quote:'Do it <the new> way.',ref:'thread:3'}],refs:[]},
  {id:'r',sequence:2,action:'remove',kind:'decision',text:'Replaced.',created_at:'2026-11-14T10:00:00Z',removes_id:'a',sources:[],refs:[]},
  {id:'b',sequence:3,action:'add',kind:'fact',text:'Kept fact.',created_at:'2026-11-15T10:00:00Z',sources:[],refs:[]}],
  links:{subtasks:[{type:'task',id:'t2',project_id:null,title:'Pay <A>',status:'open'}],approvals:[{type:'signoff',id:'s1',title:'Approve batch',state:'pending'}],reports:[]},next_cursor:null};

test('the record reader owns the timeline: a Global Task is read with an explicit null project, and a thread carries no timeline',()=>{
  const reader=read('record-workspace.js');
  assert.match(reader,/type: 'task', id: source\.id, project_id: source\.project_id \?\? null/);
  assert.match(reader,/item\.timeline\.refresh\(\)/);
  assert.equal(/timelinePanel/.test(read('conversation.js')),false);
});
const settle=()=>new Promise(resolve=>setImmediate(resolve));
test('open questions are question Signoffs in the sign-off strip, with their own icon and no separate card',()=>{
  const queue=read('attention-queue.js'),signoffs=read('signoffs.js'),workspace=read('record-workspace.js');
  assert.doesNotMatch(queue,/timeline_questions_list|agentQuestionOpen|data-question-key/);
  assert.match(queue,/const askKind=s=>s\.asks===true \? 'question'/);assert.match(queue,/const asks=s=>!!askKind\(s\);/);
  assert.match(queue,/toRead\(s\) \? 'read' : isDeltaProposal\(s\) \? 'learning' : asks\(s\) \? askKind\(s\)/);assert.match(queue,/kind==='question' \? '<text [^']*font-weight="600"[^']*>\?<\/text>'/);assert.match(queue,/request:'M12 20a8 8/); assert.match(queue,/s\.operation_name==='timeline_file' && timelineIcon\(\)\)/);assert.match(queue,/T_VIEW_ICON\.timeline/);
  assert.match(signoffs,/function sgIsAsk\(s\) \{ return s\.category === 'input_request' && \['question', 'request'\]\.includes\(s\.input\?\.kind\); \}/);
  assert.match(signoffs,/sgIsAsk\(s\) \? 'Send' :/);assert.doesNotMatch(signoffs,/Clear selection/);
  assert.doesNotMatch(workspace,/record\.question|openThread:/);
  assert.equal(fs.existsSync(require.resolve('../index.html').replace('index.html','js/agent-questions.js')),false);
});
test('the pane has no separate questions view, and the journal is wired',()=>{
  const pane=read('agentpane.js'),globalChat=read('global-chat.js'),reader=read('record-workspace.js');
  assert.doesNotMatch(pane,/"questions"/);assert.doesNotMatch(pane,/agentQuestionsMount|agentQuestionsTick/);
  assert.match(reader,/timelineJournalMount\(item\.timelineHost\.querySelector\('\.agent-timeline'\)/);assert.match(reader,/history: true, limit: 50/);
  assert.doesNotMatch(globalChat,/globalTimelineBlockMount\(/);assert.equal(fs.readFileSync(require.resolve('../js/workflow-panel.js'),'utf8').includes('globalTimelineBlockMount'),false);
  const html=fs.readFileSync(require.resolve('../index.html'),'utf8');
  for(const asset of ['/js/timeline-panel.js','/css/agent-timeline.css'])assert.ok(html.includes(asset),asset);
  assert.equal(html.includes('/js/agent-questions.js'),false);
});

// The journal: the reader's Timeline pane, in the look of the rail Timeline page.
const JOURNAL={...DATA,...HISTORY,state:{...STATE,questions:[{id:'q1',text:'Dollars or <local>?',blocking:true,created_at:'2026-11-16T08:00:00Z'},{id:'q2',text:'Older question, no date.',blocking:false}]},
  closed_questions:[{id:'q0',text:'Which month?',state:'answered',answer_entry_id:'b',closed_at:'2026-11-15T10:00:00Z'},{id:'q9',text:'Which bank?',state:'dropped',closed_at:'2026-11-12T10:00:00Z'}]};
test('the journal lists entries and questions newest first, folds a removal into the entry it removed, and drops no text',()=>{
  const {api}=load();
  const rows=api.timelineJournalRows(JOURNAL);
  assert.deepEqual(JSON.parse(JSON.stringify(rows.map(row=>row.text))),['Older question, no date.','Dollars or <local>?','Kept fact.','Which month?','Old way.','Which bank?']);
  assert.deepEqual(JSON.parse(JSON.stringify(rows.map(row=>row.meta))),[['Open question'],['Open question','Blocks work'],['Fact'],['Question answered'],['Decision','Removed 14 Nov: Replaced.'],['Question dropped']]);
  const old=rows.find(row=>row.text==='Old way.');assert.equal(old.struck,true);assert.deepEqual(JSON.parse(JSON.stringify(old.quotes)),['Do it <the new> way.']);
  assert.deepEqual(JSON.parse(JSON.stringify(rows.find(row=>row.text==='Which month?').notes)),['Kept fact.']);
  // A removal whose target is not among the entries stays a row of its own.
  const orphan=api.timelineJournalRows({entries:[HISTORY.entries[1]]});
  assert.deepEqual(JSON.parse(JSON.stringify(orphan.map(row=>[row.text,row.meta]))),[['Removed an earlier entry: Replaced.',['Removed']]]);
  assert.equal(api.timelineJournalRows(null).length,0);
});
test('a journal row uses the rail Timeline markup: time, text, meta, and the quoted words behind the chevron, all escaped',()=>{
  const {api}=load({AGENT_TIMELINE_CHEVRON:'<svg data-chevron></svg>'});
  const [plain,,,,struck]=api.timelineJournalRows(JOURNAL).map(api.timelineJournalRow);
  assert.match(plain,/^<li class="agent-timeline-row" data-entry-id="q:q2"><time><\/time><div class="agent-timeline-copy"><p class="agent-timeline-text">Older question, no date\.<\/p><p class="agent-timeline-meta">Open question<\/p><\/div><\/li>$/);
  assert.ok(struck.includes('<time datetime="2026-11-13T10:00:00Z">13 Nov</time>'));
  assert.ok(struck.includes('<details class="agent-timeline-entry"><summary><div class="agent-timeline-copy"><p class="agent-timeline-text"><s>Old way.</s></p><p class="agent-timeline-meta">Decision · Removed 14 Nov: Replaced.</p></div><span class="agent-timeline-expand"><svg data-chevron></svg></span></summary>'));
  assert.ok(struck.includes('<div class="agent-timeline-evidence" aria-label="Evidence"><p>“Do it &lt;the new&gt; way.”</p></div>'));
  // With the dashboard's clock helpers the time reads as it does on the rail Timeline page.
  const clock=load({acOccurred:a=>`${a.occurred.date||'Undated'} · ${a.occurred.precision||''}`,sjDate:s=>String(s).slice(0,10)}).api;
  assert.ok(clock.timelineJournalRow(clock.timelineJournalRows(JOURNAL)[4]).includes('>2026-11-13 · instant</time>'));
  assert.ok(clock.timelineJournalRow(clock.timelineJournalRows(JOURNAL)[0]).includes('<time>Undated · </time>'));
});
function journalHost() {
  const node=()=>({hidden:false,textContent:'',innerHTML:'',querySelector(){return node();},querySelectorAll(){return [];}});
  const parts={'[data-status]':node(),'.agent-timeline-caption':node(),'.agent-timeline-error':node(),'.agent-timeline-empty':node(),ol:node()};const alert=node();parts['.agent-timeline-error'].querySelector=()=>alert;
  return {parts,alert,handlers:{},innerHTML:'',querySelector(sel){return parts[sel];},addEventListener(type,fn){this.handlers[type]=fn;},replaceChildren(){this.innerHTML='';}};
}
test('a server that pages oldest first is read to the end before the journal paints; it counts its rows, and a failed read offers Retry',async()=>{
  const {api}=load();
  const el=journalHost(),calls=[];let fail=false;
  const journal=api.timelineJournalMount(el,{read:async args=>{calls.push(args);if(fail)throw new Error('boom');
    return args.cursor?{entries:[HISTORY.entries[2]],next_cursor:null}:{...JOURNAL,entries:HISTORY.entries.slice(0,2),next_cursor:'2'};}});
  assert.ok(el.innerHTML.includes('class="agent-timeline-caption"'));assert.ok(el.innerHTML.includes('class="agent-timeline-list"'));
  await journal.refresh();
  assert.deepEqual(JSON.parse(JSON.stringify(calls)),[{newest:true},{cursor:'2'}]);
  assert.equal(el.parts['[data-status]'].textContent,'6 entries');assert.ok(el.parts.ol.innerHTML.includes('Kept fact.'));assert.equal(el.parts['.agent-timeline-error'].hidden,true);assert.equal(el.parts['.agent-timeline-empty'].hidden,true);assert.equal(el.parts['.agent-timeline-caption'].hidden,false);
  fail=true;await journal.refresh();
  assert.equal(el.parts.ol.innerHTML,'');assert.equal(el.parts['.agent-timeline-error'].hidden,false);assert.equal(el.parts['.agent-timeline-empty'].hidden,true);assert.equal(el.alert.textContent,"Couldn't load the timeline. Try again");
  fail=false;el.handlers.click({target:{closest:sel=>sel==='[data-retry]'?{}:null}});await settle();await settle();
  assert.equal(el.parts['.agent-timeline-error'].hidden,true);assert.equal(el.parts['[data-status]'].textContent,'6 entries');
  const empty=journalHost(),none=api.timelineJournalMount(empty,{read:async()=>({...DATA,state:{goal:null,decisions:[],facts:[],progress:null,questions:[]},entries:[],next_cursor:null})});
  await none.refresh();
  // An empty timeline says so in its own line; the count line is hidden.
  assert.ok(empty.innerHTML.includes('This timeline is empty. Ordubashy has not filed anything here yet.'));
  assert.equal(empty.parts['.agent-timeline-empty'].hidden,false);assert.equal(empty.parts['.agent-timeline-caption'].hidden,true);assert.equal(empty.parts.ol.hidden,true);assert.equal(empty.parts['[data-status]'].textContent,'');
  journal.dispose();assert.equal(el.innerHTML,'');
});
test('newest page first: it is painted at once, older pages only ever add below it, and what is not settled yet waits',async()=>{
  const {api}=load(),el=journalHost(),calls=[],pages=[];
  el.parts.ol.insertAdjacentHTML=(where,html)=>{assert.equal(where,'beforeend');el.parts.ol.innerHTML+=html;};
  const at=day=>`2026-11-${day}T10:00:00Z`,add=(id,day,more={})=>({id,action:'add',kind:'fact',text:`Text ${id}`,created_at:at(day),sources:[],refs:[],...more});
  const first={entries:[add('d',14),{id:'r',action:'remove',removes_id:'b',text:'Wrong.',created_at:at(15),sources:[]},add('e',16)],newest:true,next_cursor:'14',state:{questions:[]},
    closed_questions:[{id:'q',text:'Old question',state:'dropped',closed_at:at(12)}]};
  const journal=api.timelineJournalMount(el,{read:args=>{calls.push(JSON.parse(JSON.stringify(args)));return new Promise((resolve,reject)=>pages.push({resolve,reject}));}});
  const ids=()=>[...el.parts.ol.innerHTML.matchAll(/data-entry-id="([^"]+)"/g)].map(m=>m[1]);
  const shown=journal.refresh();pages[0].resolve(first);await shown;await settle();
  assert.deepEqual(ids(),['e','d']);assert.equal(el.parts['[data-status]'].textContent,'','no count while entries are missing');
  const before=el.parts.ol.innerHTML;pages[1].resolve({entries:[add('b',11,{removed_by:'r'}),add('c',13)],newest:true,next_cursor:'11'});await settle();
  assert.deepEqual(ids(),['e','d','c','q:q','b']);assert.ok(el.parts.ol.innerHTML.startsWith(before));
  pages[2].resolve({entries:[add('a',10)],newest:true,next_cursor:null});await settle();
  assert.deepEqual(ids(),['e','d','c','q:q','b','a']);assert.equal(el.parts['[data-status]'].textContent,'6 entries');
  assert.deepEqual(calls,[{newest:true},{cursor:'14',newest:true},{cursor:'11',newest:true}]);
  // Read again after a new entry: nothing on the screen goes away while the older pages are on their way.
  const again=journal.refresh();pages[3].resolve({...first,entries:[...first.entries,add('f',17)]});await settle();assert.equal(ids().length,6);
  pages[4].resolve({entries:[add('a',10),add('b',11,{removed_by:'r'}),add('c',13)],newest:true,next_cursor:null});await again;
  assert.deepEqual(ids(),['f','e','d','c','q:q','b','a']);
});
test('the journal merges extra dated rows into the newest-first list and counts them; a click or Enter opens one, a failed extra read changes nothing',async()=>{
  const {api}=load();
  const el=journalHost(),opened=[];let failExtra=false;
  const extra=[{id:'signoff:s1',at:'2026-11-14T10:00:00Z',text:'Approve <batch>',meta:['Signoff · pending'],quotes:[],item:{id:'s1'}}];
  const journal=api.timelineJournalMount(el,{read:async()=>({...JOURNAL,entries:HISTORY.entries.slice(0,2),next_cursor:null}),
    extra:async()=>{if(failExtra)throw new Error('down');return extra;},open:row=>opened.push(row.item.id)});
  await journal.refresh();
  const html=el.parts.ol.innerHTML;
  assert.equal(el.parts['[data-status]'].textContent,'6 entries');
  assert.ok(html.includes('data-entry-id="signoff:s1"'));assert.ok(html.includes('data-tl-open="signoff:s1"'));
  assert.ok(html.includes('Approve &lt;batch&gt;'));assert.ok(html.includes('Signoff · pending'));
  assert.ok(html.indexOf('signoff:s1')>html.indexOf('Kept fact.'),'placed by its date among the journal rows');
  el.handlers.click({target:{closest:sel=>sel==='[data-tl-open]'?{dataset:{tlOpen:'signoff:s1'}}:null}});
  el.handlers.keydown({key:'Enter',preventDefault(){},target:{closest:sel=>sel==='[data-tl-open]'?{dataset:{tlOpen:'signoff:s1'}}:null}});
  assert.deepEqual(opened,['s1','s1']);
  failExtra=true;await journal.refresh();
  assert.equal(el.parts['[data-status]'].textContent,'5 entries');assert.equal(el.parts['.agent-timeline-error'].hidden,true);
  // Without ``extra`` a row is not a link.
  assert.equal(api.timelineJournalRows(JOURNAL).map(api.timelineJournalRow).join('').includes('data-tl-open'),false);
});

test('signoff and action rows carry their section icon on the rail; journal rows keep the dot',()=>{
  const {api}=load({T_VIEW_ICON:{signoffs:'<svg data-i="signoffs"></svg>',actions:'<svg data-i="actions"></svg>'}});
  const mk=kind=>api.timelineJournalRow({id:kind+':1',at:'2026-11-13T10:00:00Z',text:'T',meta:['M'],kind,open:true});
  const signoff=mk('signoff'),action=mk('action');
  assert.ok(signoff.includes('data-kind="signoff"')&&signoff.includes('class="agent-timeline-kind"')&&signoff.includes('data-i="signoffs"'));
  assert.ok(action.includes('data-kind="action"')&&action.includes('data-i="actions"'));
  assert.ok(action.includes('data-tl-open="action:1"'));
  const [plain]=api.timelineJournalRows(JOURNAL).map(api.timelineJournalRow);
  assert.equal(plain.includes('agent-timeline-kind'),false);assert.equal(plain.includes('data-kind'),false);
  assert.equal(api.timelineJournalRow({id:'x',text:'T',kind:'other'}).includes('agent-timeline-kind'),false);
});
