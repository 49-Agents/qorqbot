'use strict';
// node --test qorqut-code/dashboard/tests/signoff-remembered.test.js
// The browser remembers the last Signoffs: after each good list read the pending rows are kept in the browser's storage, and on the next
// page open the chips are drawn from them at once, dimmed and not clickable, until the first real read replaces them.
const assert=require('node:assert/strict');
const {browserTest,open,sleep}=require('./signoff-speed-harness');

const KEY_PREFIX='qorqbot-signoffs-remembered:';
const chip=id=>`[data-signoff-key="${id}"]`;
// Phase 1: three pending Signoffs. Phase 2 (the page opened again): one of them was decided meanwhile, and the first list read is held.
const seed=rig=>{
  const phase=localStorage.getItem('phase');
  rig.add(rig.make.approval('s1'));rig.add(rig.make.approval('s2'));rig.add(rig.make.approval('s3'));
  if(phase==='2'){rig.signoffs.s1={...rig.signoffs.s1,state:'approved',status_revision:2};window.firstList=rig.hold((method,path)=>method==='GET' && path.startsWith('/root/signoffs?'));}
};
const remembered=page=>page.evaluate(prefix=>Object.keys(localStorage).filter(key=>key.startsWith(prefix)).map(key=>JSON.parse(localStorage.getItem(key))),KEY_PREFIX);

browserTest('the chips of the last read are drawn at once on the next open, dimmed and not clickable, and the first read replaces them',async()=>{
  const {page,errors,close}=await open(seed);
  try {
    await page.waitForSelector(chip('s1'));
    await page.waitForFunction(()=>!document.querySelector('[data-unconfirmed]'));
    await page.waitForFunction(prefix=>Object.keys(localStorage).some(key=>key.startsWith(prefix)),KEY_PREFIX);
    const kept=await remembered(page);
    assert.equal(kept.length,1);
    assert.deepEqual(kept[0].rows.map(row=>row.id),['s1','s2','s3']);
    assert.ok(kept[0].rows.every(row=>!('preview' in row) && !('decision' in row)),'only what the chips draw is kept');
    // The page opens again: the list read is held, the chips come from storage.
    await page.evaluate(()=>localStorage.setItem('phase','2'));
    await page.reload();
    await page.waitForSelector(chip('s1'));
    const marks=await page.evaluate(()=>[...document.querySelectorAll('.focus-signoff-chip')].map(el=>({key:el.dataset.signoffKey,unconfirmed:el.dataset.unconfirmed,disabled:el.disabled,unread:el.dataset.unread,opacity:getComputedStyle(el).opacity})));
    assert.deepEqual(marks.map(m=>m.key),['s1','s2','s3']);
    for(const mark of marks){assert.equal(mark.unconfirmed,'true');assert.equal(mark.disabled,true);assert.equal(mark.unread,'false');assert.ok(Number(mark.opacity)<1,mark.opacity);}
    // A click does nothing: no card, no read of that Signoff.
    await page.locator(chip('s2')).evaluate(el=>{el.disabled=false;el.click();});
    await sleep(300);
    assert.equal(await page.evaluate(()=>rig.log.filter(r=>/^\/root\/signoffs\/s\d/.test(r.path)).length),0);
    assert.equal(await page.locator('.sg-focus').count(),0);
    // The first real read replaces them: s1 is gone, the others are confirmed.
    await page.evaluate(()=>firstList.release());
    await page.waitForFunction(()=>!document.querySelector('[data-signoff-key="s1"]'));
    assert.deepEqual(await page.evaluate(()=>[...document.querySelectorAll('.focus-signoff-chip')].map(el=>[el.dataset.signoffKey,el.dataset.unconfirmed||null,el.disabled])),[['s2',null,false],['s3',null,false]]);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('with no stored rows the strip is empty until the first read, as before',async()=>{
  const {page,errors,close}=await open(rig=>{rig.add(rig.make.approval('s1'));window.firstList=rig.hold((method,path)=>method==='GET' && path.startsWith('/root/signoffs?'));});
  try {
    await sleep(500);
    assert.equal(await page.locator('.focus-signoff-chip').count(),0);
    await page.evaluate(()=>firstList.release());
    await page.waitForSelector(chip('s1'));
    assert.equal(await page.locator('[data-unconfirmed]').count(),0);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('storage that throws changes nothing',async()=>{
  const {page,errors,close}=await open(rig=>{rig.add(rig.make.approval('s1'));rig.add(rig.make.approval('s2'));},{
    before:page=>page.addInitScript(()=>{for(const method of ['getItem','setItem','removeItem'])Storage.prototype[method]=()=>{throw new Error('storage is unavailable');};})});
  try {
    await page.waitForSelector(chip('s1'));
    await page.waitForSelector(chip('s2'));
    await page.click(chip('s1'));
    await page.waitForSelector('.sg-detail-footer [data-sg="approve"]:not([disabled])');
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('signing out removes the stored rows',async()=>{
  const {page,errors,close}=await open(seed);
  try {
    await page.waitForFunction(prefix=>Object.keys(localStorage).some(key=>key.startsWith(prefix)),KEY_PREFIX);
    await page.evaluate(()=>attentionQueue.forgetSignoffs());
    assert.equal((await remembered(page)).length,0);
    await page.evaluate(()=>localStorage.setItem('phase','2'));
    await page.reload();
    await sleep(500);
    assert.equal(await page.locator('.focus-signoff-chip').count(),0);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});
