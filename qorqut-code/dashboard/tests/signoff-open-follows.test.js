'use strict';
// node --test qorqut-code/dashboard/tests/signoff-open-follows.test.js
// The open Signoff follows changes: while its card is open it reads its own item again when a change arrives, says so when the Signoff
// changed under the owner (keeping what was typed), moves on when it was decided elsewhere, and stops listening when it closes.
const assert=require('node:assert/strict');
const {browserTest,open,sleep}=require('./signoff-speed-harness');

const APPROVE='.sg-detail-footer [data-sg="approve"]:not([disabled])';
const chip=id=>`[data-signoff-key="${id}"]`;
const two=rig=>{rig.add(rig.make.approval('s1'));rig.add(rig.make.approval('s2'));};
const reads=(page,id,from)=>page.evaluate(([id,from])=>rig.log.slice(from).filter(r=>r.method==='GET' && r.path==='/root/signoffs/'+id).length,[id,from]);
const mark=page=>page.evaluate(()=>rig.log.length);

browserTest('a change event for the open Signoff makes it read itself again, once however many events arrive',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await page.waitForSelector(chip('s1'));
    await page.click(chip('s1'));
    await page.waitForSelector(APPROVE);
    await sleep(500);
    const from=await mark(page);
    await page.evaluate(()=>storeNotify('signoffs',null));
    await sleep(100);
    await page.evaluate(()=>storeNotify('signoffs',null));
    await sleep(1300);
    assert.equal(await reads(page,'s1',from),1);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a changed revision shows the sentence above the buttons and keeps the typed rejection message',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await page.waitForSelector(chip('s1'));
    await page.click(chip('s1'));
    await page.waitForSelector(APPROVE);
    await page.fill('.sg-decision-feedback','Not like this');
    await page.evaluate(()=>{rig.signoffs.s1={...rig.signoffs.s1,status_revision:2,attention:{blocking:false,urgent:false,reason:'Changed reason'}};storeNotify('signoffs',null);});
    await page.waitForSelector('.sg-changed');
    assert.equal((await page.locator('.sg-changed').textContent()).trim(),'This Signoff changed while you were reading it.');
    assert.ok(await page.evaluate(()=>{const note=document.querySelector('.sg-changed'),buttons=document.querySelector('.sg-detail-footer .sg-actions');return !!buttons && !!(note.compareDocumentPosition(buttons) & Node.DOCUMENT_POSITION_FOLLOWING);}),'above the buttons');
    assert.ok(await page.evaluate(()=>{const note=document.querySelector('.sg-changed'),area=document.querySelector('.sg-actionarea');return !!note.closest('.sg-detail') && !note.closest('.sg-actionarea') && note.getBoundingClientRect().top < area.getBoundingClientRect().top;}),'note is at the top of the card, above the footer');
    assert.match(await page.locator('.sg-attention-meta').textContent(),/Changed reason/);
    assert.equal(await page.inputValue('.sg-decision-feedback'),'Not like this');
    // Deciding uses the new revision and clears the note with the card.
    await page.click('.sg-detail-footer [data-sg="reject"]');
    await page.waitForFunction(()=>rig.signoffs.s1.state==='rejected');
    const [sent]=await page.evaluate(()=>rig.log.filter(r=>r.method==='POST' && /s1\/reject$/.test(r.path)));
    assert.equal(sent.body.expected_status_revision,2);assert.equal(sent.body.feedback,'Not like this');
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a revision that did not change shows no sentence',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await page.waitForSelector(chip('s1'));
    await page.click(chip('s1'));
    await page.waitForSelector(APPROVE);
    const from=await mark(page);
    await page.evaluate(()=>storeNotify('signoffs',null));
    await page.waitForFunction(from=>rig.log.slice(from).some(r=>r.method==='GET' && r.path==='/root/signoffs/s1'),from);
    await sleep(300);
    assert.equal(await page.locator('.sg-changed').count(),0);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a Signoff decided elsewhere closes its card and the queue opens the next one',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await page.waitForSelector(chip('s1'));
    await page.click(chip('s1'));
    await page.waitForSelector(APPROVE);
    await page.evaluate(()=>{rig.signoffs.s1={...rig.signoffs.s1,state:'rejected',status_revision:2,actionable:false};storeNotify('signoffs',null);});
    await page.waitForFunction(()=>document.querySelector('.agfocus-surface-title').textContent==='Change s2');
    await page.waitForSelector(APPROVE);
    assert.equal(await page.locator(chip('s1')).count(),0);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a card opened without the queue shows the new state of a Signoff decided elsewhere',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await page.waitForSelector(chip('s1'));
    await page.evaluate(()=>sgFocusOpen('Signoffs',{workspace:()=> 'scope:global',global:true,execution:true,item:()=>({id:'s1',projectId:null})}));
    await page.waitForSelector(APPROVE);
    await page.evaluate(()=>{rig.signoffs.s1={...rig.signoffs.s1,state:'rejected',status_revision:2,actionable:false,decision:{kind:'reject',by:'o1',at:new Date().toISOString(),feedback:'No'}};storeNotify('signoffs',null);});
    await page.waitForFunction(()=>!document.querySelector('.sg-detail-footer [data-sg="approve"]'));
    assert.equal(await page.locator('.sg-changed').count(),0);
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Change s1');
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('after the card closes, change events cause no read of its Signoff',async()=>{
  const {page,errors,close}=await open(two);
  try {
    await page.waitForSelector(chip('s1'));
    await page.click(chip('s1'));
    await page.waitForSelector(APPROVE);
    await page.waitForFunction(()=>rig.log.some(r=>r.method==='GET' && r.path==='/root/signoffs/s2'));
    // While it is open the card does follow.
    const open=await mark(page);
    await page.evaluate(()=>storeNotify('signoffs',null));
    await page.waitForFunction(open=>rig.log.slice(open).some(r=>r.method==='GET' && r.path==='/root/signoffs/s1'),open);
    await sleep(300);
    await page.click('.agfocus-close');
    await page.waitForFunction(()=>!document.querySelector('.sg-focus'));
    await sleep(300);
    const from=await mark(page);
    await page.evaluate(()=>storeNotify('signoffs',null));
    await sleep(1300);
    assert.equal(await reads(page,'s1',from),0);
    assert.equal(await reads(page,'s2',from),0,'a Signoff that was never open is not followed either');
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});
