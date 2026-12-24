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
    await page.waitForSelector('.focus-queue-row[data-queue-id="r1"]');
    await page.waitForFunction(()=>['r1','r2','r3'].every(id=>sgDetails.has(id) &&
      rig.log.some(r=>r.method==='GET' && r.path==='/root/signoffs/'+id && r.status===200)));
    const {copy,etag}=await page.evaluate(()=>({copy:sgDetails.get('r2'),etag:etagCache.get('/api/root/signoffs/r2').etag}));
    await page.click('.focus-queue-row[data-queue-id="r1"]');
    await page.waitForSelector('.sg-row[data-id="r1"] '+respond);
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Report r1');
    await page.waitForFunction(()=>rig.log.some(r=>r.path==='/root/signoffs/r1' && r.status===304));

    // Deciding r1 opens r2 automatically. Count from before the click so an extra read cannot escape.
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
    await page.waitForFunction(()=>rig.signoffs.r1.state==='answered' && storeVersion('signoffs',null)>0);
    const actions=await page.evaluate(from=>rig.log.slice(from).filter(r=>r.path.startsWith('/root/signoffs/'))
      .map(r=>[r.method,r.path,r.status,r.body?.expected_status_revision]),from);
    assert.deepEqual(actions,[['POST','/root/signoffs/r1/respond',200,1],['GET','/root/signoffs/r2',undefined,undefined]]);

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
    assert.equal(await page.evaluate(()=>sgDetails.has('r1')),false);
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
