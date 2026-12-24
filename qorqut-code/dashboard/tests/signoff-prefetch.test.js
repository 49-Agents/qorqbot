'use strict';
// node --test qorqut-code/dashboard/tests/signoff-prefetch.test.js
// The next Signoff is already loaded: once a card has painted and the browser is idle, the Signoff that would open next (or the first
// rows of an open queue list) is read into a cache, and opening one from the cache paints it at once and checks it in the background.
const assert=require('node:assert/strict');
const {browserTest,open,sleep}=require('./signoff-speed-harness');

const APPROVE='.sg-detail-footer [data-sg="approve"]:not([disabled])';
const chip=id=>`[data-signoff-key="${id}"]`;
const three=rig=>{rig.add(rig.make.approval('s1'));rig.add(rig.make.approval('s2'));rig.add(rig.make.approval('s3'));};
const gets=(page,pattern,from=0)=>page.evaluate(([source,from])=>rig.log.slice(from).filter(r=>r.method==='GET' && new RegExp(source).test(r.path)),[pattern.source,from]);
const mark=page=>page.evaluate(()=>rig.log.length);
const hold=(page,pattern)=>page.evaluate(source=>{window.gate=rig.hold((method,path)=>method==='GET' && new RegExp(source).test(path));},pattern.source);

