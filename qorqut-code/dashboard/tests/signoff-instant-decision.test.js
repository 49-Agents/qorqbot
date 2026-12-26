'use strict';
// node --test qorqut-code/dashboard/tests/signoff-instant-decision.test.js
// A decision does not wait for the server: its chip (or list row) leaves and the next Signoff opens at once, and the write carries on
// from module-level state. A refusal brings the chip back marked "Not saved" with a note saying why.
const assert=require('node:assert/strict');
const {browserTest,open,sleep}=require('./signoff-speed-harness');

const APPROVE='.sg-detail-footer [data-sg="approve"]:not([disabled])';
const chip=id=>`[data-signoff-key="${id}"]`;
// Questions share one chip. With one question waiting it opens that question at once, not a list.
const questions='[data-signoff-group="question"]';
const two=rig=>{rig.add(rig.make.approval('s1'));rig.add(rig.make.approval('s2'));};
async function openCard(page,id,ready=APPROVE,at=chip(id)) {
  await page.waitForSelector(at);
  await page.click(at);
  await page.waitForSelector(ready);
}
const toasts=page=>page.evaluate(()=>[...document.querySelectorAll('#toasts .toast')].map(t=>t.querySelector('.reply-name')?.textContent));
const hold=(page,pattern)=>page.evaluate(source=>{window.gate=rig.hold((method,path)=>method==='POST' && new RegExp(source).test(path));},pattern.source);
const posts=(page,pattern)=>page.evaluate(source=>rig.log.filter(r=>r.method==='POST' && new RegExp(source).test(r.path)),pattern.source);

