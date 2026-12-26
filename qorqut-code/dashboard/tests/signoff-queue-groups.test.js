'use strict';
// node --test qorqut-code/dashboard/tests/signoff-queue-groups.test.js
// Every kind of pending Signoff collapses into one queue chip, with a count; only a lone timeline filing keeps a chip of its own.
const {test}=require('node:test'), assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm'), path=require('node:path');
const tick=async()=>{for(let i=0;i<6;i++)await new Promise(resolve=>setImmediate(resolve));};
const at=n=>new Date(1_700_000_000_000+n*1000).toISOString();
const sig=(id,extra,n=0)=>({id,title:id,state:'pending',operation_name:'x',proposal_revision:1,payload_hash:'h'+id,created_at:at(n),...extra});
// The frozen preview of a message (who it goes to, its text) and of a session start (what it is for).
const preview=(type,fields,extra={})=>({changes:[{kind:'structured',resource:{resource_type:type},fields:Object.entries(fields).map(([path,after])=>({path,after}))}],effects:[],...extra});
const said=(fields={})=>({preview:preview('whatsapp_account',{chat_id:'c',text:'hi',...fields})});
const kinds={
  browser:(id,n)=>sig(id,{asks:'browser_action'},n), message:(id,n)=>sig(id,{operation_name:'telegram_send',...said()},n),
  email:(id,n)=>sig(id,{operation_name:'email_send'},n), learning:(id,n)=>sig(id,{asks:'request',request_key:'agentic-delta-proposal:p:1'},n),
  read:(id,n)=>sig(id,{to_read:true},n), approval:(id,n)=>sig(id,{},n), preference:(id,n)=>sig(id,{operation_name:'preference_set'},n), calendar:(id,n)=>sig(id,{operation_name:'calendar_event_invite'},n), filing:(id,n)=>sig(id,{operation_name:'timeline_file'},n),
  // A listed Signoff carries the input form, not a queue row's ``asks``: a question, or a historical brief_submit input request.
  question:(id,n)=>sig(id,{category:'input_request',operation_name:'signoffs_input_create',input:{kind:'question'}},n),
  historicalBrief:(id,n)=>sig(id,{category:'input_request',operation_name:'brief_submit',input:{kind:'request'}},n)};