browserTest('after the first card paints, exactly one read goes ahead, for the Signoff that would open next',async()=>{
  const {page,errors,close}=await open(three);
  try {
    await page.waitForSelector(chip('s1'));
    await page.click(chip('s1'));
    await page.waitForSelector(APPROVE);
    await page.waitForFunction(()=>rig.log.some(r=>r.method==='GET' && r.path==='/root/signoffs/s2'));
    await sleep(500);
    assert.equal((await gets(page,/^\/root\/signoffs\/s2$/)).length,1);
    assert.equal((await gets(page,/^\/root\/signoffs\/s3$/)).length,0);
    assert.equal((await gets(page,/^\/root\/signoffs\/s1$/)).length,1);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('reading ahead marks nothing as viewed',async()=>{
  const {page,errors,close}=await open(three);
  try {
    await page.waitForSelector(chip('s1'));
    await page.click(chip('s1'));
    await page.waitForSelector(APPROVE);
    await page.waitForFunction(()=>rig.log.some(r=>r.method==='GET' && r.path==='/root/signoffs/s2'));
    await sleep(500);
    const viewed=await page.evaluate(()=>rig.viewed);
    assert.ok(viewed.every(key=>key.startsWith('signoff:s1:')),JSON.stringify(viewed));
    assert.equal(viewed.some(key=>key.startsWith('signoff:s2:')),false);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('opening a Signoff that was read ahead paints it with no read before the paint, then checks it once in the background',async()=>{
  const {page,errors,close}=await open(three);
  try {
    await page.waitForSelector(chip('s1'));
    await page.click(chip('s1'));
    await page.waitForSelector(APPROVE);
    await page.waitForFunction(()=>rig.log.some(r=>r.method==='GET' && r.path==='/root/signoffs/s2'));
    await sleep(300);
    await hold(page,/^\/root\/signoffs\/s2$/);
    const from=await mark(page);
    await page.click(chip('s2'));
    await page.waitForSelector(APPROVE);   // painted and ready while the background read is still held
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Change s2');
    const during=await gets(page,/^\/root\/signoffs\/s2$/,from);
    assert.equal(during.length,1,'only the background read has started');
    assert.equal(typeof during[0].ifNoneMatch,'string','the background read asks whether anything changed');
    assert.equal(during[0].status,undefined,'and has not answered yet');
    await page.evaluate(()=>gate.release());await sleep(300);
    const after=await gets(page,/^\/root\/signoffs\/s2$/,from);
    assert.equal(after.length,1);assert.equal(after[0].status,304);
    assert.equal(await page.locator('.sg-changed').count(),0,'nothing changed, so no banner');
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a background read that finds a change merges it and says so',async()=>{
  const {page,errors,close}=await open(three);
  try {
    await page.waitForSelector(chip('s1'));
    await page.click(chip('s1'));
    await page.waitForSelector(APPROVE);
    await page.waitForFunction(()=>rig.log.some(r=>r.method==='GET' && r.path==='/root/signoffs/s2'));
    await sleep(300);
    // The server changes s2 without a change event reaching this page.
    await page.evaluate(()=>{rig.signoffs.s2={...rig.signoffs.s2,status_revision:2,title:'Change s2 (edited)',attention:{blocking:false,urgent:false,reason:'Edited reason'}};});
    await page.click(chip('s2'));
    await page.waitForSelector('.sg-changed');
    assert.equal((await page.locator('.sg-changed').textContent()).trim(),'This Signoff changed while you were reading it.');
    assert.match(await page.locator('.sg-attention-meta').textContent(),/Edited reason/);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a list row with another revision than the read-ahead copy does not use the copy',async()=>{
  const {page,errors,close}=await open(three);
  try {
    await page.waitForSelector(chip('s1'));
    await page.click(chip('s1'));
    await page.waitForSelector(APPROVE);
    await page.waitForFunction(()=>rig.log.some(r=>r.method==='GET' && r.path==='/root/signoffs/s2'));
    await sleep(300);
    // The server moves s2 on and the chips read the list again (no change event, so the copy is not dropped).
    await page.evaluate(()=>{rig.signoffs.s2={...rig.signoffs.s2,status_revision:2};return attentionQueue.refreshSignoffs(false,['signoffs']);});
    await hold(page,/^\/root\/signoffs\/s2$/);
    await page.click(chip('s2'));
    await sleep(400);
    assert.equal(await page.locator(APPROVE).count(),0,'not painted from the stale copy');
    assert.equal(await page.evaluate(()=>sgDetails.has('s2')),false,'and the stale copy is dropped');
    await page.evaluate(()=>gate.release());
    await page.waitForSelector(APPROVE);
    assert.equal(await page.locator('.sg-changed').count(),0);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

const reports=rig=>{
  for(let i=1;i<=5;i++)rig.add(rig.make.acknowledge('r'+i,{created_at:new Date(Date.now()-(10-i)*60000).toISOString()}));
};

async function checkQueue(t,group,ids,setup) {
  const {page,errors,close}=await open(setup);
  try {
    const messages=group==='message', firstThree=ids.slice(0,3);
    const initial=messages?ids.slice(0,4):[], allReads=messages?ids:firstThree;
    const groupChip='[data-signoff-group="'+group+'"]';
    await page.waitForSelector(groupChip);
    await page.evaluate(ids=>{
      rig.detailGates=ids.map(id=>rig.hold((method,path)=>method==='GET' && path==='/root/signoffs/'+id));
      // Observe the initial recipient lookups before letting the idle callback start reading ahead.
      const idle=window.requestIdleCallback.bind(window);
      const ready=new Promise(resolve=>{rig.allowIdle=resolve;});
      window.requestIdleCallback=(run,options)=>idle(deadline=>ready.then(()=>run(deadline)),options);

      // On a list, recipient reads follow revisions by default. Prefetch passes a no-follow callback.
      // Both go through the real reader and can share the same GET in core.js.
      const trace=rig.trace={recipients:[],queued:[],started:[],completed:[],active:0,peak:0};
      const prefetch=window.sgPrefetch, read=window.sgReadSignoff;
      window.sgPrefetch=(...args)=>{trace.queued.push(args[1]);return prefetch(...args);};
      window.sgReadSignoff=(...args)=>{
        const [,id,follow]=args;
        if(!follow){trace.recipients.push(id);return read(...args);}
        trace.started.push(id);
        trace.peak=Math.max(trace.peak,++trace.active);
        const result=read(...args);
        result.then(s=>{trace.completed.push(s.id);trace.active--;},()=>trace.active--);
        return result;
      };
    },ids);
    const snapshot=()=>page.evaluate(()=>({
      ...rig.trace, cached:[...sgDetails.keys()].sort(),
      wire:rig.log.filter(r=>r.method==='GET' && /^\/root\/signoffs\/[^/?]+$/.test(r.path)).map(r=>[r.path,r.status]),
    }));
    const requests=(rows,done=rows.length)=>rows.map((id,i)=>['/root/signoffs/'+id,i<done?200:undefined]);
    await page.click(groupChip);
    await page.waitForSelector('.focus-queue-row');
    if(messages)await page.waitForFunction(()=>rig.count('GET',/^\/root\/signoffs\/m\d$/)>=4);
    assert.deepEqual(await page.locator('.focus-queue-row').evaluateAll(rows=>rows.map(r=>r.dataset.queueId)),ids);
    const mounted=await snapshot();
    assert.deepEqual(mounted.queued,[]);
    assert.deepEqual(mounted.started,[]);
    assert.deepEqual(mounted.recipients,initial);
    assert.deepEqual(mounted.wire,requests(initial,0));
    assert.deepEqual(mounted.cached,[]);

    await page.evaluate(()=>rig.allowIdle());
    for(const [i,id] of firstThree.entries()) {
      await page.waitForFunction(id=>rig.trace.started.includes(id) &&
        rig.log.some(r=>r.method==='GET' && r.path==='/root/signoffs/'+id && r.status===undefined),id);
      const held=await snapshot();
      t.diagnostic(JSON.stringify({held:id,...held}));
      assert.deepEqual(held.queued,firstThree);
      assert.deepEqual(held.started,firstThree.slice(0,i+1),'one in flight, the others wait');
      assert.equal(held.active,1);
      assert.equal(held.peak,1);
      assert.deepEqual(held.completed,firstThree.slice(0,i));
      assert.deepEqual(held.cached,firstThree.slice(0,i));
      // Releasing m1 frees a recipient slot for m5. The first three share the existing GETs.
      const expected=messages?(i===0?initial:ids):firstThree.slice(0,i+1);
      assert.deepEqual(held.wire,requests(expected,i));
      await page.evaluate(i=>rig.detailGates[i].release(),i);
      await page.waitForFunction(id=>sgDetails.get(id)?.id===id,id);
      if(messages)await page.waitForFunction(([id,name])=>
        document.querySelector('[data-queue-id="'+id+'"] .focus-queue-title')?.textContent===name,[id,'Name '+(i+1)]);
    }
    await page.waitForFunction(()=>!sgPrefetchBusy && !sgPrefetchQueue.length);
    assert.deepEqual((await snapshot()).cached,firstThree);
    await page.evaluate(()=>rig.detailGates.slice(3).forEach(gate=>gate.release()));
    if(messages) {
      const names=ids.map((_,i)=>'Name '+(i+1));
      await page.waitForFunction(names=>names.every((name,i)=>
        document.querySelectorAll('.focus-queue-title')[i]?.textContent===name),names);
      assert.deepEqual(await page.locator('.focus-queue-title').allTextContents(),names);
    }
    const final=await snapshot();
    t.diagnostic(JSON.stringify({group,...final}));
    assert.deepEqual(final.queued,firstThree);
    assert.deepEqual(final.started,firstThree);
    assert.deepEqual(final.completed,firstThree);
    assert.equal(final.active,0);
    assert.equal(final.peak,1);
    assert.deepEqual(final.recipients,messages?ids:[]);
    assert.deepEqual(final.wire,requests(allReads));
    assert.deepEqual(final.cached,allReads);
    assert.deepEqual(await page.evaluate(()=>rig.viewed.filter(key=>key.startsWith('signoff:'))),[]);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
}

browserTest('a queue list reads its first three rows ahead, one at a time',t=>
  checkQueue(t,'message',['m1','m2','m3','m4','m5'],rig=>{
    for(let i=1;i<=5;i++)rig.add(rig.make.approval('m'+i,{operation_name:'telegram_send',
      created_at:new Date(Date.now()-(10-i)*60000).toISOString(),preview:{effects:['To: Name '+i],changes:[]}}));
  }));

browserTest('a read acknowledgement queue reads its first three rows ahead, one at a time',t=>
  checkQueue(t,'read',['r1','r2','r3','r4','r5'],reports));

browserTest('the owner session is read once for two opens',async()=>{
  const {page,errors,close}=await open(three);
  try {
    await page.waitForSelector(chip('s1'));
    await page.click(chip('s1'));
    await page.waitForSelector(APPROVE);
    await page.click(chip('s2'));
    await page.waitForFunction(()=>document.querySelector('.agfocus-surface-title').textContent==='Change s2');
    await page.waitForSelector(APPROVE);
    await sleep(300);
    assert.equal((await gets(page,/^\/session$/)).length,1);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a change event does not empty the read-ahead copies: the next open still paints from the copy',async()=>{
  const {page,errors,close}=await open(three);
  try {
    await page.waitForSelector(chip('s1'));
    await page.click(chip('s1'));
    await page.waitForSelector(APPROVE);
    await page.waitForFunction(()=>rig.log.some(r=>r.method==='GET' && r.path==='/root/signoffs/s2'));
    await sleep(300);
    await page.evaluate(()=>storeNotify('signoffs',null));
    await sleep(600);
    await hold(page,/^\/root\/signoffs\/s2$/);
    await page.click(chip('s2'));
    await page.waitForSelector(APPROVE);   // painted from the copy while the background read is still held
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Change s2');
    await page.evaluate(()=>gate.release());
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('in a queue list, a change event that arrives first keeps the read-ahead copies: the next row still paints from its copy',async t=>{
  const {page,errors,close}=await open(reports);
  try {
    const respond='.sg-detail-footer [data-sg="respond"]:not([disabled])';
    await page.waitForSelector('[data-signoff-group="read"]');
    await page.click('[data-signoff-group="read"]');
    await page.waitForSelector('.focus-queue-row[data-queue-id="r2"]');
    await page.waitForFunction(()=>['r1','r2','r3'].every(id=>sgDetails.has(id) &&
      rig.log.some(r=>r.method==='GET' && r.path==='/root/signoffs/'+id && r.status===200)));
    const {copy,etag}=await page.evaluate(()=>({copy:sgDetails.get('r2'),etag:etagCache.get('/api/root/signoffs/r2').etag}));

    // Mark and hold before the event, so that reading the rows ahead again cannot hide a lost copy.
    const from=await mark(page);
    await hold(page,/^\/root\/signoffs\/r2$/);
    await page.evaluate(()=>storeNotify('signoffs',null));
    await page.waitForFunction(from=>rig.log.slice(from).some(r=>
      r.method==='GET' && r.path.startsWith('/root/signoffs?') && [200,304].includes(r.status)),from);
    const details=(await gets(page,/^\/root\/signoffs\/r[123]$/,from)).map(r=>[r.path,r.status]);
    t.diagnostic(JSON.stringify({list:(await gets(page,/^\/root\/signoffs\?/,from)).map(r=>r.status),details,
      cached:await page.evaluate(()=>[...sgDetails.keys()].sort())}));
    assert.deepEqual(details,[],'the event reads no row again');
    assert.deepEqual(await page.evaluate(()=>sgDetails.get('r2')),copy,'the event keeps the r2 copy');

    await page.click('.focus-queue-row[data-queue-id="r2"]');
    await page.waitForSelector('.sg-row[data-id="r2"] '+respond);   // painted from the copy while the background read is still held
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Report r2');
    const during=await gets(page,/^\/root\/signoffs\/r2$/,from);
    assert.equal(during.length,1,'only the background read has started');
    assert.equal(typeof during[0].ifNoneMatch,'string');
    assert.equal(during[0].ifNoneMatch,etag);
    assert.equal(during[0].status,undefined,'and has not answered yet');
    await page.evaluate(()=>gate.release());
    await page.waitForFunction(from=>rig.log.slice(from).some(r=>r.method==='GET' && r.path==='/root/signoffs/r2' && r.status!==undefined),from);
    const after=await gets(page,/^\/root\/signoffs\/r2$/,from);
    t.diagnostic(JSON.stringify({during:during.map(r=>r.status??'pending'),after:after.map(r=>r.status)}));
    assert.equal(after.length,1);
    assert.equal(after[0].status,304);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('in a queue list, after a row is decided and its change has arrived, the next row still opens from its copy',async t=>{
  const {page,errors,close}=await open(reports);
  try {
    const respond='.sg-detail-footer [data-sg="respond"]:not([disabled])';
    await page.waitForSelector('[data-signoff-group="read"]');
    await page.click('[data-signoff-group="read"]');
    await page.waitForSelector('.focus-queue-row[data-queue-id="r3"]');
    await page.waitForFunction(()=>['r1','r2','r3'].every(id=>sgDetails.has(id) &&
      rig.log.some(r=>r.method==='GET' && r.path==='/root/signoffs/'+id && r.status===200)));
    const {copy,etag}=await page.evaluate(()=>({copy:sgDetails.get('r2'),etag:etagCache.get('/api/root/signoffs/r2').etag}));
    await page.click('.focus-queue-row[data-queue-id="r3"]');
    await page.waitForSelector('.sg-row[data-id="r3"] '+respond);
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Report r3');
    await page.waitForFunction(()=>rig.log.some(r=>r.path==='/root/signoffs/r3' && r.status===304));

    // Deciding r3 opens r2, the most recent one older than it, automatically. Count from before the click so an extra read cannot escape.
    await hold(page,/^\/root\/signoffs\/r2$/);
    const from=await mark(page);
    await page.click(respond);
    await page.waitForSelector('.sg-row[data-id="r2"] '+respond);
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Report r2');
    assert.equal(await page.locator('[data-signoff-group="read"]').getAttribute('aria-current'),'true');
    assert.equal(await page.locator('.focus-queue-row').count(),0);
    const during=await gets(page,/^\/root\/signoffs\/r2$/,from);
    assert.equal(during.length,1,'only the background read has started');
    assert.equal(typeof during[0].ifNoneMatch,'string');
    assert.equal(during[0].ifNoneMatch,etag);
    assert.equal(during[0].status,undefined);
    await page.waitForFunction(()=>rig.signoffs.r3.state==='answered' && storeVersion('signoffs',null)>0);
    const actions=await page.evaluate(from=>rig.log.slice(from).filter(r=>r.path.startsWith('/root/signoffs/'))
      .map(r=>[r.method,r.path,r.status,r.body?.expected_status_revision]),from);
    assert.deepEqual(actions,[['POST','/root/signoffs/r3/respond',200,1],['GET','/root/signoffs/r2',undefined,undefined]]);

    // The list and card have separate debounced listeners. Wait for the list response and for the
    // card to look up the very same in-flight GET before letting either reader have its answer.
    const eventFrom=await page.evaluate(()=>{
      const url='/api/root/signoffs/r2', get=apiReadFlights.get.bind(apiReadFlights);
      const held=get(url);
      apiReadFlights.get=key=>{
        const flight=get(key);
        if(key===url && held && flight===held){rig.joined=true;delete apiReadFlights.get;}
        return flight;
      };
      const start=rig.log.length;
      storeNotify('signoffs',null);
      return start;
    });
    await page.waitForFunction(start=>rig.joined && rig.log.slice(start).some(r=>
      r.method==='GET' && r.path.startsWith('/root/signoffs?') && [200,304].includes(r.status)),eventFrom);
    assert.deepEqual((await gets(page,/^\/root\/signoffs\/r2$/,from)).map(r=>r.status),[undefined]);
    assert.equal(await page.evaluate(()=>sgDetails.has('r3')),false);
    assert.deepEqual(await page.evaluate(()=>sgDetails.get('r2')),copy);
    assert.equal(await page.locator('.sg-row[data-id="r2"] '+respond).isVisible(),true);
    await page.evaluate(()=>gate.release());
    await page.waitForFunction(from=>rig.log.slice(from).some(r=>r.method==='GET' && r.path==='/root/signoffs/r2' && r.status===304),from);
    const after=await gets(page,/^\/root\/signoffs\/r2$/,from);
    assert.equal(after.length,1);
    assert.equal(after[0].status,304);
    assert.deepEqual(await page.evaluate(()=>sgDetails.get('r2')),copy);
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Report r2');
    assert.equal(await page.locator('.sg-row[data-id="r2"] '+respond).isVisible(),true);
    assert.equal(await page.locator('.sg-changed').count(),0);
    t.diagnostic(JSON.stringify({actions,joined:await page.evaluate(()=>rig.joined),
      list:(await gets(page,/^\/root\/signoffs\?/,eventFrom)).map(r=>r.status),checks:after.map(r=>r.status)}));
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a copy is dropped when a list read no longer lists the Signoff as pending, and kept while it does',async()=>{
  const {page,errors,close}=await open(three);
  try {
    await page.waitForSelector(chip('s1'));
    await page.click(chip('s1'));
    await page.waitForSelector(APPROVE);
    await page.waitForFunction(()=>rig.log.some(r=>r.method==='GET' && r.path==='/root/signoffs/s2'));
    await sleep(300);
    assert.equal(await page.evaluate(()=>sgDetails.has('s2')),true);
    // Another Signoff changes and the lists read again: s2 is still pending, so its copy stays.
    await page.evaluate(()=>{rig.signoffs.s3={...rig.signoffs.s3,title:'Changed s3'};return attentionQueue.refreshSignoffs(false,['signoffs']);});
    assert.equal(await page.evaluate(()=>sgDetails.has('s2')),true);
    // s2 is decided elsewhere; the next list read drops its copy.
    await page.evaluate(()=>{rig.signoffs.s2={...rig.signoffs.s2,state:'rejected',status_revision:2};return attentionQueue.refreshSignoffs(false,['signoffs']);});
    assert.equal(await page.evaluate(()=>sgDetails.has('s2')),false);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

// Step 4: a Signoff opened with no copy shows what the chip already knows at once, with its decision buttons off.
browserTest('with the detail still being read, the card shows the title and reason and its Approve is off; it turns on when the detail arrives',async()=>{
  const {page,errors,close}=await open(three);
  try {
    await page.waitForSelector(chip('s1'));
    await hold(page,/^\/root\/signoffs\/s1$/);
    await page.click(chip('s1'));
    await page.waitForSelector('.sg-detail-footer [data-sg="approve"]');
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Change s1');
    assert.equal(await page.locator('.sg-detail-footer [data-sg="approve"]').isDisabled(),true);
    assert.equal(await page.locator('.sg-detail-footer [data-sg="reject"]').isDisabled(),true);
    assert.match(await page.locator('.sg-attention-meta').textContent(),/Because s1/);
    assert.match(await page.locator('.sg-detailnotice').textContent(),/Loading prepared change/);
    assert.equal(await page.locator('.sg-row[data-id="s1"] .sg-rowtitle').textContent(),'Change s1');
    assert.match(await page.locator('.sg-row[data-id="s1"] .sg-state time').textContent(),/ago|Just now/);
    // Nothing can be decided from the header: the buttons do nothing.
    await page.locator('.sg-detail-footer [data-sg="approve"]').evaluate(button=>button.click());
    await sleep(200);
    assert.equal(await page.evaluate(()=>rig.log.filter(r=>r.method==='POST' && /approve$/.test(r.path)).length),0);
    await page.evaluate(()=>gate.release());
    await page.waitForSelector(APPROVE);
    assert.equal(await page.locator('.sg-detailnotice').textContent(),'');
    assert.equal(await page.locator('.sg-detail-footer [data-sg="reject"]').isDisabled(),false);
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

browserTest('a Signoff that is a question or a report shows its header with no decision buttons until the detail arrives',async()=>{
  const {page,errors,close}=await open(rig=>{rig.add(rig.make.acknowledge('r1'));rig.add(rig.make.approval('s2'));});
  try {
    await page.waitForSelector('[data-signoff-group="read"]');
    await hold(page,/^\/root\/signoffs\/r1$/);
    await page.click('[data-signoff-group="read"]');
    // A group of one opens its only card directly.
    await page.waitForSelector('.sg-attention-meta');
    assert.equal(await page.locator('.focus-queue-row').count(),0);
    assert.equal(await page.locator('[data-signoff-group="read"]').getAttribute('aria-current'),'true');
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Report r1');
    assert.deepEqual((await gets(page,/^\/root\/signoffs\/r1$/)).map(r=>[r.status,r.ifNoneMatch]),[[undefined,null]]);
    assert.equal(await page.evaluate(()=>sgDetails.has('r1')),false);
    assert.match(await page.locator('.sg-attention-meta').textContent(),/Because r1/);
    assert.match(await page.locator('.sg-detailnotice').textContent(),/Loading prepared change/);
    assert.equal(await page.locator('.sg-detail-footer button').count(),0);
    await page.evaluate(()=>gate.release());
    await page.waitForSelector('.sg-row[data-id="r1"] .sg-detail-footer [data-sg="respond"]:not([disabled])');
    assert.deepEqual((await gets(page,/^\/root\/signoffs\/r1$/)).map(r=>r.status),[200]);
    assert.equal(await page.evaluate(()=>sgDetails.get('r1')?.id),'r1');
    assert.equal(await page.locator('.sg-detailnotice').textContent(),'');
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Report r1');
    assert.deepEqual(errors,[]);
  } finally { await close(); }
});

// Control each idle turn independently, including callbacks scheduled by a replacement list or card.
const groupChip=group=>'[data-signoff-group="'+group+'"]';
const detailRequests=(ids,status=200)=>ids.map(id=>['/root/signoffs/'+id,status,null]);
const drainQueue=page=>page.waitForFunction(()=>!sgPrefetchBusy && !sgPrefetchQueue.length && !rig.active);
async function controlledQueue(t,group='read') {
  const {page,errors,close}=await open(rig=>{
    for(let i=1;i<=5;i++) {
      const created_at=new Date(Date.now()-(10-i)*60000).toISOString();
      rig.add(rig.make.acknowledge('r'+i,{created_at}));
      rig.add(rig.make.questionnaire('q'+i,{created_at}));
      rig.add(rig.make.approval('m'+i,{created_at,operation_name:'telegram_send',preview:{effects:['To: Name '+i],changes:[]}}));
    }
  });
  t.after(async()=>{await close();assert.deepEqual(errors,[]);});
  await page.waitForSelector(groupChip(group));
  await page.evaluate(()=>{
    const idle=new Map();
    let next=0;
    window.requestIdleCallback=fn=>{idle.set(++next,fn);return next;};
    window.cancelIdleCallback=id=>idle.delete(id);
    rig.runIdle=()=>{
      const batch=[...idle.values()];
      idle.clear();
      for(const fn of batch)fn({didTimeout:false,timeRemaining:()=>20});
    };
    // Count consumers as well as requests. A recipient or a foreground card can share a GET.
    const read=window.sgReadSignoff;
    rig.reads=[];rig.active=rig.peak=0;
    window.sgReadSignoff=async(...args)=>{
      rig.reads.push(args[1]);
      rig.peak=Math.max(rig.peak,++rig.active);
      try {return await read(...args);} finally {rig.active--;}
    };
  });
  await hold(page,group==='message'?/^\/root\/signoffs\/m1$/:/^\/root\/signoffs\/r1$/);
  if(group==='message')await page.evaluate(()=>{
    rig.others=rig.hold((method,path)=>method==='GET' && /^\/root\/signoffs\/m[234]$/.test(path));
  });
  await page.click(groupChip(group));
  await page.waitForSelector('[data-queue-id="'+(group==='message'?'m1':'r1')+'"]');
  const capture=async stage=>{
    const state=await page.evaluate(()=>({
      reads:rig.reads,peak:rig.peak,cached:[...sgDetails.keys()].sort(),revision:sgDetails.get('r1')?.status_revision,
      wire:rig.log.filter(r=>r.method==='GET' && /^\/root\/signoffs\/[^/?]+$/.test(r.path)).map(r=>[r.path,r.status??'pending',r.ifNoneMatch]),
      view:{selected:document.querySelector('#queue [aria-current="true"]')?.dataset.signoffGroup??null,
        title:document.querySelector('.agfocus-surface-title').textContent,
        rows:[...document.querySelectorAll('.focus-queue-row')].map(el=>[el.dataset.queueId,el.querySelector('.focus-queue-title').textContent])},
    }));
    t.diagnostic(JSON.stringify({stage,...state}));
    return state;
  };
  return {page,capture};
}

async function startFirstReport(page) {
  await page.evaluate(()=>rig.runIdle());
  await page.waitForFunction(()=>rig.log.some(r=>r.method==='GET' && r.path==='/root/signoffs/r1' && r.status===undefined));
}

for(const move of ['close','switch'])for(const phase of ['before idle','with the first read held']) {
  browserTest('queue cancellation on '+move+' '+phase,async t=>{
    const {page,capture}=await controlledQueue(t);
    const held=phase!=='before idle', switching=move==='switch';
    if(held)await startFirstReport(page);
    const first=held?['r1']:[];
    assert.deepEqual((await capture('open')).wire,detailRequests(first,'pending'));
    await page.click(groupChip(switching?'question':'read'));
    await page.waitForSelector('[data-queue-id="r1"]',{state:'detached'});
    if(switching)await page.waitForSelector('[data-queue-id="q1"]');
    // A newer copy saved by another reader must survive the old response.
    if(held && switching)await page.evaluate(()=>{sgDetails.set('r1',{...rig.signoffs.r1,status_revision:2,title:'Updated report'});});
    const left=await capture('left');
    await page.evaluate(()=>{rig.runIdle();gate.release();});
    await drainQueue(page);
    const after=await capture('drained');
    const fresh=switching?['q1','q2','q3']:[];
    assert.equal(after.view.selected,switching?'question':null);
    assert.deepEqual(after.view.rows,switching?[1,2,3,4,5].map(i=>['q'+i,'Question q'+i]):[]);
    if(switching)assert.equal(after.view.title,'Questions · 5');
    assert.deepEqual(after.view,left.view);
    assert.deepEqual(after.wire,detailRequests([...first,...fresh]));
    assert.deepEqual(after.cached,[...fresh,...left.cached]);
    assert.equal(after.revision,held && switching?2:undefined);
    assert.ok(after.peak<=1);
  });
}

browserTest('queue cancellation during extension loading stops the first GET before it starts',async t=>{
  const {page,capture}=await controlledQueue(t);
  await page.evaluate(()=>{
    const loading=new Promise(resolve=>{rig.loaded=resolve;});
    window.extensionsLoad=()=>loading;
    rig.runIdle();
  });
  assert.deepEqual((await capture('loading extensions')).reads,['r1']);
  await page.click(groupChip('read'));
  await page.waitForSelector('[data-queue-id="r1"]',{state:'detached'});
  await page.evaluate(()=>{gate.release();rig.loaded();});
  await drainQueue(page);
  const after=await capture('extensions loaded');
  assert.deepEqual(after.wire,[]);
  assert.deepEqual(after.cached,[]);
  assert.equal(after.view.selected,null);
});

browserTest('fresh queue reopened during the old first read gets its own first three in order',async t=>{
  const {page,capture}=await controlledQueue(t);
  await startFirstReport(page);
  await page.click(groupChip('read'));
  await page.waitForSelector('[data-queue-id="r1"]',{state:'detached'});
  await page.click(groupChip('read'));
  await page.waitForSelector('[data-queue-id="r1"]');
  await page.evaluate(()=>{
    rig.runIdle();
    // The old GET already has its gate. Hold the next request to inspect the cache between reads.
    rig.next=rig.hold((method,path)=>method==='GET' && /^\/root\/signoffs\/r\d$/.test(path));
  });
  const reopened=await capture('reopened');
  await page.evaluate(()=>gate.release());
  await page.waitForFunction(()=>rig.count('GET',/^\/root\/signoffs\/r\d$/)>1 || !sgPrefetchBusy);
  const checking=await capture('next request');
  const etag=await page.evaluate(()=>etagCache.get('/api/root/signoffs/r1')?.etag);
  await page.evaluate(()=>rig.next.release());
  await drainQueue(page);
  const after=await capture('fresh queue drained');
  assert.deepEqual(reopened.wire,detailRequests(['r1'],'pending'));
  assert.deepEqual(reopened.view,{selected:'read',title:'To read · 5',rows:[1,2,3,4,5].map(i=>['r'+i,'Report r'+i])});
  assert.deepEqual(after.view,reopened.view);
  assert.equal(typeof etag,'string');
  assert.deepEqual(checking.cached,[]);
  assert.deepEqual(checking.wire,[...detailRequests(['r1']),['/root/signoffs/r1','pending',etag]]);
  assert.deepEqual(after.wire,[...detailRequests(['r1']),['/root/signoffs/r1',304,etag],...detailRequests(['r2','r3'])]);
  assert.deepEqual(after.reads,['r1','r1','r2','r3']);
  assert.deepEqual(after.cached,['r1','r2','r3']);
  assert.equal(after.peak,1);
});

browserTest('queue cancellation leaves the shared first read to the opened card and its own next report',async t=>{
  const {page,capture}=await controlledQueue(t);
  await startFirstReport(page);
  await page.click('[data-queue-id="r1"]');
  await page.waitForFunction(()=>rig.reads.length===2 && document.querySelector('.sg-attention-meta'));
  const shared=await capture('shared with card');
  await page.evaluate(()=>gate.release());
  const respond='.sg-row[data-id="r1"] [data-sg="respond"]:not([disabled])';
  await page.waitForSelector(respond);
  await drainQueue(page);
  const opened=await capture('card ready');
  await page.evaluate(()=>rig.runIdle());
  await drainQueue(page);
  const after=await capture('card idle');
  assert.deepEqual(shared.reads,['r1','r1']);
  assert.deepEqual(shared.wire,detailRequests(['r1'],'pending'));
  assert.deepEqual(opened.view,{selected:'read',title:'Report r1',rows:[]});
  assert.deepEqual(opened.wire,detailRequests(['r1']));
  assert.deepEqual(opened.cached,['r1']);
  assert.deepEqual(after.view,opened.view);
  // Nothing is older than r1, so the card's own next report is the newest one, r5, and not the r2 that the closed list had queued.
  assert.deepEqual(after.wire,detailRequests(['r1','r5']));
  assert.deepEqual(after.cached,['r1','r5']);
  assert.equal(await page.locator(respond).isVisible(),true);
});

browserTest('queue cancellation preserves shared recipient reads and their labels on reopen',async t=>{
  const {page,capture}=await controlledQueue(t,'message');
  await page.waitForFunction(()=>rig.count('GET',/^\/root\/signoffs\/m\d$/)===4);
  await page.evaluate(()=>rig.runIdle());
  await page.waitForFunction(()=>rig.reads.length===5);
  const shared=await capture('shared with recipient');
  await page.click(groupChip('message'));
  await page.waitForSelector('[data-queue-id="m1"]',{state:'detached'});
  await page.evaluate(()=>gate.release());
  // Keep m2 through m4 pending so recipient cache hits cannot hide a stale prefetch.
  await page.waitForFunction(()=>sgDetails.has('m1') && (!sgPrefetchBusy || rig.reads.length>5));
  await page.evaluate(()=>rig.others.release());
  await drainQueue(page);
  const closed=await capture('recipients finished');
  await page.click(groupChip('message'));
  await page.waitForFunction(()=>document.querySelector('[data-queue-id="m5"] .focus-queue-title')?.textContent==='Name 5');
  await page.evaluate(()=>rig.runIdle());
  await drainQueue(page);
  const after=await capture('recipient labels');
  const initial=['m1','m2','m3','m4'];
  assert.deepEqual(shared.reads,[...initial,'m1']);
  assert.deepEqual(shared.wire,detailRequests(initial,'pending'));
  assert.equal(closed.view.selected,null);
  assert.deepEqual(closed.view.rows,[]);
  assert.deepEqual(closed.reads,shared.reads);
  assert.deepEqual(closed.cached,initial);
  assert.deepEqual(after.view,{selected:'message',title:'Messages · 5',rows:[1,2,3,4,5].map(i=>['m'+i,'Name '+i])});
  assert.deepEqual(after.wire,detailRequests([...initial,'m5']));
  assert.deepEqual(after.cached,[...initial,'m5']);
});
