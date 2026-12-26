'use strict';
const {test}=require('node:test'), assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm');
const source=fs.readFileSync(require.resolve('../js/task-outcomes.js'),'utf8');
class Node {
  constructor(tag) { this.tag=tag; this.children=[]; this.isConnected=true; this.value=''; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children=items; }
  setAttribute(k,v) { this[k]=v; }
  focus() {}
  find(predicate) {
    if (predicate(this)) return this;
    for (const child of this.children) { const match=child.find(predicate); if (match) return match; }
    return null;
  }
}
const plain=x=>JSON.parse(JSON.stringify(x));
const asOwner={principal_kind:'human', is_owner:true, principal_id:'owner'};
const sample = {id:'t12345', revision:7, outcomes:[{id:'outcome-1', revision:3, outcome_key:'one', source_ref:'ref:one', evidence_key:'artifact:1', state:'open', description:'<img src=bad>', evidence_requirement:'Inspect stored schedule',
  evidence_label:'worker_reported', evidence_reference:'Job accepted only', next_actor_id:'worker'}]};
function harness({scope='alpha', session=asOwner, task=sample}={}) {
  const host=new Node('section'), calls=[], pending=[]; let keys=0;
  const context={elt: (tag,_cls,text)=>{const node=new Node(tag);if(text)node.textContent=text;return node;},sjDateTime:String,state:{session},newRequestId:()=>`request-${++keys}`,
    workCall: (...args)=>{ calls.push(plain(args)); return new Promise((yes,no)=>pending.push({yes,no})); },
    accessLost:e=>e.code==='forbidden',sourceGone:e=>e.code==='not_found',uiFailure:e=>e.message};
  vm.createContext(context); vm.runInContext(source,context);
  const controller=context.taskOutcomesMount(host,scope,task);
  const text=label=>host.find(n=>n.textContent===label), tag=name=>host.find(n=>n.tag===name);
  const select=(decision, reason)=>{text(decision).onclick(); tag('textarea').value=reason;};
  const submit=()=>tag('form').onsubmit({preventDefault(){}});
  return {host,text,tag,calls,pending,select,submit,controller};
}
test('owner deliberately confirms the displayed named revision; reports remain unverified before the click', async()=>{
  const h=harness();
  assert.ok(h.text('<img src=bad>')); // text, never markup
  assert.ok(h.text('Open · Worker reported (not verified): Job accepted only'));
  h.select('Confirm result','Inspected the provider schedule');
  assert.equal(h.calls.length,0);
  const sent=h.submit();
  assert.deepEqual(h.calls,[['alpha','tasks_outcome_decide',{task_id:'t12345',outcome_id:'outcome-1',expected_outcome_revision:3,
    decision:'confirm',reason:'Inspected the provider schedule'},{idempotency_key:'request-1'}]]);
  h.pending.shift().yes({task:{...sample,outcomes:[{...sample.outcomes[0],revision:4,state:'satisfied',evidence_label:'owner_confirmed'}]}});
  await sent;
  assert.ok(h.host.find(n=>n.textContent?.startsWith('Satisfied · Confirmed by owner')));
  assert.ok(h.text('Reopen outcome'));
  assert.equal(h.text('Confirm result'),null);
});
test('an uncertain delivery retries the same body and key on Global', async()=>{
  const h=harness({scope:null});
  h.select('Waive requirement','Owner no longer needs it');
  const first=h.submit();
  h.pending.shift().no(Error('network lost'));
  await first;
  assert.ok(h.text('Retry exact decision'));
  assert.equal(h.text('Cancel').disabled,true);
  h.tag('textarea').value='Injected retry edit';
  const again=h.submit();
  assert.deepEqual(h.calls[0],h.calls[1]);
  h.pending.shift().yes({task:{...sample,outcomes:[{...sample.outcomes[0],state:'waived',revision:4,evidence_label:'owner_waived'}]}});
  await again;
  assert.equal(h.calls[0][0],null);
});
test('stale outcome reloads but does not apply the previous choice to newer evidence', async()=>{
  const h=harness();
  h.select('Confirm result','Old evidence');
  const sent=h.submit();
  h.pending.shift().no(Object.assign(Error('stale'),{code:'revision_conflict'}));
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(h.calls[1],['alpha','tasks_get',{task_id:'t12345',scope:'project'}]);
  h.pending.shift().yes({task:{...sample,outcomes:[{...sample.outcomes[0],revision:4,evidence_reference:'new evidence'}]}});
  await sent;
  assert.equal(h.calls.length,2);
  assert.equal(h.tag('form'),null);
  assert.ok(h.text('This outcome changed. Review the latest evidence before choosing again.'));
});
test('non-owner has no decision controls; legacy Tasks render no empty panel',()=>{
  const denied=harness({session:{principal_kind:'agent',is_owner:true,principal_id:'worker'}});
  assert.equal(denied.text('Waive requirement'),null);
  assert.ok(denied.text('Required outcomes'));
  assert.equal(harness({task:{id:'old'}}).host.hidden,true);
});
test('reopen requires a separate future check and named actor',async()=>{
  const h=harness({task:{...sample,outcomes:[{...sample.outcomes[0],state:'waived',evidence_label:'owner_waived'}]}});
  h.select('Reopen outcome','A new owner instruction');
  await h.submit();
  assert.equal(h.calls.length,0);
  h.tag('input').value='2099-02-01T12:00';
  h.tag('select').value='owner';
  const sent=h.submit();
  assert.equal(h.calls[0][2].decision,'reopen');
  assert.equal(h.calls[0][2].next_actor_id,'owner');
  assert.match(h.calls[0][2].next_check_at,/Z$/);
  h.pending.shift().yes({task:sample});await sent;
});

