'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
let chromium;
try { ({chromium}=require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable=process.env.CHROME_PATH || chromium?.executablePath();
const available=!!chromium && fs.existsSync(executable);
const browserTest=(name,run)=>test(name,{skip:!available && 'Local Playwright Chromium is unavailable'},run);
const root=path.join(__dirname,'..');
const coreSource=fs.readFileSync(path.join(root,'js','core.js'),'utf8');
const avatarHelpers=coreSource.slice(0,coreSource.indexOf('// Task/signoff scope identity:'));

async function panelFixture({sessions,watcher=null,theme='dark',clock=false}={}) {
  const browser=await chromium.launch({headless:true,executablePath:executable});
  const page=await browser.newPage({viewport:{width:900,height:700},deviceScaleFactor:1});
  if(clock)await page.clock.install();
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  await page.setContent('<main id="pane" style="width:720px;padding:16px"><form class="gchat-composer"><textarea rows="1" placeholder="Message"></textarea></form></main>');
  if(theme==='light')await page.evaluate(()=>{document.documentElement.dataset.theme='light';});
  for(const file of ['app.css','css/theme-light.css','css/chat-view.css','css/workflow-panel.css','css/global-chat.css','css/managed-chat.css'])
    await page.addStyleTag({path:path.join(root,file)});
  await page.addScriptTag({content:avatarHelpers});
  await page.evaluate(([rows,watcher])=>{
    window.coreData=value=>value?.data ?? value;
    window.requests=[];
    window.watcher=watcher;
    window.api=async url=>{
      requests.push(url);
      if(url==='/root/sessions?state=active')return {data:{sessions:structuredClone(rows),watcher:structuredClone(window.watcher)}};
      return {};
    };
  },[sessions,watcher]);
  await page.addScriptTag({path:path.join(root,'js','workflow-panel.js')});
  await page.evaluate(()=>{
    const composer=document.querySelector('.gchat-composer');
    const workingTag=document.createElement('span');
    workingTag.className='gchat-working-tag';workingTag.hidden=true;
    composer.append(workingTag);
    window.opened=[];
    window.panelCtrl=chatSessionsPanelMount(composer,{
      agent:{agent_id:'ord',name:'Ordubashy',role:{id:'ordubashy'}},
      visible:()=>true,onChange:()=>{},workingTag,openSession:item=>opened.push(item),
    });
  });
  const rowCount=sessions.filter(item=>!['ended','crashed'].includes(item.state)).length+(watcher?1:0);
  if(rowCount>0){
    await page.waitForFunction(count=>document.querySelectorAll('.wfpanel-agent').length===count,rowCount);
  }else{
    await page.waitForFunction(()=>document.querySelector('.wfpanel-agents')?.textContent==='No active sessions');
  }
  return {browser,page,errors};
}

browserTest('paintSessions hides ended/crashed rows, formats today vs older local times, keeps sort, and styles states',async()=>{
  const now=new Date();
  const todayAt=new Date(now.getTime()-12*60000);
  const olderAt=new Date(now.getFullYear(),now.getMonth(),now.getDate()-2,9,15,0);
  const oldestAt=new Date(now.getFullYear(),now.getMonth(),now.getDate()-3,16,5,0);
  const startedRecently=new Date(now.getTime()-20000);
  const sessions=[
    {id:'s-ended',title:'weekly-report',state:'ended',created_at:todayAt.toISOString()},
    {id:'s-crashed',title:'weekly-report',state:'crashed',created_at:todayAt.toISOString()},
    {id:'s-full',title:'weekly-report',state:'cannot_continue',reason:'Its conversation is too long.',created_at:olderAt.toISOString()},
    {id:'s-queued',title:'weekly-report',state:'queued',created_at:oldestAt.toISOString(),started_at:startedRecently.toISOString()},
    {id:'s-running',title:'weekly-report',state:'running',created_at:todayAt.toISOString()},
  ];
  const {browser,page,errors}=await panelFixture({sessions});
  try {
    const expectedToday=await page.evaluate(iso=>{
      const d=new Date(iso),time=d.toLocaleTimeString([],{hour:'numeric',minute:'2-digit'});
      // Just after midnight, twelve minutes ago was yesterday.
      return d.toDateString()===new Date().toDateString()?time:`${d.toLocaleDateString([],{month:'short',day:'numeric'})}, ${time}`;
    },todayAt.toISOString());
    const expectedOlder=await page.evaluate(iso=>{
      const d=new Date(iso);
      return `${d.toLocaleDateString([],{month:'short',day:'numeric'})}, ${d.toLocaleTimeString([],{hour:'numeric',minute:'2-digit'})}`;
    },olderAt.toISOString());
    const expectedOldest=await page.evaluate(iso=>{
      const d=new Date(iso);
      return `${d.toLocaleDateString([],{month:'short',day:'numeric'})}, ${d.toLocaleTimeString([],{hour:'numeric',minute:'2-digit'})}`;
    },oldestAt.toISOString());

    assert.deepEqual(await page.evaluate(()=>requests),['/root/sessions?state=active']);
    assert.deepEqual(
      await page.locator('.wfpanel-agent').evaluateAll(nodes=>nodes.map(n=>n.dataset.sessionId)),
      ['s-running','s-full','s-queued'],
    );
    const rowTexts=await page.locator('.wfpanel-agent').allTextContents();
    assert.equal(rowTexts[0].toLowerCase().includes('running'),false);
    assert.match(rowTexts[0],new RegExp(`^weekly-report · ${expectedToday.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')} · 12 min$`));
    assert.match(rowTexts[1],new RegExp(`^weekly-report · ${expectedOlder.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')} · cannot continue\\d+ h(?: \\d+ min)?$`));
    assert.equal(rowTexts[2],`weekly-report · ${expectedOldest} · queued<1 min`);
    assert.equal(await page.locator('[data-session-id="s-running"] .wfpanel-session-state .mchat-dots i').count(),3);
    // The pulse never stops while an agent works: animating anything but opacity would restyle the page on every frame.
    assert.deepEqual(await page.evaluate(()=>{
      const pulses=document.getAnimations().filter(a=>a.effect.target.matches('.mchat-dots i'));
      return [pulses.length,[...new Set(pulses.flatMap(a=>a.effect.getKeyframes().flatMap(Object.keys)))].filter(name=>!['offset','easing','composite','computedOffset'].includes(name))];
    }),[6,['opacity']]);
    assert.equal(await page.locator('[data-session-id="s-running"] .wfpanel-session-state').getAttribute('aria-label'),'running');
    assert.equal(await page.locator('[data-session-id="s-full"] .mchat-dots').count(),0);
    assert.equal(await page.locator('[data-session-id="s-full"] .wfpanel-session-state').getAttribute('title'),'Its conversation is too long.');
    assert.equal(await page.locator('[data-session-id="s-queued"] .mchat-dots').count(),0);
    assert.equal(await page.locator('[data-session-id="s-crashed"]').count(),0);
    assert.equal(await page.locator('[data-session-id="s-ended"]').count(),0);
    assert.equal(await page.locator('[data-session-id="s-running"] .wfpanel-session-state.danger').count(),0);

    const avatarsBefore=await page.locator('.wfpanel-agent .wfpanel-agent-mark svg.qorqbot-spirit').evaluateAll(nodes=>nodes.map(n=>n.outerHTML));
    assert.equal(avatarsBefore.length,3);
    assert.ok(new Set(avatarsBefore).size>1,'expected distinct faces across different session ids');
    await page.evaluate(()=>panelCtrl.refresh(true));
    await page.waitForFunction(()=>requests.length===2);
    const avatarsAfter=await page.locator('.wfpanel-agent .wfpanel-agent-mark svg.qorqbot-spirit').evaluateAll(nodes=>nodes.map(n=>n.outerHTML));
    assert.deepEqual(avatarsAfter,avatarsBefore);

    const metrics=await page.evaluate(()=>{
      const probe=colorVar=>{
        const el=document.createElement('span');el.style.color=`var(${colorVar})`;
        document.querySelector('.wfpanel').append(el);
        const color=getComputedStyle(el).color;el.remove();return color;
      };
      const expected={fg:probe('--fg'),fg2:probe('--fg-2')};
      const rows=[...document.querySelectorAll('.wfpanel-agent')].map(row=>{
        const mark=row.querySelector('.wfpanel-agent-mark');
        const title=row.querySelector('.wfpanel-session-title');
        const time=row.querySelector('.wfpanel-session-time');
        const state=row.querySelector('.wfpanel-session-state');
        const duration=row.querySelector('.wfpanel-session-duration');
        const rRect=row.getBoundingClientRect();
        const mRect=mark.getBoundingClientRect();
        // The title is clipped a little outside its text, so that no letter is cut: its text box is compared.
        const tBox=title.getBoundingClientRect(),pad=parseFloat(getComputedStyle(title).paddingTop);
        const tRect={top:tBox.top+pad,bottom:tBox.bottom-pad};
        const tmRect=time.getBoundingClientRect();
        const sRect=state.getBoundingClientRect();
        const dRect=duration.getBoundingClientRect();
        return {
          id:row.dataset.sessionId,
          rowHeight:rRect.height,
          rowRight:rRect.right,
          titleFont:getComputedStyle(title).fontSize,
          stateFont:getComputedStyle(state).fontSize,
          durationFont:getComputedStyle(duration).fontSize,
          durationRight:dRect.right,
          stateRight:sRect.right,
          topDelta:Math.max(Math.abs(tRect.top-sRect.top),Math.abs(tmRect.top-sRect.top),Math.abs(tRect.top-dRect.top),Math.abs(tRect.top-mRect.top)),
          bottomDelta:Math.max(Math.abs(tRect.bottom-sRect.bottom),Math.abs(tmRect.bottom-sRect.bottom),Math.abs(tRect.bottom-dRect.bottom),Math.abs(tRect.bottom-mRect.bottom)),
          stateColor:getComputedStyle(state).color,
          durationColor:getComputedStyle(duration).color,
        };
      });
      return {expected,rows};
    });

    for(const row of metrics.rows){
      assert.equal(row.titleFont,row.stateFont);
      assert.equal(row.titleFont,row.durationFont);
      assert.ok(row.topDelta<=1,`expected aligned tops, got ${row.topDelta}`);
      assert.ok(row.bottomDelta<=1,`expected aligned bottoms/baselines, got ${row.bottomDelta}`);
      assert.ok(row.rowHeight<=25,`expected compact ~24px row, got ${row.rowHeight}`);
      assert.ok(row.durationRight>row.stateRight,`expected duration right of state`);
      assert.ok(Math.abs(row.rowRight-row.durationRight)<=1,`expected duration right-aligned in row`);
      assert.equal(row.stateColor,metrics.expected.fg);
      assert.equal(row.durationColor,metrics.expected.fg2);
    }
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});

browserTest('state colours use theme tokens in light mode too',async()=>{
  const now=new Date().toISOString();
  const sessions=[
    {id:'s-question',title:'weekly-report',state:'question',created_at:now},
    {id:'s-starting',title:'weekly-report',state:'starting',created_at:now},
    {id:'s-crashed',title:'weekly-report',state:'crashed',created_at:now},
    {id:'s-ended',title:'weekly-report',state:'ended',created_at:now},
  ];
  const {browser,page,errors}=await panelFixture({sessions,theme:'light'});
  try {
    const colors=await page.evaluate(()=>{
      const probe=colorVar=>{
        const el=document.createElement('span');el.style.color=`var(${colorVar})`;
        document.querySelector('.wfpanel').append(el);
        const color=getComputedStyle(el).color;el.remove();return color;
      };
      return {
        fg:probe('--fg'),
        question:getComputedStyle(document.querySelector('[data-session-id="s-question"] .wfpanel-session-state')).color,
        starting:getComputedStyle(document.querySelector('[data-session-id="s-starting"] .wfpanel-session-state')).color,
      };
    });
    assert.equal(colors.question,colors.fg);
    assert.equal(colors.starting,colors.fg);
    assert.equal(await page.locator('[data-session-id="s-crashed"]').count(),0);
    assert.equal(await page.locator('[data-session-id="s-ended"]').count(),0);
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});

browserTest('paintSessions shows No active sessions when only ended or crashed sessions exist',async()=>{
  const now=new Date().toISOString();
  const sessions=[
    {id:'s-crashed',title:'weekly-report',state:'crashed',created_at:now},
    {id:'s-ended',title:'weekly-report',state:'ended',created_at:now},
  ];
  const {browser,page,errors}=await panelFixture({sessions});
  try {
    assert.equal(await page.locator('.wfpanel-agent').count(),0);
    assert.equal(await page.locator('.wfpanel-agents').textContent(),'No active sessions');
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});

browserTest('durations format <1 min, min, h min from started_at else created_at and refresh without refetching',async()=>{
  const base=Date.parse('2026-12-19T18:00:00Z');
  const sessions=[
    {id:'s-under',title:'Fresh',state:'running',started_at:new Date(base-45000).toISOString(),created_at:new Date(base-300000).toISOString()},
    {id:'s-mins',title:'Twelve',state:'question',started_at:new Date(base-12*60000).toISOString(),created_at:new Date(base-25*60000).toISOString()},
    {id:'s-hours',title:'Long',state:'queued',started_at:null,created_at:new Date(base-65*60000).toISOString()},
  ];
  const browser=await chromium.launch({headless:true,executablePath:executable});
  const page=await browser.newPage({viewport:{width:900,height:700},deviceScaleFactor:1});
  await page.clock.install({time:base});
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  try {
    await page.setContent('<main id="pane" style="width:720px;padding:16px"><form class="gchat-composer"><textarea rows="1" placeholder="Message"></textarea></form></main>');
    for(const file of ['app.css','css/theme-light.css','css/chat-view.css','css/workflow-panel.css','css/global-chat.css','css/managed-chat.css'])
      await page.addStyleTag({path:path.join(root,file)});
    await page.addScriptTag({content:avatarHelpers});
    await page.evaluate(rows=>{
      window.coreData=value=>value?.data ?? value;
      window.requests=[];
      window.api=async url=>{
        requests.push(url);
        if(url==='/root/sessions?state=active')return {data:{sessions:structuredClone(rows)}};
        return {};
      };
    },sessions);
    await page.addScriptTag({path:path.join(root,'js','workflow-panel.js')});
    await page.evaluate(()=>{
      const composer=document.querySelector('.gchat-composer');
      const workingTag=document.createElement('span');
      workingTag.className='gchat-working-tag';workingTag.hidden=true;
      composer.append(workingTag);
      window.panelCtrl=chatSessionsPanelMount(composer,{
        agent:{agent_id:'ord',name:'Ordubashy',role:{id:'ordubashy'}},
        visible:()=>true,onChange:()=>{},workingTag,openSession:()=>{},
      });
    });
    await page.waitForFunction(()=>document.querySelectorAll('.wfpanel-agent').length===3);
    assert.deepEqual(await page.locator('.wfpanel-session-duration').allTextContents(),['<1 min','12 min','1 h 5 min']);

    // Keep any background refetch pending so only the local duration timer can update the rows.
    await page.evaluate(()=>{window.api=async url=>{requests.push(url);return new Promise(()=>{});};});
    await page.clock.runFor(30000);
    assert.deepEqual(await page.locator('.wfpanel-session-duration').allTextContents(),['1 min','12 min','1 h 5 min']);
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});

browserTest('a session with a long name stays on one line, with its marks level',async()=>{
  const at=minutes=>new Date(Date.now()-minutes*60000).toISOString();
  const {browser,page,errors}=await panelFixture({sessions:[
    {id:'long',title:'Garden show, hall C: seed sellers, tool makers, greenhouse builders, florists and everyone else',state:'running',created_at:at(35)},
    {id:'short',title:'Short',state:'blocked',created_at:at(107)}]});
  try{
    await page.evaluate(()=>{document.querySelector('#pane').style.width='390px';});
    const rows=await page.evaluate(()=>[...document.querySelectorAll('.wfpanel-agent')].map(row=>{
      const middle=node=>{const box=node.getBoundingClientRect();return box.top+box.height/2;};
      const parts=[...row.querySelectorAll('.wfpanel-agent-mark,.wfpanel-session-title,.wfpanel-session-time,.wfpanel-session-state,.wfpanel-session-duration')].map(middle);
      return {height:row.getBoundingClientRect().height,spread:Math.max(...parts)-Math.min(...parts),fits:row.scrollWidth<=row.clientWidth};
    }));
    assert.equal(rows.length,2);
    assert.ok(Math.abs(rows[0].height-rows[1].height)<1,JSON.stringify(rows));
    for(const row of rows){assert.ok(row.spread<=1,JSON.stringify(row));assert.equal(row.fits,true);}
    assert.match(await page.locator('.wfpanel-session-title').first().getAttribute('title'),/everyone else$/);
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});

browserTest('the Watcher is the first row, says its state and last run, and opens as a session does',async()=>{
  const at=new Date(Date.now()-60000).toISOString();
  const watcher={id:'w1',title:'Watcher',state:'running',can_turn_on:false,next_run_at:null,
    last_run:{state:'done',finished_at:at,items:3}};
  const {browser,page,errors}=await panelFixture({watcher,sessions:[{id:'s1',title:'Draft review',state:'running',created_at:at}]});
  try {
    const time=await page.evaluate(iso=>new Date(iso).toLocaleTimeString([],{hour:'numeric',minute:'2-digit'}),at);
    const row=page.locator('.wfpanel-agent').first();
    const title=row.locator('.wfpanel-session-title');
    assert.deepEqual(await page.locator('.wfpanel-agent').evaluateAll(nodes=>nodes.map(n=>n.dataset.sessionId)),['w1','s1']);
    assert.equal(await row.locator('.wfpanel-agent-mark svg.qorqbot-watcher').count(),1);
    assert.equal(await title.textContent(),'Watcher');
    assert.equal(await row.locator('.mchat-dots').count(),1);
    assert.equal(await title.getAttribute('title'),`Last run ${time}: 3 items sent`);
    await title.click();
    assert.deepEqual(await page.evaluate(()=>opened),[{id:'w1',title:'Watcher',watcher:true}]);

    const shown=async change=>{
      await page.evaluate(next=>{Object.assign(window.watcher,next);return panelCtrl.refresh(true);},change);
      return [await row.locator('.wfpanel-session-state').textContent(),await title.getAttribute('title')];
    };
    assert.deepEqual(await shown({state:'waiting',next_run_at:at,last_run:{state:'done',finished_at:at,items:0}}),
      [`next ${time}`,`Last run ${time}: nothing found`]);
    assert.deepEqual(await shown({state:'queued',next_run_at:null,last_run:{state:'abandoned',finished_at:at,items:0}}),
      ['starting soon',`Last run ${time}: did not finish`]);
    assert.deepEqual(await shown({state:'no_client',last_run:null}),['waiting for Claude Code or Codex','']);
    assert.deepEqual(await shown({state:'off',can_turn_on:true,last_run:null}),['off','']);
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});

browserTest('with no sessions the Watcher row stands above a line that says so',async()=>{
  const {browser,page,errors}=await panelFixture({sessions:[],
    watcher:{id:'w1',title:'Watcher',state:'off',can_turn_on:true,next_run_at:null,last_run:null}});
  try {
    assert.equal(await page.locator('.wfpanel-agent').count(),1);
    assert.equal(await page.locator('.wfpanel-none').textContent(),'No other sessions');
    assert.deepEqual(errors,[]);
  }finally{await browser.close();}
});
