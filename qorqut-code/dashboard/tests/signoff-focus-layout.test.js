'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {pathToFileURL}=require('node:url');
const path=require('node:path');
const fs=require('node:fs');
let chromium;
try { ({chromium}=require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable=process.env.CHROME_PATH || chromium?.executablePath();
const available=!!chromium && fs.existsSync(executable);
const browserTest=(name,run)=>test(name,{skip:!available && 'Local Playwright Chromium is unavailable'},run);
const fixture=pathToFileURL(path.join(__dirname,'fixtures/signoff-focus-layout.html')).href;

browserTest('Focus signoff keeps its decision footer visible and preserves guarded decisions',async()=>{
  const browser=await chromium.launch({headless:true,executablePath:executable,args:['--allow-file-access-from-files']});
  try {
    const page=await browser.newPage({viewport:{width:800,height:700}}), errors=[];
    page.on('pageerror',error=>errors.push(error.message));
    await page.goto(fixture);
    const ready=async id=>{await page.evaluate(id=>openItem(id),id);await page.waitForSelector('.sg-detail-footer [data-sg="approve"]:not([disabled])');};
    for(const id of ['long','action','small']) {
      await ready(id);
      const initial=await page.evaluate(()=>{
        const body=document.querySelector('.sg-detail-body'),footer=document.querySelector('.sg-detail-footer'),board=document.querySelector('.agfocus-surface-body');
        const field=document.querySelector('.sg-decision-feedback'), approve=footer.querySelector('[data-sg="approve"]'),reject=footer.querySelector('[data-sg="reject"]');
        const r=e=>e.getBoundingClientRect(), color=e=>getComputedStyle(e).backgroundColor;
        const result={long:body.scrollHeight>body.clientHeight,outer:board.scrollHeight>board.clientHeight,right:Math.abs(r(body).right-r(board).right)<2,bottom:Math.abs(r(footer).bottom-r(board).bottom)<2,left:r(field).right<=r(approve).left,rows:field.rows,wrap:field.wrap,height:r(field).height,effects:document.querySelectorAll('.sg-effects').length,approval:color(approve),quiet:color(reject)};
        body.scrollTop=body.scrollHeight;result.scrolled=body.scrollTop>0;result.bottomAfter=r(footer).bottom;result.bottomBefore=r(board).bottom;
        field.value='Reason\nsecond line';field.dispatchEvent(new Event('input',{bubbles:true}));
        result.rejectColor=color(footer.querySelector('[data-sg="reject"]'));result.approveQuiet=color(footer.querySelector('[data-sg="approve"]'));result.value=field.value;
        field.value='   ';field.dispatchEvent(new Event('input',{bubbles:true}));result.whitespaceColor=color(footer.querySelector('[data-sg="approve"]'));
        field.value='';field.dispatchEvent(new Event('input',{bubbles:true}));result.clearedColor=color(footer.querySelector('[data-sg="approve"]'));
        return result;
      });
      assert.equal(initial.long,id!=='small',id);assert.equal(initial.scrolled,id!=='small',id);assert.equal(initial.outer,false);assert(initial.right&&initial.bottom&&initial.left);assert.equal(initial.bottomAfter,initial.bottomBefore);assert.equal(initial.rows,1);assert.equal(initial.wrap,'off');assert.equal(initial.height,36);assert.equal(initial.effects,0);assert.equal(initial.value,'Reason\nsecond line');assert.notEqual(initial.approval,initial.quiet);assert.equal(initial.rejectColor,initial.approval);assert.equal(initial.approveQuiet,initial.quiet);assert.equal(initial.whitespaceColor,initial.approval);assert.equal(initial.clearedColor,initial.approval);
    }
    await page.setViewportSize({width:360,height:700});await page.evaluate(()=>document.querySelector('.agfocus').style.width='300px');
    assert(await page.evaluate(()=>{const footer=document.querySelector('.sg-detail-footer').getBoundingClientRect();return [...document.querySelectorAll('.sg-detail-footer button,.sg-detail-footer textarea')].every(e=>{const r=e.getBoundingClientRect();return r.width>0&&r.left>=footer.left&&r.right<=footer.right})}));
    await page.setViewportSize({width:800,height:700});await page.evaluate(()=>document.querySelector('.agfocus').style.width='560px');
    await ready('long');await page.focus('[data-sg-edit-field="body"]');await page.fill('[data-sg-edit-field="body"]','Unfinished edit');await page.click('.agfocus-close');
    // Leaving with an edit open saves it first, then leaves.
    await page.waitForFunction(()=>!document.querySelector('.agfocus-signoff-open'));
    assert.deepEqual(await page.evaluate(()=>testHarness.calls.filter(c=>c.url.endsWith('/amend')).map(c=>c.body.changes)),[{body:'Unfinished edit'}]);
    await page.evaluate(()=>{testHarness.calls.length=0;});
    await page.evaluate(()=>testHarness.openGeneric());
    const generic=await page.evaluate(()=>{const s=document.querySelector('.agfocus-surface'),b=s.querySelector('.agfocus-surface-body'),c=s.querySelector('.agfocus-expansion-content'),t=s.querySelector('.agfocus-surface-title');return {title:t.textContent,visible:getComputedStyle(t).display!=='none',background:getComputedStyle(b).backgroundColor,padding:getComputedStyle(c).paddingLeft,border:getComputedStyle(b).borderTopWidth}});
    assert.equal(generic.title,'Reminder');assert(generic.visible);assert.notEqual(generic.background,'rgba(0, 0, 0, 0)');assert.equal(generic.padding,'24px');assert.equal(generic.border,'1px');
    await page.evaluate(()=>{testHarness.holdRead();openItem('action')});await page.waitForTimeout(100);assert.equal(await page.locator('.sg-detail-footer [data-sg="approve"]:not([disabled])').count(),0);assert.equal(await page.evaluate(()=>testHarness.calls.length),0);await page.evaluate(()=>testHarness.releaseRead());await page.waitForSelector('.sg-detail-footer [data-sg="approve"]:not([disabled])');
    await page.click('.sg-detail-footer [data-sg="reject"]');assert.equal(await page.evaluate(()=>testHarness.calls.length),0);
    await page.fill('.sg-decision-feedback','Please revise');await page.click('.sg-detail-footer [data-sg="reject"]');assert.equal(await page.evaluate(()=>testHarness.calls.length),1);assert(await page.locator('.sg-detail-footer [data-sg="reject"]').isDisabled());await page.locator('.sg-detail-footer [data-sg="reject"]').evaluate(e=>e.click());assert.equal(await page.evaluate(()=>testHarness.calls.length),1);assert.match(await page.evaluate(()=>testHarness.calls[0].url),/\/reject$/);assert.equal(await page.evaluate(()=>testHarness.calls[0].body.feedback),'Please revise');await page.evaluate(()=>testHarness.releaseWrite());await page.waitForTimeout(50);
    await ready('short');await page.click('.sg-detail-footer [data-sg="approve"]');assert.equal(await page.evaluate(()=>testHarness.calls.length),2);assert.match(await page.evaluate(()=>testHarness.calls[1].url),/\/approve$/);assert(await page.locator('.sg-detail-footer [data-sg="approve"]').isDisabled());await page.evaluate(()=>testHarness.releaseWrite());await page.waitForTimeout(50);
    assert.deepEqual(errors,[]);
  } finally {await browser.close();}
});


browserTest('a note keeps the button names and moves the shortcut from Approve to Reject',async()=>{
  const browser=await chromium.launch({headless:true,executablePath:executable,args:['--allow-file-access-from-files']});
  try {
    const page=await browser.newPage({viewport:{width:800,height:700}}), errors=[];
    page.on('pageerror',error=>errors.push(error.message));
    await page.goto(fixture);
    const ready=async(id,button='approve')=>{await page.evaluate(id=>openItem(id),id);await page.waitForSelector(`.sg-detail-footer [data-sg="${button}"]:not([disabled])`);};
    const buttons=()=>page.evaluate(()=>Object.fromEntries(['approve','reject'].map(name=>{const b=document.querySelector(`.sg-detail-footer [data-sg="${name}"]`);return [name,{text:b.textContent,main:b.classList.contains('sg-primary-action')}];})));
    const calls=()=>page.evaluate(()=>testHarness.calls.map(call=>({action:call.url.split('/').at(-1),feedback:call.body.feedback,notes:call.body.notes})));
    const settle=async()=>{await page.evaluate(()=>testHarness.releaseWrite());await page.waitForTimeout(50);};
    // No note: Approve is the main button and the shortcut approves.
    await ready('short');
    assert.deepEqual(await buttons(),{approve:{text:'Approve',main:true},reject:{text:'Reject',main:false}});
    await page.focus('.sg-decision-feedback');await page.keyboard.press('Control+Enter');
    assert.deepEqual(await calls(),[{action:'approve',feedback:null,notes:undefined}]);
    await settle();
    // With a note the names stay, Reject becomes the main button and the shortcut rejects.
    await ready('small');
    await page.fill('.sg-decision-feedback','Please revise');
    assert.deepEqual(await buttons(),{approve:{text:'Approve',main:false},reject:{text:'Reject',main:true}});
    await page.focus('.sg-decision-feedback');await page.keyboard.press('Control+Enter');
    assert.deepEqual((await calls())[1],{action:'reject',feedback:'Please revise',notes:undefined});
    await settle();
    // A question has one button, and the shortcut still sends the answer.
    await ready('question','respond');
    await page.fill('.sg-feedback','Next Tuesday');await page.keyboard.press('Control+Enter');
    assert.deepEqual((await calls())[2],{action:'respond',feedback:undefined,notes:'Next Tuesday'});
    assert.deepEqual(errors,[]);
  } finally {await browser.close();}
});


// The strip of waiting Signoffs, mounted above the open one.
async function mountQueue(page) {
  await page.addScriptTag({path:path.join(__dirname,'../js/attention-queue.js')});
  await page.evaluate(()=>{const host=document.createElement('div');host.className='focus-signoff-queue';document.querySelector('.agfocus').prepend(host);attentionQueue.mountSignoffs(host);});
}

browserTest('rows of a Focus list keep their own look, not the one of every Focus button',async()=>{
  const browser=await chromium.launch({headless:true,executablePath:executable,args:['--allow-file-access-from-files']});
  try {
    const page=await browser.newPage({viewport:{width:800,height:700}}), errors=[];
    page.on('pageerror',error=>errors.push(error.message));
    await page.goto(fixture);
    await mountQueue(page);
    await page.locator('[data-signoff-group="email"]').click();
    await page.waitForSelector('.focus-queue-row[data-queue-id="long"]');
    // app.css's grey bordered pill for every Focus button (`.agfocus button:not(.btn)`) does not reach them.
    const look=await page.locator('.focus-queue-row').first().evaluate(row=>{const probe=document.createElement('span');probe.style.color='var(--fg)';row.parentNode.append(probe);
      const fg=getComputedStyle(probe).color;probe.remove();const s=getComputedStyle(row);return {color:s.color,fg,height:s.height,weight:s.fontWeight};});
    assert.equal(look.color,look.fg);assert.equal(look.height,'48px');assert.equal(look.weight,'300');
    assert.deepEqual(errors,[]);
  } finally {await browser.close();}
});

browserTest('attention selection survives refresh and advances at once on a decision, before the server answers',async()=>{
  const browser=await chromium.launch({headless:true,executablePath:executable,args:['--allow-file-access-from-files']});
  try {
    const page=await browser.newPage({viewport:{width:800,height:700}}), errors=[];
    page.on('pageerror',error=>errors.push(error.message));
    await page.goto(fixture);
    await mountQueue(page);
    const chip=id=>page.locator(id==='email'?'[data-signoff-group="email"]':`[data-signoff-key="${id}"]`);
    assert.equal(await chip('email').locator('.focus-group-count').textContent(),'2');
    await chip('email').click();
    // The chip opens the list of emails; a row opens that Signoff.
    await page.waitForSelector('.focus-queue-row[data-queue-id="long"]');
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Emails · 2');
    assert.deepEqual(await page.locator('.focus-queue-row').evaluateAll(rows=>rows.map(r=>r.dataset.queueId)),['long','short']);
    // The list sits straight on the board: the Close bar is hidden and the body has no frame, fill or inset.
    const board=await page.evaluate(()=>{const b=getComputedStyle(document.querySelector('.agfocus-surface-body')),c=getComputedStyle(document.querySelector('.agfocus-expansion-content'));
      return {bar:getComputedStyle(document.querySelector('.agfocus-surface-bar')).display,border:b.borderTopWidth,fill:b.backgroundColor,pad:c.paddingTop+' '+c.paddingLeft};});
    assert.deepEqual(board,{bar:'none',border:'0px',fill:'rgba(0, 0, 0, 0)',pad:'0px 0px'});
    assert.equal(await chip('email').getAttribute('aria-current'),'true');
    await page.locator('.focus-queue-row[data-queue-id="long"]').click();
    assert.equal(await page.locator('.agfocus-surface-action').textContent(),'← Emails');
    assert.notEqual(await page.locator('.agfocus-surface-bar').evaluate(e=>getComputedStyle(e).display),'none');
    await page.waitForSelector('.sg-row[data-id="long"] .sg-detail-footer [data-sg="approve"]:not([disabled])');
    assert.equal(await chip('email').getAttribute('aria-current'),'true');
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Send email to Ada');
    await page.evaluate(()=>attentionQueue.refreshSignoffs());
    assert.equal(await chip('email').getAttribute('aria-current'),'true');
    await page.focus('[data-sg-edit-field="body"]');
    await page.fill('[data-sg-edit-field="body"]','Keep this unsaved text');
    const editor=await page.locator('[data-sg-edit-field="body"]').evaluate(e=>{e.focus();const s=getComputedStyle(e);return {edge:s.borderLeftWidth,color:s.borderLeftColor,fg:s.color,padding:s.paddingLeft}});
    assert.equal(editor.edge,'2px');assert.equal(editor.color,editor.fg);assert.equal(editor.padding,'12px');
    await page.click('[data-sg="cancel-message"]');
    await page.click('.sg-detail-footer [data-sg="approve"]');
    assert.equal(await chip('email').getAttribute('aria-current'),'true');
    // The decision leaves at once and the next email opens straight away (not the list), while the write is still open.
    await page.waitForSelector('.sg-row[data-id="short"] .sg-detail-footer [data-sg="approve"]:not([disabled])');
    assert.equal(await page.locator('.sg-row[data-id="long"]').count(),0);
    assert.equal(await chip('email').getAttribute('aria-current'),'true');
    await page.evaluate(()=>testHarness.releaseWrite());
    // The back button still leads to the list of what is left.
    await page.click('.agfocus-surface-action');
    await page.waitForSelector('.focus-queue-row[data-queue-id="short"]');
    assert.equal(await page.locator('.focus-queue-row').count(),1);
    assert.equal(await page.locator('.agfocus-surface-title').textContent(),'Emails · 1');
    // The list has no Close button: its chip closes it.
    await chip('email').click();
    assert.equal(await page.locator('.focus-queue-row').count(),0);
    assert.equal(await page.locator('[aria-current="true"]').count(),0);
    assert.deepEqual(errors,[]);
  } finally {await browser.close();}
});

browserTest('an editable message refits when the pane narrows without a window resize, so its last lines stay visible',async()=>{
  const browser=await chromium.launch({headless:true,executablePath:executable,args:['--allow-file-access-from-files']});
  try {
    const page=await browser.newPage({viewport:{width:800,height:700}}), errors=[];
    page.on('pageerror',error=>errors.push(error.message));
    await page.goto(fixture);
    await page.evaluate(()=>openItem('short'));await page.waitForSelector('.sg-detail-footer [data-sg="approve"]:not([disabled])');
    const field='[data-sg-edit-field="body"]';
    await page.focus(field);await page.fill(field,Array.from({length:12},(_,i)=>`Line ${i} of a long message that wraps onto more lines once the pane gets narrower than it was.`).join(' '));
    const fit=()=>page.$eval(field,f=>{const set=f.offsetHeight,h=f.style.height;f.style.height='auto';const needed=f.scrollHeight;f.style.height=h;return {set,needed,width:f.clientWidth};});
    const wide=await fit();assert.equal(wide.set,wide.needed);
    await page.evaluate(()=>document.querySelector('.agfocus').style.width='340px');
    await page.waitForFunction(f=>{const e=document.querySelector(f);return e.offsetHeight>0;},field);await page.waitForTimeout(100);
    const narrow=await fit();assert(narrow.width<wide.width);assert(narrow.needed>wide.needed);assert.equal(narrow.set,narrow.needed);
    assert.deepEqual(errors,[]);
  } finally {await browser.close();}
});

browserTest('opening another Signoff with an edit open saves the edit first, and a refused save keeps the edit and the card',async()=>{
  const browser=await chromium.launch({headless:true,executablePath:executable,args:['--allow-file-access-from-files']});
  try {
    const page=await browser.newPage({viewport:{width:800,height:700}}), errors=[];
    page.on('pageerror',error=>errors.push(error.message));
    await page.goto(fixture);
    await page.evaluate(()=>openItem('short'));await page.waitForSelector('.sg-detail-footer [data-sg="approve"]:not([disabled])');
    await page.focus('[data-sg-edit-field="body"]');await page.fill('[data-sg-edit-field="body"]','Saved on the way out');
    await page.evaluate(()=>openItem('action'));
    // The edit is saved as the next revision, then the other Signoff opens.
    await page.waitForFunction(()=>testHarness.calls.some(c=>c.url.endsWith('/amend')));
    await page.waitForSelector('.sg-row[data-id="action"]');
    assert.deepEqual(await page.evaluate(()=>testHarness.calls.filter(c=>c.url.endsWith('/amend')).map(c=>c.body.changes)),[{body:'Saved on the way out'}]);
    // A save the server refuses keeps the card, the text and the reason.
    await page.evaluate(()=>{testHarness.failAmend();openItem('long');});
    await page.waitForSelector('.sg-row[data-id="long"] [data-sg-edit-field="body"]');
    await page.focus('[data-sg-edit-field="body"]');await page.fill('[data-sg-edit-field="body"]','Refused text');await page.click('.agfocus-close');
    await page.waitForFunction(()=>/could not be saved/.test(document.querySelector('.agfocus-expansion-content > .sg-notice')?.textContent||''));
    assert.equal(await page.inputValue('[data-sg-edit-field="body"]'),'Refused text');
    assert.equal(await page.locator('.agfocus-signoff-open').count(),1);
    assert.deepEqual(errors,[]);
  } finally {await browser.close();}
});