function rig(list,extra={}){
  let rows=list;const posts=[],urls=[],opened=[],viewed=new Set(),state={handles:[]};
  const key=s=>`signoff:${s.id}:1:h${s.id}`;
  const queue=()=>({items:rows.filter(s=>!viewed.has(key(s))).map(s=>({id:key(s),kind:'signoff',signoff_id:s.id,viewed_ids:[key(s)]}))});
  const host={isConnected:true,innerHTML:'',hidden:false,listeners:{},contains:()=>true,addEventListener(t,fn){this.listeners[t]=fn;},removeEventListener(){},
    // aria-current marks, keyed like chipKey, for the chips in the markup
    currents:new Set(),querySelectorAll(){return [...this.innerHTML.matchAll(/data-signoff-(group|key)="([^"]+)"/g)].map(([,t,v])=>{
      const id=t==='group'?`group:${v}`:`signoff:${v}`,host=this;return {dataset:t==='group'?{signoffGroup:v}:{signoffKey:v},setAttribute(){host.currents.add(id);},removeAttribute(){host.currents.delete(id);}};});}};
  // A small fake Focus surface: opening replaces (disposes) the current one, as the real surface does.
  let current=null;const surfaces=[],focus={id:null,focused:null};
  const makeSurface=title=>{current?.close();const cleanups=[];const sf={title,actions:[],cleanups,closed:false,box:null,listeners:{},
    isCurrent:()=>current===sf,setTitle(t){sf.title=t;},addHeaderAction(n){sf.actions.push(n);},setBeforeLeave(){},onDispose(fn){cleanups.push(fn);},
    close:async()=>{if(current!==sf)return false;current=null;sf.closed=true;cleanups.forEach(fn=>fn());return true;}};current=sf;surfaces.push(sf);return sf;};
  const focusExpansion={open:async spec=>{const sf=makeSurface(spec.title);const rowsOf=()=>[...(sf.box.innerHTML.matchAll(/data-queue-id="([^"]+)"/g))].map(m=>({dataset:{queueId:m[1]},focus(){focus.focused=m[1];}}));
    sf.box={innerHTML:'',contains:()=>true,addEventListener(t,fn){sf.listeners[t]=fn;},querySelectorAll:()=>rowsOf()};spec.mount(sf.box,sf);return sf;}};
  const context={document:{addEventListener(){},hidden:false,get activeElement(){return focus.id?{dataset:{queueId:focus.id}}:null;},
      createElement:()=>({listeners:{},attributes:{},setAttribute(name,value){this.attributes[name]=value;},addEventListener(t,fn){this.listeners[t]=fn;}})},window:{addEventListener(){},focusExpansion},remAttempts:new Map(),remVerifiedOwner:async()=> 'owner',
    api:async url=>url.startsWith('/root/signoffs')?{items:rows.map(s=>({...s})),next_cursor:null}:queue(),
    post:async(url,change)=>{urls.push(url);posts.push(JSON.parse(JSON.stringify(change)));(change.viewed||[]).forEach(id=>viewed.add(id));(change.unviewed||[]).forEach(id=>viewed.delete(id));return queue();},
    AbortController,coreData:x=>x,esc:String,sgReadSignoff:async(base,id)=>({...rows.find(s=>s.id===id),status_revision:3,review_project_id:null}),newRequestId:()=>'key-1',URLSearchParams,setTimeout:()=>0,clearTimeout(){},accessLost:()=>false,say(){},Date,Promise,Map,Set,...extra};
  vm.createContext(context);vm.runInContext(fs.readFileSync(path.join(__dirname,'../js/attention-queue.js'),'utf8')+'\nthis.queue=attentionQueue;',context);
  const opener=(item,hooks)=>{opened.push(item.id);const handle=makeSurface(item.title);state.handles.push({handle,hooks});return handle;};
  const dispose=context.queue.mountSignoffs(host,null,opener);
  const listSf=()=>current?.box?current:null;
  return {host,context,posts,urls,opened,state,viewed,surfaces,focus,list:listSf,current:()=>current,
    rows:()=>[...(listSf()?.box.innerHTML.matchAll(/<button[^>]*data-queue-id="([^"]+)"[^>]*>/g)||[])].map(m=>m[1]),
    row:id=>listSf()?.box.innerHTML.match(new RegExp(`<button[^>]*data-queue-id="${id}"[^>]*>.*?</button>`))?.[0],
    clickRow:async id=>{listSf().listeners.click({target:{closest:s=>s==='[data-queue-id]'?{dataset:{queueId:id}}:null}});await tick();},
    clickApprove:async(id,more={})=>{const seen=listSf().box.innerHTML.match(new RegExp(`data-approve-id="${id}"[^>]*data-seen="([^"]*)"`))?.[1];
      listSf().listeners.click({target:{closest:s=>s==='[data-approve-id]'?{dataset:{approveId:id,seen,...more}}:null}});await tick();},
    rightClickRow:id=>{const e={target:{closest:s=>s==='[data-queue-id]'?{dataset:{queueId:id}}:null},preventDefault(){this.prevented=true;}};listSf().listeners.contextmenu(e);return e;},
    currentGroups:()=>[...host.currents].filter(k=>k.startsWith('group:')).map(k=>k.slice(6)),set:next=>{rows=next;},dispose,
    chips:()=>[...host.innerHTML.matchAll(/<button type="button" class="focus-signoff-chip[^"]*"([^>]*)>/g)].map(m=>m[1]),
    group:kind=>host.innerHTML.match(new RegExp(`<button[^>]*data-signoff-group="${kind}"[^>]*>.*?</button>`))?.[0],
    click:async target=>{const chip={dataset:target,closest:s=>s.includes(Object.keys(target)[0]==='signoffGroup'?'[data-signoff-group]':'[data-signoff-key]')?chip:null};host.listeners.click({target:chip,currentTarget:host});await tick();},
    rightClick:target=>{const chip={dataset:target,closest:s=>s.includes(Object.keys(target)[0]==='signoffGroup'?'[data-signoff-group]':'[data-signoff-key]')?chip:null};const e={target:chip,currentTarget:host,preventDefault(){this.prevented=true;}};host.listeners.contextmenu(e);return e;}};
}

test('every kind is one chip with its count (even one), in the fixed order; no Signoff has a chip of its own', async()=>{
  const r=rig([kinds.read('r1',1),kinds.email('e1',2),kinds.question('q1',3),kinds.message('m1',4),kinds.message('m2',5),kinds.approval('a1',6),kinds.approval('a2',12),kinds.preference('ru1',13),kinds.preference('ru2',14),kinds.calendar('c1',15),
    kinds.learning('l1',7),kinds.browser('b1',8),kinds.browser('b2',9),kinds.browser('b3',10),kinds.historicalBrief('br1',11)]);
  await tick();await tick();
  const order=r.chips().map(c=>c.match(/data-signoff-(?:group|key)="([^"]+)"/)[1]);
  assert.deepEqual(order,['approval','calendar','request','preference','browser','message','email','learning','read','question']);
  for(const [kind,count] of [['approval',2],['calendar',1],['request',1],['preference',2],['browser',3],['message',2],['email',1],['learning',1],['read',1],['question',1]]){
    const chip=r.group(kind);assert.ok(chip,kind);
    assert.match(chip,new RegExp(`<span class="focus-group-count">${count}</span>`));
    assert.match(chip,new RegExp(`aria-label="[^"]*· ${count}[ "·]`));
  }
  assert.match(r.group('approval'),/aria-label="Signoffs · 2/);assert.match(r.group('request'),/aria-label="Requests · 1/);assert.match(r.group('preference'),/aria-label="Preferences · 2/);
  assert.match(r.group('calendar'),/aria-label="Calendar events · 1/);assert.match(r.group('calendar'),/data-signoff-kind="calendar"/);
  assert.match(r.group('browser'),/aria-label="Browser actions · 3/);assert.match(r.group('read'),/title="To read \(1\)/);
  assert.match(r.group('question'),/aria-label="Questions · 1/);assert.equal(r.group('brief'),undefined);
  assert.doesNotMatch(r.host.innerHTML,/data-signoff-key=/);
  r.dispose();
});

test('questions stack into one "?" chip, apart from a historical brief_submit input request, which is a Request', async()=>{
  const r=rig([kinds.question('q1',1),kinds.historicalBrief('br1',2),kinds.question('q2',3)]);await tick();await tick();
  const questions=r.group('question');
  assert.ok(questions);assert.equal(r.group('brief'),undefined);
  assert.match(questions,/data-signoff-kind="question"/);assert.match(questions,/>\?<\/text>/);
  assert.match(questions,/focus-group-count">2</);assert.match(questions,/aria-label="Questions · 2/);
  const hist=r.group('request');
  assert.ok(hist,'historical brief stays apart from the questions');
  assert.match(hist,/aria-label="Requests · 1/);assert.match(hist,/data-signoff-kind="request"/);
  assert.doesNotMatch(r.host.innerHTML,/focus-queue-copy|Copy for Expert/);
  // Opening the question chip reaches every question, and nothing of the request chip.
  await r.click({signoffGroup:'question'});
  assert.equal(r.current().title,'Questions · 2');assert.deepEqual(r.rows(),['q1','q2']);
  assert.doesNotMatch(r.list().box.innerHTML,/br\d/);
  await r.clickRow('q2');assert.deepEqual(r.opened,['q2']);
  assert.equal(r.current().actions[0].attributes['aria-label'],'Back to Questions');assert.match(r.current().actions[0].innerHTML,/<span>Questions<\/span>$/);
  r.current().actions[0].listeners.click();await tick();await tick();
  assert.equal(r.current().title,'Questions · 2');
  r.dispose();
});

test('the question stack carries the attention the group has always shown: read all, blocking if any, unsaved if any', async()=>{
  const r=rig([kinds.question('q1',1),{...kinds.question('q2',2),attention:{blocking:true}}]);await tick();await tick();
  assert.match(r.group('question'),/data-unread="true"/);assert.match(r.group('question'),/data-blocking="true"/);
  r.rightClick({signoffGroup:'question'});await tick();await tick();
  assert.match(r.group('question'),/data-unread="false"/);assert.doesNotMatch(r.group('question'),/· Unread/);
  assert.match(r.group('question'),/data-blocking="true"/,'marking read never clears the blocking frame');
  r.dispose();
});

test('a queue chip is absent with no Signoff of the kind, and the count follows the list', async()=>{
  const r=rig([kinds.message('m1',1),kinds.message('m2',2)]);await tick();await tick();
  assert.match(r.group('message'),/focus-group-count">2</);assert.equal(r.group('email'),undefined);
  r.set([kinds.message('m1',1)]);await r.context.queue.refreshSignoffs(false,['signoffs']);await tick();
  assert.match(r.group('message'),/focus-group-count">1</);
  r.set([]);await r.context.queue.refreshSignoffs(false,['signoffs']);await tick();
  assert.equal(r.group('message'),undefined);r.dispose();
});

test('the badge is unread when any Signoff in the queue is unread, seen when all are, and blocking when any is', async()=>{
  const r=rig([kinds.email('e1',1),kinds.email('e2',2),{...kinds.message('m1',3),attention:{blocking:true}}]);await tick();await tick();
  assert.match(r.group('email'),/data-unread="true"/);assert.match(r.group('email'),/· Unread/);assert.doesNotMatch(r.group('email'),/data-blocking/);
  assert.match(r.group('message'),/data-blocking="true"/);assert.match(r.group('message'),/· Blocking/);
  // The queue chip reads every Signoff in it, so its badge turns to seen.
  r.rightClick({signoffGroup:'email'});await tick();await tick();
  assert.match(r.group('email'),/data-unread="false"/);assert.doesNotMatch(r.group('email'),/· Unread/);
  r.dispose();
});

test('right-click on a queue chip marks every Signoff read when any is unread, otherwise every one unread', async()=>{
  const r=rig([kinds.email('e1',1),kinds.email('e2',2)]);await tick();await tick();
  assert.equal(r.rightClick({signoffGroup:'email'}).prevented,true);await tick();await tick();
  assert.deepEqual(r.posts.at(-1).viewed.filter(id=>id.startsWith('signoff:')),['signoff:e1:1:he1','signoff:e2:1:he2']);
  assert.match(r.group('email'),/data-unread="false"/);assert.match(r.group('email'),/Right-click to mark unread/);
  r.rightClick({signoffGroup:'email'});await tick();await tick();
  assert.deepEqual(r.posts.at(-1),{unviewed:['signoff:e1:1:he1','signoff:e2:1:he2']});
  assert.match(r.group('email'),/data-unread="true"/);
  r.dispose();
});

test('clicking a queue chip opens a list of the kind, oldest first, titled with the count; no Signoff opens', async()=>{
  const r=rig([kinds.approval('a1',0),kinds.message('m3',30),kinds.message('m1',10),kinds.message('m2',20),kinds.email('e1',5)]);await tick();await tick();
  await r.click({signoffGroup:'message'});
  assert.deepEqual(r.opened,[]);assert.equal(r.current().title,'Messages · 3');
  assert.deepEqual(r.rows(),['m1','m2','m3']);
  r.dispose();
});

test('a row shows the title, the unread dot and the blocking look; the aria-label carries all of it', async()=>{
  const r=rig([{...kinds.message('m1',10),title:'Reply to Ada',proposer_display_name:'Ordubashy',attention:{blocking:true}},{...kinds.message('m2',20),title:'Second',initiated_by_display_name:'Agent X'},kinds.message('m3',30)]);await tick();await tick();
  r.rightClick({signoffGroup:'message'});await tick();await tick();// all read
  r.rightClick({signoffGroup:'message'});await tick();await tick();// all unread again
  await r.click({signoffGroup:'message'});
  const m1=r.row('m1'),m2=r.row('m2'),m3=r.row('m3');
  assert.match(m1,/focus-queue-title">Reply to Ada</);assert.doesNotMatch(m1,/Ordubashy/);assert.match(m1,/data-blocking="true"/);assert.match(m1,/data-unread="true"/);assert.match(m1,/focus-queue-dot/);
  assert.match(m1,/aria-label="Message: Reply to Ada, To: c, hi, \d+d ago, Blocking, Unread"/);
  assert.match(m2,/aria-label="Message: Second, To: c, hi, \d+d ago, Unread"/);assert.doesNotMatch(m2,/data-blocking/);
  assert.match(m3,/aria-label="Message: m3, To: c, hi, \d+d ago, Unread"/);assert.match(m3,/focus-queue-meta">\d+d ago</);
  r.dispose();
});

test('a read Signoff has no unread dot', async()=>{
  const r=rig([kinds.email('e1',1),kinds.email('e2',2)]);await tick();await tick();
  r.rightClick({signoffGroup:'email'});await tick();await tick();
  await r.click({signoffGroup:'email'});
  assert.match(r.row('e1'),/data-unread="false"/);assert.doesNotMatch(r.row('e1'),/focus-queue-dot|Unread/);
  r.dispose();
});

test('the open list repaints in place: rows added and removed, the count follows, focus stays on a surviving row, and it closes when empty', async()=>{
  const r=rig([kinds.message('m1',10),kinds.message('m2',20)]);await tick();await tick();
  await r.click({signoffGroup:'message'});
  const sf=r.current();r.focus.id='m2';
  r.set([kinds.message('m1',10),kinds.message('m2',20),kinds.message('m0',5)]);await r.context.queue.refreshSignoffs(false,['signoffs']);await tick();
  assert.deepEqual(r.rows(),['m0','m1','m2']);assert.equal(sf.title,'Messages · 3');assert.equal(r.focus.focused,'m2');
  r.set([kinds.message('m2',20)]);await r.context.queue.refreshSignoffs(false,['signoffs']);await tick();
  assert.deepEqual(r.rows(),['m2']);assert.equal(sf.title,'Messages · 1');assert.equal(r.current(),sf,'the same surface is repainted, not reopened');
  r.set([]);await r.context.queue.refreshSignoffs(false,['signoffs']);await tick();
  assert.equal(sf.closed,true);assert.equal(r.current(),null);
  r.dispose();
});

test('the queue chip is current while its list is open; clicking it again closes the list; another chip replaces it', async()=>{
  const r=rig([kinds.message('m1',1),kinds.message('m2',3),kinds.email('e1',2),kinds.email('e2',4)]);await tick();await tick();
  const currentChips=()=>r.currentGroups();
  await r.click({signoffGroup:'message'});
  assert.deepEqual(currentChips(),['message']);
  const first=r.current();await r.click({signoffGroup:'message'});
  assert.equal(first.closed,true,'the chip closes its own list');assert.equal(r.surfaces.length,1);assert.deepEqual(currentChips(),[]);
  await r.click({signoffGroup:'message'});const again=r.current();assert.equal(r.surfaces.length,2);assert.deepEqual(currentChips(),['message']);
  await r.click({signoffGroup:'email'});
  assert.equal(again.closed,true);
  assert.equal(r.current().title,'Emails · 2');assert.deepEqual(currentChips(),['email']);
  r.current().close();await tick();assert.deepEqual(currentChips(),[],'closing the list clears the current mark');
  r.dispose();
});

test('a row opens that Signoff; the queue chip stays current; the back action reopens the list', async()=>{
  const r=rig([kinds.message('m1',10),kinds.message('m2',20)]);await tick();await tick();
  await r.click({signoffGroup:'message'});const list=r.current();
  await r.clickRow('m2');
  assert.deepEqual(r.opened,['m2']);assert.equal(list.closed,true);assert.deepEqual(r.currentGroups(),['message']);
  const view=r.current();assert.equal(view.actions.length,1);
  const back=view.actions[0];assert.equal(back.attributes['aria-label'],'Back to Messages');assert.match(back.innerHTML,/<span>Messages<\/span>$/);assert.equal(back.type,'button');
  back.listeners.click();await tick();await tick();
  assert.equal(r.current().title,'Messages · 2');assert.deepEqual(r.rows(),['m1','m2']);
  r.dispose();
});

test('deciding a Signoff opens the next one of the same kind; deciding the last one opens nothing', async()=>{
  const r=rig([kinds.approval('a1',0),kinds.message('m1',10),kinds.message('m2',20),kinds.email('e1',30)]);await tick();await tick();
  await r.click({signoffGroup:'message'});await r.clickRow('m1');
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  assert.deepEqual(r.opened,['m1','m2'],'the next message opens at once: none is older, so the newest left');
  assert.equal(r.current().actions.length,1,'with the back button to the list');
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  assert.equal(r.current(),null,'with none left, Focus (the notes) shows');assert.deepEqual(r.opened,['m1','m2'],'it does not move on to another kind');
  assert.equal(r.group('message'),undefined);assert.ok(r.group('email'));
  r.dispose();
});

test('closing the newest of a kind opens the next most recent one, not the oldest', async()=>{
  const r=rig([kinds.message('m1',10),kinds.message('m2',20),kinds.message('m3',30)]);await tick();await tick();
  await r.click({signoffGroup:'message'});await r.clickRow('m3');
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  assert.deepEqual(r.opened,['m3','m2']);
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  assert.deepEqual(r.opened,['m3','m2','m1']);
  r.dispose();
});

test('a grouped Signoff reached another way also steps to the next of its kind when it is decided', async()=>{
  const r=rig([kinds.approval('a1',0),kinds.email('e1',10),kinds.email('e2',20)]);await tick();await tick();
  await r.click({signoffKey:'e1'});assert.deepEqual(r.opened,['e1']);
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  assert.deepEqual(r.opened,['e1','e2']);
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  assert.equal(r.current(),null);
  r.dispose();
});

test('plain approvals open from their list, step among themselves, and wear the clipboard with an Expert message first', async()=>{
  const r=rig([sig('x1',{operation_name:'expert_message_send'},0),kinds.approval('a1',1),kinds.approval('a2',2),kinds.message('m1',3),kinds.question('q1',4)]);await tick();await tick();
  assert.match(r.group('approval'),/data-signoff-kind="approval"/);assert.match(r.group('approval'),/focus-group-count">3</);
  await r.click({signoffGroup:'approval'});
  assert.equal(r.current().title,'Signoffs · 3');assert.deepEqual(r.rows(),['x1','a1','a2']);
  assert.match(r.row('x1'),/data-signoff-kind="expert"/);assert.match(r.row('a1'),/aria-label="Signoff: a1/);
  await r.clickRow('a2');
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  assert.deepEqual(r.opened,['a2','a1','x1'],'the message and the question are not stepped into');
  assert.equal(r.current(),null);
  r.dispose();
});

test('the filings chip carries its count, a top-right badge, and an unread mark', async()=>{
  const f=(id,n)=>sig(id,{operation_name:'timeline_file'},n);
  const r=rig([f('f1',1),f('f2',2)]);await tick();await tick();
  const chip=r.host.innerHTML.match(/<button[^>]*data-filings-group[^>]*>.*?<\/button>/)[0];
  assert.match(chip,/data-unread="true"/);assert.match(chip,/<span class="focus-filings-count">2<\/span>/);
  const css=fs.readFileSync(path.join(__dirname,'../css/agent-focus.css'),'utf8');
  assert.match(css,/\.focus-signoff-queue :is\(\.focus-group-count,\.focus-filings-count\)\{position:absolute;top:2px;right:2px\}/);
  // The count's line is as tall as its badge, so the number stands in the middle of it.
  assert.match(css,/\.focus-group-count,\.focus-filings-count\{[^}]*;height:18px;[^}]*font:600 var\(--text-xs\)\/18px /);
  r.dispose();
});

// Message and email rows show the recipient, read once per Signoff revision from its preview.
function recipientRig(list,recipientOf){
  const r=rig(list),reads=[],pending=[];let flight=0,peak=0;
  r.context.sgReadSignoff=(base,id)=>{reads.push({base,id});flight++;peak=Math.max(peak,flight);
    return new Promise((resolve,reject)=>pending.push({id,resolve:()=>{flight--;resolve({id});},fail:()=>{flight--;reject(new Error('x'));}}));};
  r.context.sgSignoffRecipient=read=>recipientOf[read.id]||'';
  return {...r,reads,pending,peak:()=>peak,settle:async(id,how='resolve')=>{pending.filter(p=>p.id===id).forEach(p=>p[how]());pending.splice(0,pending.length,...pending.filter(p=>p.id!==id));await tick();}};
}
const rowTitle=html=>html.match(/focus-queue-title">([^<]*)</)[1];
test('a list row shows the recipient once its read arrives, keeping the title in the label and the hover text', async()=>{
  const r=recipientRig([{...kinds.message('m1',1),title:'Send personal WhatsApp message',proposer_display_name:'Ordubashy',attention:{blocking:true}},kinds.email('e1',2),kinds.message('m2',3),kinds.email('e2',4)],
    {m1:'Dana Fielding',m2:'+15551234567',e1:'ivor@example.com +2',e2:'bo@example.com'});
  await tick();await tick();
  assert.equal(r.reads.length,0,'no reads for the chip row');
  await r.click({signoffGroup:'message'});
  assert.deepEqual(r.reads.map(x=>x.id).sort(),['m1','m2']);assert.equal(r.reads[0].base,'/root/signoffs');
  assert.equal(rowTitle(r.row('m1')),'Send personal WhatsApp message','title while the read is in flight');
  await r.settle('m1');await r.settle('m2');
  const m1=r.row('m1');assert.equal(rowTitle(m1),'Dana Fielding');assert.equal(rowTitle(r.row('m2')),'+15551234567');
  assert.match(m1,/aria-label="Message to Dana Fielding: Send personal WhatsApp message, \d+d ago, Blocking, Unread"/);
  assert.match(m1,/ title="Send personal WhatsApp message">/);assert.match(m1,/focus-queue-meta">\d+d ago</);
  assert.equal(r.reads.length,2);
  await r.current().close();await r.click({signoffGroup:'email'});
  assert.deepEqual(r.reads.map(x=>x.id),['m1','m2','e1','e2']);await r.settle('e1');
  assert.equal(rowTitle(r.row('e1')),'ivor@example.com +2');assert.match(r.row('e1'),/aria-label="Email to ivor@example.com \+2: e1, \d+d ago, Unread"/);
  r.dispose();
});
test('an unknown recipient or a failed read leaves the title, and is not retried; reopening and repainting read nothing more', async()=>{
  const r=recipientRig([kinds.message('m1',1),kinds.message('m2',2),kinds.message('m3',3)],{m1:'Ada'});
  await tick();await r.click({signoffGroup:'message'});
  await r.settle('m1');await r.settle('m2');await r.settle('m3','fail');
  assert.equal(rowTitle(r.row('m1')),'Ada');assert.equal(rowTitle(r.row('m2')),'m2');assert.equal(rowTitle(r.row('m3')),'m3');
  assert.match(r.row('m3'),/aria-label="Message: m3, \d+d ago, Unread"/);
  await r.context.queue.refreshSignoffs(false,['signoffs']);await tick();
  await r.current().close();await r.click({signoffGroup:'message'});await tick();
  assert.equal(r.reads.length,3);assert.equal(r.pending.length,0);
  r.dispose();
});
test('a new revision is read again; at most four reads run at once; other kinds never read', async()=>{
  const many=[1,2,3,4,5,6].map(n=>kinds.message('m'+n,n));
  const r=recipientRig([...many,kinds.browser('b1',7),kinds.read('r1',8),kinds.learning('l1',9)],{m1:'A',m2:'B',m3:'C',m4:'D',m5:'E',m6:'F'});
  await tick();await r.click({signoffGroup:'message'});
  assert.equal(r.reads.length,4);await r.settle('m1');assert.equal(r.reads.length,5);assert.equal(r.peak(),4);
  for(const id of ['m2','m3','m4','m5','m6'])await r.settle(id);
  assert.equal(r.reads.length,6);assert.equal(r.peak(),4);
  r.set([{...kinds.message('m1',1),proposal_revision:2},...many.slice(1)]);await r.context.queue.refreshSignoffs(false,['signoffs']);await tick();
  assert.equal(r.reads.filter(x=>x.id==='m1').length,2);assert.equal(r.reads.length,7);
  for(const kind of ['browser','learning','read']){await r.current()?.close();await r.click({signoffGroup:kind});await tick();}
  assert.equal(r.reads.length,7);
  r.dispose();
});
test('without the Signoff reader loaded, rows keep their titles and nothing is read', async()=>{
  const r=rig([kinds.message('m1',1),kinds.message('m2',2)]);await tick();await r.click({signoffGroup:'message'});
  assert.equal(rowTitle(r.row('m1')),'m1');r.dispose();
});

test('a queue of one opens its only Signoff at once, with no list; two or more still open the list', async()=>{
  const r=rig([kinds.approval('a1',0),kinds.email('e1',10),kinds.message('m1',20),kinds.message('m2',30)]);await tick();await tick();
  await r.click({signoffGroup:'email'});
  assert.deepEqual(r.opened,['e1'],'the only email opens directly');
  assert.equal(r.list(),null,'no list was opened');
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  assert.equal(r.current(),null,'with none left Focus shows');
  await r.click({signoffGroup:'message'});
  assert.deepEqual(r.opened,['e1'],'two messages: the list opens, not a Signoff');assert.ok(r.list());
  r.dispose();
});

test('ages are compact: Just now, 5m ago, 3h ago, 2d ago, with no space before the unit', async()=>{
  const now=Date.now(),ago=ms=>new Date(now-ms).toISOString();
  const r=rig([{...kinds.message('a'),created_at:ago(20_000)},{...kinds.message('b'),created_at:ago(5*60_000+5000)},{...kinds.message('c'),created_at:ago(3*3600_000+60_000)},{...kinds.message('d'),created_at:ago(2*86400_000+60_000)}]);
  await tick();await tick();await r.click({signoffGroup:'message'});
  assert.match(r.row('a'),/focus-queue-meta">Just now</);assert.match(r.row('b'),/focus-queue-meta">5m ago</);
  assert.match(r.row('c'),/focus-queue-meta">3h ago</);assert.match(r.row('d'),/focus-queue-meta">2d ago</);
  r.dispose();
});

test('a message or email row has an Approve button for hover; other kinds have none; it approves the current revision', async()=>{
  const r=rig([kinds.message('m1',10),kinds.message('m2',20),kinds.browser('b1',30),kinds.browser('b2',40)]);await tick();await tick();
  await r.click({signoffGroup:'message'});
  assert.match(r.list().box.innerHTML,/<div class="focus-queue-item" data-approvable="true">[\s\S]*data-approve-id="m1"[^>]*>Approve<\/button>/);
  assert.equal([...r.list().box.innerHTML.matchAll(/data-approve-id=/g)].length,2);
  await r.clickApprove('m1');await tick();
  const at=r.urls.indexOf('/root/signoffs/m1/approve');assert.ok(at>=0,'posts the approval of that Signoff');
  assert.deepEqual(r.posts[at],{proposal_revision:1,payload_hash:'hm1',expected_status_revision:3,feedback:null,idempotency_key:'key-1'});
  assert.deepEqual(r.opened,[],'approving from the row does not open the Signoff');
  await r.click({signoffGroup:'browser'});
  assert.doesNotMatch(r.list().box.innerHTML,/data-approve-id|focus-queue-approve/);
  r.dispose();
});

test('a row shows who a message goes to, its files and how it begins; without all of that, or a card that could approve, it has no Approve button', async()=>{
  const r=rig([sig('m1',{operation_name:'telegram_send',...said({text:'Hello there,\nthe signed letter is attached.',file_name:'letter.pdf'})},1),
    sig('m2',{operation_name:'telegram_send',...said({text:''})},2),
    sig('m3',{operation_name:'slack_send',...said()},3),
    sig('m4',{operation_name:'agents_message_send',preview:{changes:[],effects:[]}},4)]);
  // m3's own card says its preview is not complete.
  r.context.window.signoffMessageRenderer=op=>op==='slack_send'?{message:true,preview:()=>({ok:false})}:undefined;
  await tick();await tick();await r.click({signoffGroup:'message'});await tick();
  // No name is known for this chat, so the title stays and the line says where it goes.
  assert.match(r.row('m1'),/focus-queue-title">m1<.*focus-queue-files">File: letter.pdf<.*focus-queue-marks">To: c<.*focus-queue-said">Hello there, the signed letter is attached.</);
  assert.match(r.row('m1'),/ title="m1\nTo: c\n/);
  assert.deepEqual([...r.list().box.innerHTML.matchAll(/data-approve-id="([^"]+)"/g)].map(m=>m[1]),['m1']);
  await r.clickRow('m2');assert.deepEqual(r.opened,['m2'],'a row without a button opens its card');
  r.dispose();
});

test('a Signoff that changed or was replaced since its row was painted is not approved: its card opens and the owner is told', async()=>{
  const shownWords=[],rows=[sig('m1',{operation_name:'telegram_send',...said()},1),sig('m2',{operation_name:'telegram_send',...said()},2),sig('m3',{operation_name:'telegram_send',...said()},3)];
  const r=rig(rows,{say:m=>shownWords.push(m)});await tick();await tick();await r.click({signoffGroup:'message'});await tick();
  r.set([{...rows[0],payload_hash:'other',...said({text:'something else'})},...rows.slice(1)]);
  await r.clickApprove('m1');await tick();
  assert.equal(r.urls.filter(url=>url.endsWith('/approve')).length,0);assert.deepEqual(r.opened,['m1']);
  assert.equal(shownWords.at(-1),'This changed since the list showed it. Check it on its card.');
  await r.current().close();await r.click({signoffGroup:'message'});await tick();
  // Replaced by the agent meanwhile: the new card is the one that opens.
  r.set([rows[0],{...rows[1],state:'conflicted',superseded_by_id:'m3'},rows[2]]);
  await r.clickApprove('m2');await tick();
  assert.equal(r.urls.filter(url=>url.endsWith('/approve')).length,0);assert.deepEqual(r.opened,['m1','m3']);
  r.dispose();
});

test('a question row answers with its first choice, named on the button; an Approve or Reject answers Approve; a written answer has no button', async()=>{
  const ask=(id,n,form)=>sig(id,{category:'input_request',operation_name:'signoffs_input_create',input:{kind:'question',...form}},n);
  const pick=(...labels)=>labels.map((label,i)=>({id:`c${i}`,label,explanation:'why'}));
  const shownWords=[],r=rig([ask('q1',1,{selection_mode:'single',choices:pick('Short and plain','Long')}),
    ask('q2',2,{selection_mode:'single',choices:[{id:'reject',label:'No'},{id:'approve',label:'Yes'}]}),
    ask('q3',3,{selection_mode:'multiple',choices:pick('X','Email')}),
    ask('q4',4,{selection_mode:'single',notes_required:true,choices:pick('A','B')}),
    ask('q5',5,{selection_mode:'none',choices:[]}),
    ask('q6',6,{schema_version:2,questions:[]})],{say:m=>shownWords.push(m)});await tick();await tick();
  await r.click({signoffGroup:'question'});
  const html=r.list().box.innerHTML,button=id=>html.match(new RegExp(`<button[^>]*data-approve-id="${id}"[^>]*>(?:<span class="focus-queue-answer-name">)?([^<]*)(?:</span>)?</button>`));
  assert.match(button('q1')[0],/class="focus-queue-approve focus-queue-answer"[^>]*data-row-action="answer" data-choice-id="c0" title="Short and plain"/);
  assert.equal(button('q1')[1],'Short and plain','the name alone, no letter');
  assert.equal(button('q2')[1],'Approve','approve, though Reject is listed first');
  // Only an answer with real choices carries the class a touch screen hides; there it is given on the card.
  assert.doesNotMatch(button('q2')[0],/focus-queue-answer"/);assert.equal(button('q3')[1],'X');
  for(const id of ['q4','q5','q6'])assert.equal(button(id),null,`${id} is answered on its card`);
  const answer=async(id,choiceId)=>{await r.clickApprove(id,{rowAction:'answer',choiceId});await tick();};
  await answer('q1','c0');
  const at=r.urls.indexOf('/root/signoffs/q1/respond');assert.ok(at>=0,'posts the answer of that question');
  assert.deepEqual(r.posts[at],{proposal_revision:1,payload_hash:'hq1',expected_status_revision:3,idempotency_key:'key-1',notes:'',selected_choices:['c0']});
  assert.deepEqual(r.opened,[],'answering from the row does not open the question');
  await answer('q2','approve');assert.deepEqual(r.posts[r.urls.indexOf('/root/signoffs/q2/respond')].selected_choices,['approve']);
  // The agent rewrote the first choice after the list was painted: nothing is sent, its card opens and the owner is told.
  r.set([{...ask('q3',3,{selection_mode:'multiple',choices:pick('Telegram','Email')}),payload_hash:'hq3-new'}]);
  await answer('q3','c0');
  assert.ok(!r.urls.includes('/root/signoffs/q3/respond'),'the changed question is not answered');assert.deepEqual(r.opened,['q3']);
  assert.equal(shownWords.at(-1),'This changed since the list showed it. Check it on its card.');
  r.dispose();
});

// The card's own checks (js/signoffs.js), which the rows of the Signoffs list use too.
const cardSource=fs.readFileSync(path.join(__dirname,'../js/signoffs.js'),'utf8');
const cardChecks=vm.runInNewContext(['sgIsDraftReview','sgDraftValues','sgDraftProblem','sgCompletePreview'].map(name=>{
  const from=cardSource.indexOf(`function ${name}(`),line=cardSource.slice(from,cardSource.indexOf('\n',from));
  return line.endsWith('}')?line:cardSource.slice(from,cardSource.indexOf('\n}',from)+2);}).join('\n')
  +'\nfunction sgProposal(){return null;}\n({sgIsDraftReview,sgDraftValues,sgDraftProblem,sgCompletePreview})');

test('the Signoffs list: a draft and a plain change are approved from their row, as on their card', async()=>{
  const draft=(id,n,form={},value='The text')=>sig(id,{category:'input_request',operation_name:'signoffs_input_create',preview:{changes:[]},input:{kind:'draft_review',selection_mode:'none',choices:[],
    explanation:'Why',draft_fields:[{id:'body',label:'Text',value,required:true}],...form}},n);
  const choices=[{id:'c0',label:'Apply'},{id:'c1',label:'Only two'}];
  const r=rig([draft('d1',1),draft('d2',2,{selection_mode:'single',choices}),draft('d3',3,{selection_mode:'single',selection_required:true,choices}),
    draft('d4',4,{notes_required:true}),draft('d5',5,{},''),
    sig('a1',{operation_name:'project_archive',preview:preview('project',{state:'archived'},{rationale:'It is finished'})},6),
    sig('a2',{operation_name:'project_archive',preview:{changes:[]}},7)],cardChecks);
  await tick();await tick();await r.click({signoffGroup:'approval'});await tick();
  const html=()=>r.list().box.innerHTML,button=id=>html().match(new RegExp(`<button[^>]*data-approve-id="${id}"[^>]*>(?:<span[^>]*>)?([^<]*)`));
  assert.deepEqual(['d1','d2','d3','d4','d5','a1','a2'].map(id=>button(id)?.[1]??null),['Approve','Approve','Apply',null,null,'Approve',null]);
  assert.match(button('d3')[0],/focus-queue-answer"/);assert.doesNotMatch(button('d2')[0],/focus-queue-answer"/);
  assert.match(r.row('d1'),/ title="d1\nWhy"/);assert.match(r.row('a1'),/ title="a1\nIt is finished"/);
  assert.doesNotMatch(r.row('d1'),/focus-queue-said/,'the row of a draft stays one line');
  const fields=id=>({proposal_revision:1,payload_hash:'h'+id,expected_status_revision:3,idempotency_key:'key-1'}),sent=url=>r.posts[r.urls.indexOf(url)];
  // What the owner edited and saved on the card is what is approved.
  const saved={values:{body:'Edited by the owner'}},read=r.context.sgReadSignoff;
  r.context.sgReadSignoff=async(base,id)=>({...await read(base,id),...(id==='d1'?{draft_review:saved}:{})});
  await r.clickApprove('d1',{rowAction:'answer',choiceId:''});await tick();
  assert.deepEqual(sent('/root/signoffs/d1/respond'),{...fields('d1'),notes:'',selected_choices:[],draft_values:saved.values,draft_answer:'approve'});
  await r.clickApprove('d3',{rowAction:'answer',choiceId:'c0'});await tick();
  assert.deepEqual(sent('/root/signoffs/d3/respond'),{...fields('d3'),notes:'',selected_choices:['c0'],draft_values:{body:'The text'},draft_answer:'approve'});
  await r.clickApprove('a1',{rowAction:'approve'});await tick();
  assert.deepEqual(sent('/root/signoffs/a1/approve'),{...fields('a1'),feedback:null});
  assert.deepEqual(r.opened,[]);
  // A required text he emptied and saved: nothing is sent, and the row says where to answer.
  saved.values={body:''};r.urls.length=r.posts.length=0;
  await r.clickApprove('d1',{rowAction:'answer',choiceId:''});await tick();
  assert.ok(!r.urls.includes('/root/signoffs/d1/respond'));assert.match(html(),/Answer it on its card\./);
  r.dispose();
});

test('right-click on a Signoff row clears its notification, and sets it again on a second click', async()=>{
  const r=rig([kinds.message('m1',10),kinds.message('m2',20)]);await tick();await tick();
  await r.click({signoffGroup:'message'});
  assert.match(r.row('m1'),/data-unread="true"/);
  const e=r.rightClickRow('m1');await tick();await tick();assert.equal(e.prevented,true);
  assert.match(r.row('m1'),/data-unread="false"/);assert.match(r.row('m2'),/data-unread="true"/,'only that row');
  r.rightClickRow('m1');await tick();await tick();assert.match(r.row('m1'),/data-unread="true"/);
  r.dispose();
});

test('sessions_start, schedules_session_set, and sessions_type_save wear the lightning icon and group into one Sessions chip', async()=>{
  const zapPath='M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z';
  const r=rig([
    sig('a1',{},1),
    sig('s3',{operation_name:'schedules_session_set',preview:{changes:[],effects:['What: tidy the inbox','When: every day at 09:00']}},30),
    sig('s1',{operation_name:'sessions_start',preview:preview('session',{brief:'check the release notes'})},10),
    sig('s2',{operation_name:'sessions_start',preview:preview('session',{task:'abc123 · Ship the release',workflow:'pack/flow'})},20),
    sig('s4',{operation_name:'sessions_type_save'},35),
    sig('x1',{operation_name:'expert_message_send'},40),
  ]);
  await tick();await tick();
  const order=r.chips().map(c=>c.match(/data-signoff-(?:group|key)="([^"]+)"/)[1]);
  assert.deepEqual(order,['approval','session']);
  const chip=r.group('session');
  assert.ok(chip);
  assert.match(chip,/data-signoff-kind="session"/);
  assert.ok(chip.includes(`<path d="${zapPath}"/>`),'session chip wears the lightning icon');
  assert.match(chip,/focus-group-count">4</);
  assert.match(chip,/aria-label="Sessions · 4/);
  await r.click({signoffGroup:'session'});
  assert.equal(r.current().title,'Sessions · 4');
  assert.deepEqual(r.rows(),['s1','s2','s3','s4']);
  assert.match(r.row('s1'),/aria-label="Session: s1/);
  assert.match(r.row('s3'),/data-signoff-kind="session"/);
  assert.match(r.row('s4'),/data-signoff-kind="session"/);
  // A session start and a session schedule are approved from their row; an agent type save is not.
  assert.deepEqual([...r.list().box.innerHTML.matchAll(/data-approve-id="([^"]+)"/g)].map(m=>m[1]),['s1','s2','s3']);
  assert.match(r.row('s1'),/focus-queue-said">check the release notes</);
  assert.match(r.row('s2'),/focus-queue-said">Ship the release · Workflow pack\/flow</);
  assert.match(r.row('s3'),/focus-queue-said">tidy the inbox · every day at 09:00</);
  await r.clickRow('s3');
  assert.deepEqual(r.opened,['s3']);
  assert.equal(r.current().actions[0].attributes['aria-label'],'Back to Sessions');assert.match(r.current().actions[0].innerHTML,/<span>Sessions<\/span>$/);
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  assert.deepEqual(r.opened,['s3','s2']);
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  assert.deepEqual(r.opened,['s3','s2','s1']);
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  assert.deepEqual(r.opened,['s3','s2','s1','s4']);
  r.state.handles.at(-1).hooks.onResolved();await tick();await tick();
  assert.equal(r.current(),null);
  assert.equal(r.group('session'),undefined);
  r.dispose();
});
