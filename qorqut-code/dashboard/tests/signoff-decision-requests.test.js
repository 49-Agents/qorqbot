'use strict';
// node --test qorqut-code/dashboard/tests/signoff-decision-requests.test.js
// One decision refreshes the lists once. The page's own successful write announces itself the way the server's change event does,
// so both land in one debounced run of each subscriber instead of an explicit read per view followed by the same reads again.
const assert=require('node:assert/strict');
const {browserTest,open,sleep}=require('./signoff-speed-harness');

const READS={signoffs:/^\/root\/signoffs\?/,queue:/^\/root\/attention-queue$/,attention:/^\/me\/attention$/,deliveries:/^\/me\/attention\/deliveries$/};
const counts=(log,from)=>Object.fromEntries(Object.entries(READS).map(([name,pattern])=>[name,log.slice(from).filter(r=>r.method==='GET' && pattern.test(r.path)).length]));

browserTest('one approve, then the server\'s change event, reads each list once',async()=>{
  const {page,errors,close}=await open(rig=>{rig.add(rig.make.approval('s1'));rig.add(rig.make.approval('s2'));});
  try {
    await page.waitForSelector('[data-signoff-key="s1"]');
    await page.click('[data-signoff-key="s1"]');
    await page.waitForSelector('.sg-detail-footer [data-sg="approve"]:not([disabled])');
    await sleep(500);   // the page's own first reads and the viewed mark settle
    const from=await page.evaluate(()=>rig.log.length);
    await page.click('.sg-detail-footer [data-sg="approve"]');
    await sleep(100);
    // The server's own change event for the same decision, 100 ms after the write.
    await page.evaluate(()=>storeNotify('signoffs',null));
    await sleep(1600);
    const log=await page.evaluate(()=>rig.log);
    const seen=counts(log,from);
    assert.deepEqual(seen,{signoffs:1,queue:1,attention:1,deliveries:1},JSON.stringify(log.slice(from).map(r=>r.method+' '+r.path)));
    // The decided chip is gone and the next Signoff is open.
    assert.equal(await page.locator('[data-signoff-key="s1"]').count(),0);
    assert.equal(await page.locator('[data-signoff-key="s2"]').count(),1);
    assert.equal(await page.evaluate(()=>rig.signoffs.s1.state),'approved');
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a decision with no change event from the server still refreshes the lists once',async()=>{
  const {page,errors,close}=await open(rig=>{rig.add(rig.make.approval('s1'));rig.add(rig.make.approval('s2'));});
  try {
    await page.waitForSelector('[data-signoff-key="s1"]');
    await page.click('[data-signoff-key="s1"]');
    await page.waitForSelector('.sg-detail-footer [data-sg="approve"]:not([disabled])');
    await sleep(500);
    const from=await page.evaluate(()=>rig.log.length);
    await page.click('.sg-detail-footer [data-sg="reject"]');
    await sleep(1600);
    const seen=counts(await page.evaluate(()=>rig.log),from);
    assert.deepEqual(seen,{signoffs:1,queue:1,attention:1,deliveries:1});
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});
