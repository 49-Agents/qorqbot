'use strict';
// The reminder cards, the Focus strip and its count share one read of the due reminders, and a change is never missed by it.
const {test}=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs');
const source=name=>fs.readFileSync(require.resolve('../js/'+name),'utf8');
const flush=async()=>{for(let i=0;i<8;i++)await new Promise(resolve=>setImmediate(resolve));};
const row=id=>({id,revision:1,status:'paused',next_at:null,when:{kind:'once',at:'2026-12-14T10:00:00Z',timezone:'UTC'},
 reminder:{reminder_id:id,recipient_id:'owner',project_id:null,text:id,linked_item:null,due:true,due_at:'2026-12-14T10:00:00Z',occurrence_id:'o-'+id}});

function page(){
 let now=1_000_000,seq=0;const timers=new Map(),reads=[];
 const host=()=>({isConnected:true,innerHTML:'',addEventListener(){},removeEventListener(){},contains:()=>false,querySelectorAll:()=>[],querySelector:()=>null});
 const ctx={Date:class extends Date{static now(){return now;}},structuredClone,URLSearchParams,AbortController,Intl,console,Event:class{},notes:[],marks:[],
  document:{hidden:false,addEventListener(){},dispatchEvent(){},querySelectorAll:()=>[],querySelector:()=>null,createElement:()=>host()},addEventListener(){},
  localStorage:{getItem:()=>null,setItem(){}},sessionStorage:{getItem:()=>null,setItem(){}},getComputedStyle:()=>({}),requestAnimationFrame(){},$:host,agentGlyph:()=>'',
  setTimeout:(fn,ms)=>{timers.set(++seq,{fn,at:now+(ms||0)});return seq;},clearTimeout:id=>timers.delete(id),setInterval:()=>0,clearInterval(){},
  embeddedAgentPane:false,state:{session:{principal_id:'owner'},projects:[]},loadSession:async()=>({principal_id:'owner',principal_kind:'human',is_owner:true}),newRequestId:()=>'k'+(++seq),
  notify:note=>ctx.notes.push(note.text),esc:String,coreData:x=>x,accessLost:error=>error?.code==='forbidden',api:async()=>({items:[]}),
  post:async url=>url.endsWith('schedules_list')?new Promise((resolve,reject)=>reads.push({answer:(...ids)=>resolve({schedules:ids.map(row)}),fail:reject})):{schedule:null}};
 ctx.window=ctx;vm.createContext(ctx);
 for(const name of ['store.js','read-cache.js','relative-time.js','reminders.js','attention-queue.js','waiting-mark.js'])vm.runInContext(source(name),ctx);
 vm.runInContext('this.queue=attentionQueue;this.mark=waitingMark;this.dueNow=remindersOwnerDue;this.submit=remSubmitAttempt;',ctx);
 const advance=async ms=>{const end=now+ms;for(;;){const due=[...timers].filter(([,t])=>t.at<=end).sort((a,b)=>a[1].at-b[1].at||a[0]-b[0])[0];if(!due)break;
  now=due[1].at;timers.delete(due[0]);due[1].fn();await flush();}now=end;};
 return {ctx,reads,host,advance};
}

test('a start with the cards, the strip and the count makes one request',async()=>{
 const p=page();p.ctx.queue.mountSignoffs(p.host(),()=>'',()=>{});void p.ctx.mark.start();await flush();
 assert.equal(p.reads.length,1);
 p.reads[0].answer('a');await flush();
 assert.deepEqual(p.ctx.notes,['a']);assert.equal(p.reads.length,1);
 // The poll of the cards never takes an earlier answer: one second after another view read, it asks again.
 await p.advance(29000);const other=p.ctx.dueNow();await flush();assert.equal(p.reads.length,2);p.reads[1].answer('a');await other;
 await p.advance(500);await p.ctx.dueNow();assert.equal(p.reads.length,2);
 await p.advance(500);assert.equal(p.reads.length,3);
});

test('a change during a read is read again, and the count never keeps the answer from before it',async()=>{
 const p=page();void p.ctx.mark.start();await flush();
 const due=p.ctx.dueNow();p.ctx.storeNotify('jobs_routines',null);
 p.reads[0].answer('old');await flush();
 assert.equal(p.reads.length,2,'everyone who waited shares the second read');
 p.reads[1].answer('new');assert.deepEqual((await due).map(item=>item.reminder_id),['new']);
 // The count hears of a Signoff first, so its own delay ends before a delay counted from the reminder event would.
 await p.advance(1500);const seen=p.reads.length;
 p.ctx.storeNotify('signoffs',null);await p.advance(900);p.ctx.storeNotify('jobs_routines',null);await p.advance(300);
 assert.ok(p.reads.length>seen,'the shared answer was marked old with the event');
});

test('a write of this page marks the shared answer old; lost access reaches every reader',async()=>{
 const p=page();await flush();p.reads[0].answer('a');await flush();
 await p.ctx.dueNow();assert.equal(p.reads.length,1);
 await p.ctx.submit({identity:'i',owner:'owner',path:'/root/operations/schedules_message_snooze',op:'schedules_message_snooze',args:{}});
 const readers=[p.ctx.dueNow(),p.ctx.dueNow()];await flush();assert.equal(p.reads.length,2);
 p.reads[1].fail(Object.assign(new Error('Denied'),{code:'forbidden'}));
 for(const result of await Promise.allSettled(readers))assert.equal(result.reason?.code,'forbidden');
});
