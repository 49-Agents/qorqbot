'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const {openChatInput}=require('./chat-input');
let chromium;
try { ({chromium}=require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable=process.env.CHROME_PATH || chromium?.executablePath();
const available=!!chromium && fs.existsSync(executable);
const browserTest=(name,run)=>test(name,{skip:!available && 'Local Playwright Chromium is unavailable'},run);
const root=path.join(__dirname,'..');
const coreSource=fs.readFileSync(path.join(root,'js','core.js'),'utf8');
const avatarHelpers=coreSource.slice(0,coreSource.indexOf('// Task/signoff scope identity:'));

async function fixture() {
  const browser=await chromium.launch({headless:true,executablePath:executable});
  const page=await browser.newPage({viewport:{width:1000,height:800}});
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  await page.setContent('<main id="pane" style="display:flex;flex-direction:column;height:700px;width:800px;min-width:0"></main>');
  for(const file of ['app.css','css/chat-view.css','css/workflow-panel.css','css/global-chat.css','css/managed-chat.css'])await page.addStyleTag({path:path.join(root,file)});
  await page.addScriptTag({content:avatarHelpers});
  await page.evaluate(()=>{
    window.esc=value=>String(value ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    window.$=(selector,host=document)=>host.querySelector(selector);
    window.state={projects:[]};window.coreData=value=>value?.data ?? value;window.evUrl=value=>value;
    window.toast=()=>{};window.requests=[];window.posts=[];window.sessionRows=[];window.sessionError=false;
    window.mainManaged={open:true,phase:'working',activity:'Reading',can_stop:true,pending:[],usage:{tokens:136643,window:1000000}};
    window.EventSource=class extends EventTarget {static CLOSED=2;constructor(url){super();this.url=url;}close(){}};
    window.binding={provider:'codex',conversation_id:'conversation',binding_id:'binding'};
    window.api=async url=>{
      requests.push(url);
      if(url==='/root/sessions?state=active'){
        if(sessionError)throw Error('unavailable');
        return {data:{sessions:structuredClone(sessionRows)}};
      }
      if(url.includes('/commands'))return {commands:[]};
      const session=url.includes('/agents/s-');
      const entries=session ? [
        {id:'brief',position:1,speaker:'user',text:'Manager brief',partial:false},
        {id:'reply',position:2,speaker:'agent',text:'Session reply',partial:false,completion_sequence:4},
      ] : [{id:'main',position:1,speaker:'agent',text:'Main chat',partial:false}];
      return {session:{state:'live',can_send:true,working:true,binding,managed:session ? {
        open:true,phase:'working',activity:'Doing work',can_stop:true,
        pending:[{request_id:'question',kind:'question',questions:[{question:'Answer?',options:[]}]}],
      } : structuredClone(mainManaged)},conversation:binding,entries,inputs:session ? [
        {id:'failed',origin:'owner',input_type:'chat',state:'undelivered',body:'Resend?',binding,sequence:1},
      ] : [],cursor:1};
    };
    window.post=async(url,body)=>{posts.push({url,body});return {last_read_sequence:body.sequence};};
  });
  for(const file of ['feedback','safe-links','san-juan-time','chat-view','slash-commands','workflow-panel','agent-runtime','global-chat'])await page.addScriptTag({path:path.join(root,'js',file+'.js')});
  await page.evaluate(()=>{
    window.mount=()=>{window.controller?.dispose();window.controller=mountGlobalChat(document.querySelector('#pane'),
      {agent_id:'ord',name:'Ordubashy',role:{id:'ordubashy'}},{});};
    mount();
  });
  await page.waitForFunction(()=>document.querySelector('.wfpanel-agents')?.textContent==='No active sessions');
  return {browser,page,errors};
}

browserTest('the same composer strip expands and lists only active session states in order',async()=>{
  const {browser,page,errors}=await fixture();
  try {
    await page.evaluate(()=>{
      sessionRows=[
        {id:'s-ended-new',title:'Ended newer',state:'ended',created_at:'2026-12-18T13:00:00Z'},
        {id:'s-running',title:'Running <img>',state:'running',created_at:'2026-12-18T11:00:00Z'},
        {id:'s-waiting',title:'Waiting',state:'waiting',created_at:'2026-12-18T10:00:00Z'},
        {id:'s-crashed',title:'Crashed',state:'crashed',created_at:'2026-12-18T14:00:00Z'},
        {id:'s-queued',title:'Queued',state:'queued',created_at:'2026-12-18T12:00:00Z'},
        {id:'s-starting',title:'Starting',state:'starting',created_at:'2026-12-18T09:00:00Z'},
      ];
    });
    const head=page.locator('.wfpanel-head');
    assert.equal(await page.locator('.gchat-composer > .wfpanel').count(),1);
    assert.equal(await head.getAttribute('aria-expanded'),'true');
    await head.click();assert.equal(await head.getAttribute('aria-expanded'),'false');
    assert.equal(await page.locator('.wfpanel-agents').isVisible(),false);
    await head.press('Enter');
    await page.waitForFunction(()=>document.querySelectorAll('.wfpanel-agent').length===4);
    assert.deepEqual(await page.locator('.wfpanel-agent').evaluateAll(nodes=>nodes.map(n=>n.dataset.sessionId)),
      ['s-queued','s-running','s-waiting','s-starting']);
    assert.deepEqual(await page.locator('.wfpanel-session-state').allTextContents(),['queued','','waiting','starting']);
    assert.equal(await page.locator('[data-session-id="s-running"] .wfpanel-session-state .mchat-dots i').count(),3);
    assert.equal(await page.locator('[data-session-id="s-running"] .wfpanel-session-state').getAttribute('aria-label'),'running');
    assert.equal(await page.locator('.wfpanel-session-title').nth(1).textContent(),'Running <img>');
    assert.equal(await page.locator('[data-session-id="s-crashed"]').count(),0);
    assert.equal(await page.locator('[data-session-id="s-ended-new"]').count(),0);
    assert.ok(await page.evaluate(()=>requests.includes('/root/sessions?state=active')));
    const firstFaces=await page.locator('.wfpanel-agent .wfpanel-agent-mark svg.qorqbot-spirit').evaluateAll(nodes=>nodes.map(n=>n.outerHTML));
    assert.equal(firstFaces.length,4);
    assert.ok(new Set(firstFaces).size>1);
    await head.click();await head.press('Enter');
    await page.waitForFunction(()=>document.querySelectorAll('.wfpanel-agent').length===4);
    const secondFaces=await page.locator('.wfpanel-agent .wfpanel-agent-mark svg.qorqbot-spirit').evaluateAll(nodes=>nodes.map(n=>n.outerHTML));
    assert.deepEqual(secondFaces,firstFaces);
    assert.equal(await page.locator('.wfpanel-session-duration').count(),4);
    const rowTexts=await page.locator('.wfpanel-agent').allTextContents();
    assert.match(rowTexts[0],/ · .+ · queued(<1 min|\d+ min|\d+ h( \d+ min)?)$/);
    assert.match(rowTexts[1],/ · .+(<1 min|\d+ min|\d+ h( \d+ min)?)$/);
    assert.match(rowTexts[2],/ · .+ · waiting(<1 min|\d+ min|\d+ h( \d+ min)?)$/);
    assert.match(rowTexts[3],/ · .+ · starting(<1 min|\d+ min|\d+ h( \d+ min)?)$/);
    assert.equal(await page.locator('.wfpanel img').count(),0);
    assert.equal(await page.evaluate(()=>requests.some(url=>url.includes('todo_get'))),false);
    assert.equal(await page.locator('.gchat-focus-intent').count(),0);
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});

browserTest('the strip retains the chat activity line and model usage',async()=>{
  const {browser,page,errors}=await fixture();
  try {
    await page.locator('.wfpanel > .mchat-activity').waitFor({state:'visible'});
    assert.equal(await page.locator('.wfpanel .mchat-activity-text').textContent(),'Reading');
    assert.equal(await page.locator('.wfpanel-usage').textContent(),'137k / 1,000k');
    assert.equal(await page.locator('.gchat-send').getAttribute('aria-label'),'Stop');
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});

browserTest('opening a session reuses chat read-only and returns to the main draft',async()=>{
  const {browser,page,errors}=await fixture();
  try {
    await page.evaluate(()=>{sessionRows=[{id:'s-running',title:'Research',state:'running',created_at:'2026-12-18T11:00:00Z'}];});
    await page.locator('.wfpanel-head').click();await page.locator('.wfpanel-head').click();
    await page.getByRole('button',{name:'Research'}).waitFor();
    await openChatInput(page);
    await page.locator('.gchat-composer textarea').fill('Unsent main draft');
    await page.evaluate(()=>{posts=[];});
    await page.getByRole('button',{name:'Research'}).click();
    await page.locator('[data-takeover="session"] .gchat-msg').first().waitFor();
    assert.equal(await page.locator('.gchat-takeover-title').textContent(),'Research');
    assert.match(await page.locator('[data-takeover="session"] .gchat-log').innerText(),/Manager brief/);
    assert.match(await page.locator('[data-takeover="session"] .gchat-log').innerText(),/Session reply/);
    assert.equal(await page.locator('[data-takeover="session"] .gchat-composer').isVisible(),false);
    assert.equal(await page.locator('[data-takeover="session"] .mchat, [data-takeover="session"] .gchat-pending').count(),0);
    await page.evaluate(()=>{
      const form=document.querySelector('[data-takeover="session"] .gchat-composer');
      form.querySelector('textarea').value='Should never send';
      form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
      form.querySelector('.gchat-send').click();
    });
    await page.waitForTimeout(600);
    assert.deepEqual(await page.evaluate(()=>posts),[]);
    assert.ok(await page.evaluate(()=>requests.some(url=>url.startsWith('/root/agents/s-running/chat?'))));
    await page.locator('.gchat-takeover-back').click();
    assert.equal(await page.locator('.gchat-composer textarea').inputValue(),'Unsent main draft');
    assert.equal(await page.locator('[data-takeover="session"]').count(),0);
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});

browserTest('session list errors recover on expansion and a later empty list clears old rows',async()=>{
  const {browser,page,errors}=await fixture();
  try {
    await page.evaluate(()=>{sessionError=true;});
    await page.locator('.wfpanel-head').click();await page.locator('.wfpanel-head').click();
    await page.waitForFunction(()=>document.querySelector('.wfpanel-agents')?.textContent==='Sessions unavailable');
    await page.evaluate(()=>{sessionError=false;sessionRows=[{id:'s-running',title:'Active',state:'running',created_at:'2026-12-17T12:00:00Z'}];});
    await page.locator('.wfpanel-head').click();await page.locator('.wfpanel-head').click();
    await page.getByRole('button',{name:'Active'}).waitFor();
    await page.evaluate(()=>{sessionRows=[{id:'s-ended',title:'Past',state:'ended',created_at:'2026-12-17T12:00:00Z'}];});
    await page.locator('.wfpanel-head').click();await page.locator('.wfpanel-head').click();
    await page.waitForFunction(()=>document.querySelector('.wfpanel-agents')?.textContent==='No active sessions');
    assert.equal(await page.locator('.wfpanel-agent').count(),0);
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});