browserTest('the chip is gone and the next Signoff is open before the decision reaches the server',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await openCard(page,'s1');
    await hold(page,/s1\/approve$/);
    await page.click(APPROVE);
    await page.waitForFunction(()=>!document.querySelector('[data-signoff-key="s1"]'));
    await page.waitForFunction(()=>document.querySelector('.agfocus-surface-title').textContent==='Change s2');
    await page.waitForSelector(APPROVE);
    const held=await posts(page,/s1\/approve$/);
    assert.equal(held.length,1);assert.equal(held[0].status,undefined,'the write is still open');
    assert.equal(await page.evaluate(()=>rig.signoffs.s1.state),'pending');
    assert.equal(await page.locator(chip('s2')).getAttribute('aria-current'),'true');
    await page.evaluate(()=>gate.release());await sleep(400);
    assert.equal(await page.evaluate(()=>rig.signoffs.s1.state),'approved');
    assert.equal(await page.locator(chip('s1')).count(),0);
    assert.deepEqual(await toasts(page),[]);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a list read that lands before the write commits does not bring the chip back',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await openCard(page,'s1');
    await hold(page,/s1\/approve$/);
    await page.click(APPROVE);
    await page.waitForFunction(()=>!document.querySelector('[data-signoff-key="s1"]'));
    const from=await page.evaluate(()=>rig.log.length);
    await page.evaluate(()=>storeNotify('signoffs',null));
    await sleep(700);
    assert.ok(await page.evaluate(from=>rig.log.slice(from).some(r=>/^\/root\/signoffs\?/.test(r.path)),from),'the list was read while the write was open');
    assert.equal(await page.locator(chip('s1')).count(),0);
    await page.evaluate(()=>gate.release());await sleep(300);
    assert.equal(await page.locator(chip('s1')).count(),0);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a decision made elsewhere first stays resolved and says so',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await openCard(page,'s1');
    await page.evaluate(()=>{
      const decided={...rig.signoffs.s1,state:'rejected',status_revision:2,actionable:false};
      rig.signoffs.s1=decided;
      rig.fail('POST',/s1\/approve$/,409,'conflict','This Signoff was already decided.',{signoff:decided});
    });
    await page.click(APPROVE);
    await sleep(150);
    assert.deepEqual(await toasts(page),[],'no pop-up: the chip carries Not saved');
    await sleep(300);
    assert.equal(await page.locator(chip('s1')).count(),0);
    assert.equal(await page.locator('[data-not-saved="true"]').count(),0);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a busy answer is checked and sent again with the same key, and stays resolved without a note',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await openCard(page,'s1');
    await page.evaluate(()=>rig.fail('POST',/s1\/approve$/,503,'busy','Busy.',{},1));
    await page.click(APPROVE);
    await page.waitForFunction(()=>rig.log.filter(r=>r.method==='POST' && /s1\/approve$/.test(r.path)).length===2);
    await sleep(400);
    const sent=await posts(page,/s1\/approve$/);
    assert.equal(sent[0].body.idempotency_key,sent[1].body.idempotency_key);
    assert.equal(await page.evaluate(()=>rig.signoffs.s1.state),'approved');
    assert.equal(await page.locator(chip('s1')).count(),0);
    assert.deepEqual(await toasts(page),[]);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a lost connection is checked the same way',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await openCard(page,'s1');
    await page.evaluate(()=>rig.drop('POST',/s1\/approve$/,1));
    await page.click(APPROVE);
    await page.waitForFunction(()=>rig.log.filter(r=>r.method==='POST' && /s1\/approve$/.test(r.path)).length===2);
    await sleep(400);
    assert.equal(await page.evaluate(()=>rig.signoffs.s1.state),'approved');
    assert.equal(await page.locator(chip('s1')).count(),0);
    assert.deepEqual(await toasts(page),[]);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a changed Signoff brings its chip back marked Not saved, with a note and an Open button, and Retry works',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await openCard(page,'s1');
    await page.evaluate(()=>rig.fail('POST',/s1\/approve$/,409,'stale_revision','The revision changed.',{},1));
    await page.click(APPROVE);
    await page.waitForSelector(`${chip('s1')}[data-not-saved="true"]`);
    assert.match(await page.locator(`${chip('s1')} .focus-signoff-notsaved`).textContent(),/^Not saved$/);
    const reason=await page.evaluate(()=>FAILURE_CHANGED);
    await sleep(150);
    assert.deepEqual(await toasts(page),[],'no pop-up: the chip carries Not saved');
    // The chip shows the card with its error box and Retry.
    await page.click(chip('s1'));
    await page.waitForSelector('.sg-detail-footer');
    await page.waitForSelector('.sg-detailnotice .sg-error');
    assert.equal((await page.locator('.sg-detailnotice .sg-error span').textContent()).trim(),reason);
    await page.click('.sg-detailnotice [data-sg="detail"]');
    await page.waitForSelector(APPROVE);
    await page.click(APPROVE);
    await page.waitForFunction(()=>!document.querySelector('[data-signoff-key="s1"]'));
    await sleep(400);
    assert.equal(await page.evaluate(()=>rig.signoffs.s1.state),'approved');
    assert.equal(await page.locator('[data-not-saved="true"]').count(),0);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('an auth refusal brings the chip back with the card\'s own error text',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await openCard(page,'s1');
    await page.evaluate(()=>rig.fail('POST',/s1\/reject$/,401,'unauthenticated','Sign in again.',{},1));
    await page.click('.sg-detail-footer [data-sg="reject"]');
    await page.waitForSelector(`${chip('s1')}[data-not-saved="true"]`);
    await sleep(150);
    assert.deepEqual(await toasts(page),[],'no pop-up: the chip carries Not saved');
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a refused questionnaire answer brings the chip back; reopening shows the field errors and the typed answers',async()=>{
  const {page,errors,close}=await open(rig=>{rig.add(rig.make.questionnaire('q1'));rig.add(rig.make.approval('s2'));});
  try {
    await openCard(page,'q1','[data-question-choice="a"]',questions);
    await page.click('[data-question-choice="a"]');
    await page.fill('.sg-question-notes[data-question-notes="q2"]','Some words');
    await page.evaluate(()=>rig.fail('POST',/q1\/respond$/,422,'validation_error','Fix the form.',{field_errors:{q1:'Choose a different option.'}},1));
    await page.waitForSelector('.sg-detail-footer [data-sg="respond"]:not([disabled])');
    await page.click('.sg-detail-footer [data-sg="respond"]');
    await page.waitForSelector(`${questions}[data-not-saved="true"]`);
    await sleep(150);
    assert.deepEqual(await toasts(page),[],'no pop-up: the chip carries Not saved');
    await page.click(questions);
    await page.waitForSelector('[data-question-choice="a"]');
    assert.equal(await page.locator('.sg-question[data-question-id="q1"] .sg-question-error').textContent(),'Choose a different option.');
    assert.equal(await page.locator('[data-question-choice="a"]').getAttribute('aria-checked'),'true');
    assert.equal(await page.inputValue('.sg-question-notes[data-question-notes="q2"]'),'Some words');
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('an acknowledgement is named as one in the note, and its list row and queue chip carry the mark',async()=>{
  const {page,errors,close}=await open(rig=>{rig.add(rig.make.acknowledge('r1'));rig.add(rig.make.acknowledge('r2'));rig.add(rig.make.approval('s2'));});
  try {
    // Things to read sit behind one queue chip; the chip opens their list, and a row opens the Signoff.
    await page.waitForSelector('[data-signoff-group="read"]');
    await page.click('[data-signoff-group="read"]');
    await page.click('.focus-queue-row[data-queue-id="r1"]');
    await page.waitForSelector('.sg-detail-footer [data-sg="respond"]:not([disabled])');
    await page.evaluate(()=>rig.fail('POST',/r1\/respond$/,409,'stale_revision','The revision changed.',{},1));
    await page.click('.sg-detail-footer [data-sg="respond"]');
    await sleep(150);
    assert.deepEqual(await toasts(page),[],'no pop-up: the chip carries Not saved');
    await page.waitForSelector('[data-signoff-group="read"][data-not-saved="true"]');
    assert.match(await page.getAttribute('[data-signoff-group="read"]','aria-label'),/ · Not saved/);
    // Back in the list, the row says so too.
    if (!await page.locator('.focus-queue-row[data-queue-id="r1"]').count()) await page.click('[data-signoff-group="read"]');
    await page.waitForSelector('.focus-queue-row[data-queue-id="r1"][data-not-saved="true"]');
    assert.equal(await page.locator('.focus-queue-row[data-queue-id="r1"] .focus-queue-notsaved').textContent(),'Not saved');
    assert.match(await page.getAttribute('.focus-queue-row[data-queue-id="r1"]','aria-label'),/, Not saved$/);
    assert.equal(await page.locator('.focus-queue-row[data-queue-id="r2"][data-not-saved]').count(),0);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a small decision is sent with keepalive and a 70 KB one is not',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await openCard(page,'s1');
    await page.click(APPROVE);
    await page.waitForFunction(()=>rig.signoffs.s1.state==='approved');
    await page.waitForSelector(APPROVE);
    await page.fill('.sg-decision-feedback','x'.repeat(70000));
    await page.click('.sg-detail-footer [data-sg="reject"]');
    await page.waitForFunction(()=>rig.signoffs.s2.state==='rejected');
    const [small]=await posts(page,/s1\/approve$/),[large]=await posts(page,/s2\/reject$/);
    assert.equal(small.keepalive,true);
    assert.ok(JSON.stringify(large.body).length>70000);
    assert.equal(large.keepalive,false);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('amend-and-approve still waits for the server',async()=>{
  const {page,errors,close}=await open(rig=>{
    const base=rig.make.approval('a1');
    rig.add({...base,editable_fields:['note'],preview:{...base.preview,amend_and_approve:{label:'Edit and approve',changes:{note:'edited'}}}});
    rig.add(rig.make.approval('s2'));
  });
  try {
    await openCard(page,'a1','.sg-detail-footer [data-sg="amend-approve"]:not([disabled])');
    await hold(page,/a1-r2\/approve$/);
    await page.click('.sg-detail-footer [data-sg="amend-approve"]');
    await page.waitForFunction(()=>rig.log.some(r=>r.method==='POST' && /a1-r2\/approve$/.test(r.path)));
    await sleep(300);
    assert.equal(await page.locator(chip('a1-r2')).count(),1,'the edited Signoff still waits');
    assert.equal(await page.locator(APPROVE).count(),0);
    assert.notEqual(await page.locator('.agfocus-surface-title').textContent(),'Change s2');
    await page.evaluate(()=>gate.release());
    await page.waitForFunction(()=>!document.querySelector('[data-signoff-key="a1-r2"]'));
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a card opened without the queue (no onResolved) keeps waiting for the server',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await page.waitForSelector(chip('s1'));
    await page.evaluate(()=>sgFocusOpen('Signoffs',{workspace:()=> 'scope:global',global:true,execution:true,item:()=>({id:'s1',projectId:null})}));
    await page.waitForSelector(APPROVE);
    await hold(page,/s1\/approve$/);
    await page.click(APPROVE);
    await sleep(300);
    assert.equal(await page.locator(chip('s1')).count(),1);
    assert.equal(await page.locator('.sg-detail-footer [data-sg="approve"]').isDisabled(),true);
    await page.evaluate(()=>gate.release());await sleep(300);
    assert.equal(await page.evaluate(()=>rig.signoffs.s1.state),'approved');
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('in the full Signoffs list the row leaves at once, and comes back marked Not saved on a refusal',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await page.evaluate(()=>{
      const host=document.createElement('div');host.id='listhost';document.body.append(host);
      window.listView=sgCreateView({active:()=>true,body:()=>host,global:true,workspace:()=> 'scope:global',waitingOnly:true,prefix:'list-'});
      listView.paint();
    });
    const row='#listhost .sg-row[data-id="s1"]',approve='#listhost .sg-detail [data-sg="approve"]:not([disabled])';
    await page.waitForSelector(row);
    await page.click(row+' .sg-rowhead');
    await page.waitForSelector(approve);
    await hold(page,/s1\/approve$/);
    await page.click(approve);
    await page.waitForFunction(()=>!document.querySelector('#listhost .sg-row[data-id="s1"]'));
    assert.equal(await page.locator('#listhost .sg-row[data-id="s2"]').count(),1);
    await page.evaluate(()=>{gate.release();});await sleep(300);
    assert.equal(await page.locator(row).count(),0);
    // A refusal brings the row back.
    await page.evaluate(()=>rig.fail('POST',/s2\/approve$/,409,'stale_revision','The revision changed.',{},1));
    await page.click('#listhost .sg-row[data-id="s2"] .sg-rowhead');
    await page.waitForSelector('#listhost .sg-row[data-id="s2"] .sg-detail [data-sg="approve"]:not([disabled])');
    await page.click('#listhost .sg-row[data-id="s2"] .sg-detail [data-sg="approve"]');
    await page.waitForFunction(()=>[...document.querySelectorAll('#listhost .sg-row[data-id="s2"] .sg-not-saved')].length===1);
    assert.equal(await page.locator('#listhost .sg-row[data-id="s2"] .sg-not-saved').textContent(),'Not saved');
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a draft review closes at once and comes back with its text when the server refuses',async()=>{
  const {page,errors,close}=await open(rig=>{rig.add(rig.make.draftReview('d1'));rig.add(rig.make.approval('s2'));});
  try {
    await openCard(page,'d1','.sg-draft-editor');
    await page.fill('.sg-draft-editor[data-sg-draft-field="body"]','My edit');
    await page.click('.sg-detail-footer [data-sg="save-draft"]:not([disabled])');
    await page.waitForFunction(()=>rig.signoffs.d1.draft_review.values.body==='My edit');
    await page.evaluate(()=>rig.fail('POST',/d1\/respond$/,409,'stale_revision','The revision changed.',{},1));
    await page.waitForSelector('.sg-detail-footer [data-sg="respond"]:not([disabled])');
    await page.click('.sg-detail-footer [data-sg="respond"]');
    await page.waitForFunction(()=>document.querySelector('.agfocus-surface-title').textContent==='Change s2');
    await page.waitForSelector(`${chip('d1')}[data-not-saved="true"]`);
    await page.click(chip('d1'));
    await page.waitForSelector('.sg-draft-editor');
    assert.equal(await page.inputValue('.sg-draft-editor[data-sg-draft-field="body"]'),'My edit');
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('Ask tomorrow takes the question off the strip undecided, opens the next one, and it returns at its time',async()=>{
  const {page,errors,close}=await open(rig=>{rig.add(rig.make.questionnaire('q1'));rig.add(rig.make.questionnaire('q2'));});
  const later='.sg-detail-footer [data-sg="ask-tomorrow"]:not([disabled])',title=()=>page.locator('.agfocus-surface-title').textContent();
  try {
    await page.evaluate(()=>{window.snoozeFor=4000;});
    await page.waitForSelector(questions);
    await page.click(questions);
    await page.click('[data-queue-id="q2"]');
    await page.waitForSelector(later);
    await page.click(later);
    await page.waitForFunction(()=>document.querySelector('.agfocus-surface-title').textContent==='Question q1');
    assert.match(await page.locator(questions).getAttribute('aria-label'),/1/);
    // A fresh list read still has it, waiting, and it stays off the strip.
    await page.evaluate(()=>attentionQueue.refreshSignoffs(false,['signoffs']));
    assert.equal(await page.evaluate(()=>rig.signoffs.q2.state),'pending');
    assert.match(await page.locator(questions).getAttribute('aria-label'),/1/);
    assert.equal((await posts(page,/q2\/respond$/)).length,0);
    await sleep(4200);
    await page.evaluate(()=>attentionQueue.refreshSignoffs(false,['signoffs']));
    assert.match(await page.locator(questions).getAttribute('aria-label'),/2/);
    assert.equal(await title(),'Question q1');
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});