test('an outcome decision after a second writer does not rebase an open Task editor or its pending save', async()=>{
  const editorTask={...sample,title:'Original'};
  const h=harness({task:editorTask});
  const draftTitle='My pending unsaved edit';
  h.select('Confirm result','Checked current artifact');
  const sent=h.submit();
  h.pending.shift().yes({task:{...sample,revision:8,title:'Someone else edited this field',
    outcomes:[{...sample.outcomes[0],revision:4,state:'satisfied',evidence_label:'owner_confirmed'}]}});
  await sent;
  // Simulate the independent editor constructing its CAS from its open Task after this callback.
  assert.deepEqual({expected_revision:editorTask.revision, title:draftTitle},{expected_revision:7,title:'My pending unsaved edit'});
  assert.equal(editorTask.title,'Original');
  assert.ok(h.text('Reopen outcome'));
  assert.ok(h.host.find(n=>n.textContent?.startsWith('Task details changed.')));
});
test('the older-fields note goes once the page around the outcomes shows the newer Task',async()=>{
  const h=harness();
  const host=h.host, fresh={...sample,revision:8,outcomes:[{...sample.outcomes[0],revision:4,state:'satisfied',evidence_label:'owner_confirmed'}]};
  h.select('Confirm result','Checked');const sent=h.submit();h.pending.shift().yes({task:fresh});await sent;
  assert.ok(host.find(n=>n.textContent?.startsWith('Task details changed.')));
  h.controller.sync(fresh,{adopted:true});
  assert.equal(host.find(n=>n.textContent?.startsWith('Task details changed.')),null);
});
test('similarly described requirements display distinct exact sources and evidence targets beside controls', ()=>{
  const base=sample.outcomes[0];
  const h=harness({task:{...sample,outcomes:[base,{...base,id:'outcome-2',revision:5,
    outcome_key:'two',source_ref:'ref:two',evidence_key:'artifact:2'}]}});
  const rows=h.host.children.filter(n=>n.tag==='article');
  assert.equal(rows.length,2);
  for (const [i, [key,rev]] of [['one',3],['two',5]].entries()) {
    const row=rows[i];
    for (const expected of ['Requirement: '+key+' · revision '+rev,'Source: ref:'+key,'Evidence target: artifact:'+(i+1),'Confirm result'])
      assert.ok(row.find(n=>n.textContent===expected));
  }
});
test('a decision that waits for approval is not offered for sending again',async()=>{
  const h=harness();
  h.select('Confirm result','Checked');const sent=h.submit();
  h.pending.shift().no(Object.assign(Error('Waiting for approval.'),{code:'signoff_required'}));await sent;
  assert.equal(h.calls.length,1);
  assert.equal(h.text('Retry exact decision'),null);
  assert.ok(h.host.find(n=>n.textContent?.startsWith('Waiting for approval.')));
});
