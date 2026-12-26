'use strict';
// The Agents page without an agent menu: a plain visit opens Ordubashy, another agent only what asks for it, and the page's own
// Back, Terminal and Settings buttons.
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
let chromium;
try { ({chromium}=require('playwright')); } catch (_) {}
const executable=process.env.CHROME_PATH || chromium?.executablePath();
const available=!!chromium && fs.existsSync(executable);
const browserTest=(name,run)=>test(name,{skip:!available && 'Local Playwright Chromium is unavailable'},run);
const root=path.join(__dirname,'..');
const SHELL='__qorqut_workspace_terminal__';
const GONE='This agent is no longer active. Its history is kept.';
const STYLES=['app.css','css/shared.css','css/agentpane.css','css/overseer.css','css/global.css','css/agent-workspace.css','css/phone-workspace.css'];

// `link`: ?agent=. `redirect`/`stored`: the workspace a redirect or the history entry asks for. `mode`: how agents run.
async function fixture({link=null,redirect=null,stored=null,mode='managed',testing=true,width=1200,phone=false}={}) {
  const browser=await chromium.launch({headless:true,executablePath:executable});
  const page=await browser.newPage({viewport:{width:phone?390:width,height:800},hasTouch:phone,isMobile:phone});
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  await page.route('http://qorqbot.test/**',route=>route.fulfill({contentType:'text/html',
    body:'<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1"><body class="agent-workspace-app"><main id="content" style="display:flex;height:100vh;min-width:0"></main></body>'}));
  await page.goto('http://qorqbot.test/'+(link?'?agent='+encodeURIComponent(link):'')+'#/global/agents');
  for(const file of STYLES)await page.addStyleTag({path:path.join(root,file)});
  await page.evaluate(({redirect,stored,mode,testing,SHELL})=>{
    window.$=(selector,host=document)=>host.querySelector(selector);
    window.esc=value=>String(value ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    window.state={scope:'global',globalTab:'agents'};window.embeddedAgentPane=false;
    window.said=[];window.say=text=>said.push(text);
    // What the menu used to save: nothing reads it any more.
    window.saved=new Map([['ag:scope:global','applier']]);window.ls=(key,value)=>value===undefined?saved.get(key):saved.set(key,value);
    const agent=(agent_id,display_name,role)=>({agent_id,display_name,role:{id:role},scope:{kind:'ecosystem'}});
    window.globalAgentProfiles=[agent('ord','Ordubashy','ordubashy'),agent('applier','Learning Applier','learning-applier'),agent('watcher','Watcher','watcher')];
    window.loadGlobalAgentProfiles=async()=>globalAgentProfiles.slice();
    window.GLOBAL_ICONS={settings:'<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="8" fill="currentColor"/></svg>'};
    window.testingModeReady=async()=>{};window.testingModeEnabled=()=>testing;window.testingModeSubscribe=()=>()=>{};
    window.testingModeFailed=()=>false;window.testingModeMessage=()=>'';
    window.changeHandlers=[];window.onChange=(kinds,scope,handler)=>{changeHandlers.push(handler);return()=>{};};
    window.agTakeLinkedWorkspace=()=>null;
    let request=redirect;window.agentWorkspaceTakeRequest=()=>{const next=request;request=null;return next;};
    window.agentWorkspaceRehydrate=()=>stored;window.dropped=0;window.agentWorkspaceStore=value=>{if(!value)dropped++;};
    window.agentWorkspaceDescriptorRole=()=>true;window.agentWorkspaceRequest=null;window.agentWorkspaceApplied='null';
    window.allowLeave=true;window.agentWorkspaceCanLeave=async()=>allowLeave;
    window.mounts=[];window.chat=[];window.globalAgentViewActive=null;
    window.mountAgentView=(pane,who)=>{
      mounts.push(who.agent_id);pane.innerHTML='<p>Chat with '+esc(who.display_name)+'</p>';
      window.globalAgentViewActive={showMainChat:async()=>{chat.push('main');return true;},openSession:async item=>{chat.push(item);return true;}};
    };
    window.agentViewDispose=()=>{window.globalAgentViewActive=null;};
    window.mountTerminal=(_id,pane,_stat,base)=>{mounts.push('shell:'+base);pane.textContent='Workspace shell';};window.teardownTerm=()=>{};
    window._agpad=null;window.agpadShownView=p=>p?.view;window.agpadRequestView=(p,view)=>{p.view=view;return true;};
    window.agpadMount=(_name,pane,options)=>{
      window._agpad=options.open?{agentId:options.agentId,view:options.initialView||'focus'}:null;
      pane.hidden=!options.open;pane.closest('.agsplit').classList.toggle('pad-off',!options.open);
      pane.innerHTML='<div class="thead"><div class="ttabs" role="tablist">'+['Focus','Calendar','Context graph','Journal','Agentic layer']
        .map((name,i)=>'<button type="button" class="ttab'+(i?'':' on')+'" role="tab" aria-label="'+name+'"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="8"/></svg></button>').join('')+'</div></div><div class="tbody"></div>';
    };
    // The app around the page: the Settings page replaces it, and coming back renders it again.
    window.visits=[];window.goGlobalTab=tab=>{visits.push(tab);state.globalTab=tab;};
    window.leaveFor=tab=>{state.globalTab=tab;document.querySelector('#content').innerHTML='<p>'+tab+'</p>';window._agpad=null;};
    window.selectGlobal=async tab=>{visits.push('select:'+tab);if(!allowLeave)return;state.globalTab=tab;await renderGlobalAgents(document.querySelector('#content'));};
    window.renderTab=()=>renderGlobalAgents(document.querySelector('#content'));
    window.setMode=next=>{window.agentMode={terminals:()=>next==='terminal'};document.dispatchEvent(new CustomEvent('agent-mode-changed'));};
    window.agentMode={terminals:()=>mode==='terminal'};
  },{redirect,stored,mode,testing,SHELL});
  await page.addScriptTag({path:path.join(root,'js/phone-workspace.js')});
  await page.addScriptTag({path:path.join(root,'js/global-agents.js')});
  await page.evaluate(()=>renderTab());
  return {browser,page,errors,gear:page.locator('.agents-settings'),back:page.locator('.agents-back'),terminal:page.locator('.agents-terminal'),
    mounts:()=>page.evaluate(()=>mounts),said:()=>page.evaluate(()=>said),chat:()=>page.evaluate(()=>chat)};
}
const run=async(options,check)=>{
  const view=await fixture(options);
  try { await check(view); assert.deepEqual(view.errors,[]); }
  finally { await view.browser.close(); }
};
const sessionItem={id:'watcher',title:'Watcher',watcher:true};

browserTest('a plain visit opens Ordubashy whatever the old menu saved; a linked agent has one button back',async()=>{
  await run({},async({page,back,mounts,said})=>{
    assert.deepEqual(await mounts(),['ord']);
    assert.equal(await back.isVisible(),false);
    assert.equal(await page.locator('[data-global-agent],[data-agent-nav-trigger]').count(),0);
    assert.equal(await page.locator('.global-agents').getAttribute('data-workspace-agent'),'ord');
    // The roster changes under the open page: the chat stays.
    await page.evaluate(()=>{globalAgentProfiles.splice(1,1);changeHandlers.forEach(handler=>handler());});
    await page.waitForTimeout(50);
    assert.deepEqual([await mounts(),await said()],[['ord'],[]]);
  });
  await run({link:'applier'},async({page,back,mounts})=>{
    assert.deepEqual(await mounts(),['applier']);
    assert.equal(new URL(page.url()).searchParams.has('agent'),false);
    assert.equal(await page.getByRole('button',{name:'Back to Ordubashy'}).count(),1);
    await back.click();
    assert.deepEqual(await mounts(),['applier','ord']);
    assert.equal(await back.isVisible(),false);
  });
});

browserTest('a stored destination whose agent is gone opens Ordubashy; a link just followed says so, with Settings and Back',async()=>{
  await run({stored:{agentId:'gone',view:'context_graph'}},async({page,mounts,said})=>{
    assert.deepEqual([await mounts(),await said(),await page.evaluate(()=>dropped)],[['ord'],[GONE],1]);
  });
  await run({redirect:{agentId:'gone',view:'global_context'}},async({page,gear,back,mounts})=>{
    assert.deepEqual(await mounts(),[]);
    assert.equal(await page.getByRole('alert').innerText(),GONE);
    await gear.click();
    assert.deepEqual(await page.evaluate(()=>visits),['settings']);
    await page.evaluate(()=>{state.globalTab='agents';});
    await back.click();
    await page.waitForFunction(()=>mounts.length===1);
    assert.deepEqual(await mounts(),['ord']);
  });
});

browserTest('agentsOpen carries the agent itself from any page, and a refused leave is not tried another way',async()=>{
  await run({},async({page,mounts})=>{
    await page.evaluate(()=>leaveFor('settings'));
    assert.equal(await page.evaluate(()=>agentsOpen('applier')),true);
    assert.deepEqual(await mounts(),['ord','applier']);
    await page.evaluate(()=>{leaveFor('settings');allowLeave=false;visits.length=0;});
    assert.equal(await page.evaluate(()=>agentsOpen('applier')),false);
    assert.deepEqual(await page.evaluate(()=>visits),['select:agents']);
    // Nothing of the refused request is left behind for a later visit.
    await page.evaluate(()=>{allowLeave=true;return selectGlobal('agents');});
    assert.deepEqual(await mounts(),['ord','applier','ord']);
    assert.equal(await page.evaluate(()=>saved.get('ag:scope:global')),'applier');
  });
});

browserTest('a link to the Watcher opens Ordubashy with the Watcher’s session',async()=>{
  await run({link:'watcher'},async({page,back,mounts,said,chat})=>{
    await page.waitForFunction(()=>chat.length===1);
    assert.deepEqual([await mounts(),await chat(),await said()],[['ord'],[sessionItem],[]]);
    assert.equal(await back.isVisible(),false);
    assert.equal(await page.evaluate(()=>globalWatcher().agent_id),'watcher');
    await page.evaluate(()=>{chat.length=0;return agentProfileOpen('watcher');});
    assert.deepEqual(await chat(),[sessionItem]);
    await page.evaluate(()=>{leaveFor('settings');chat.length=0;});
    assert.equal(await page.evaluate(()=>agentsOpen('watcher')),true);
    assert.deepEqual(await chat(),[sessionItem]);
  });
});

browserTest('Back waits for the instructions editor to allow leaving',async()=>{
  await run({link:'applier'},async({page,back,mounts})=>{
    await page.evaluate(()=>{_agpad.agenticLayerMount={};allowLeave=false;});
    await back.click();
    await page.waitForTimeout(50);
    assert.deepEqual(await mounts(),['applier']);
    await page.evaluate(()=>{allowLeave=true;});
    await back.click();
    await page.waitForFunction(()=>mounts.length===2);
  });
});

browserTest('Settings is at the top right, level with the pane’s tabs, which end before the buttons at every width',async()=>{
  for(const options of [{width:1200},{width:720},{width:1200,mode:'terminal'},{width:720,mode:'terminal'}])await run(options,async({page,gear,terminal})=>{
    // The narrowest pane the divider allows.
    await page.evaluate(()=>{const split=document.querySelector('.global-agents');split.style.setProperty('--ag-chat-fr','1.5fr');split.style.setProperty('--ag-pane-fr','1fr');});
    const box=await gear.boundingBox(),tab=await page.locator('.ttab.on').boundingBox(),tabs=await page.locator('.thead .ttabs').boundingBox();
    assert.ok(Math.abs(box.y+box.height/2-tab.y-tab.height/2)<2,'level '+JSON.stringify([box,tab,options]));
    assert.ok(Math.abs(options.width-box.x-box.width-16)<1,JSON.stringify(box));
    const first=options.mode==='terminal'?await terminal.boundingBox():box;
    assert.ok(tabs.x+tabs.width<=first.x,JSON.stringify([tabs,first,options]));
    await page.evaluate(()=>{document.documentElement.style.zoom='1.1';});
    await gear.click();
    assert.deepEqual(await page.evaluate(()=>visits),['settings']);
  });
  await run({link:'applier',testing:false},async({page,gear,back})=>{
    assert.equal(await page.locator('.overseer-coming-soon').isVisible(),true);
    await back.click({trial:true});
    await gear.click();
    assert.deepEqual(await page.evaluate(()=>visits),['settings']);
  });
});

// Where the buttons sit on a phone is css/phone-workspace.css; they do not depend on the switch bar.
browserTest('on a phone Settings and Back stay when the switch bar is hidden',async()=>{
  await run({link:'applier',testing:false,phone:true},async({page,gear,back})=>{
    assert.equal(await page.locator('.global-agents.phone-compact').count(),1);
    assert.equal(await page.locator('.phone-switch').isVisible(),false);
    assert.equal(await gear.isVisible(),true);
    assert.equal(await back.isVisible(),true);
    assert.ok((await gear.boundingBox()).height>=44);
    await gear.dispatchEvent('click');
    assert.deepEqual(await page.evaluate(()=>visits),['settings']);
  });
});

browserTest('the Terminal button and the workspace shell exist in Terminals mode only, and follow the mode',async()=>{
  await run({link:SHELL},async({page,terminal,mounts,said})=>{
    assert.equal(await terminal.isVisible(),false);
    assert.deepEqual([await mounts(),await said()],[['ord'],[]]);
    // A late answer: the button appears and the linked shell opens.
    await page.evaluate(()=>setMode('terminal'));
    assert.equal(await terminal.getAttribute('aria-pressed'),'true');
    assert.deepEqual(await mounts(),['ord','shell:/root/workspace-terminal']);
  });
  await run({mode:'terminal'},async({page,terminal,back,mounts,said})=>{
    await terminal.click();
    assert.deepEqual(await mounts(),['ord','shell:/root/workspace-terminal']);
    assert.equal(await back.isVisible(),true);
    const session=page.locator('.global-agent-session'),button=await terminal.boundingBox();
    assert.equal((await session.boundingBox()).width,1200);
    assert.ok((await page.locator('#global-agent-chat').boundingBox()).y>=button.y+button.height);
    await page.evaluate(()=>setMode('managed'));
    assert.equal(await terminal.isVisible(),false);
    assert.deepEqual([(await mounts()).slice(-1),await said()],[['ord'],[]]);
    // The open agent's Chat is mounted again when the mode changes, so it gets or loses its Terminal view.
    await page.evaluate(()=>setMode('terminal'));
    assert.deepEqual((await mounts()).slice(-2),['ord','ord']);
  });
});

test('a link to an agent wins over the page saved from the last visit',async()=>{
  const source=fs.readFileSync(path.join(root,'js/core.js'),'utf8');
  const code=source.slice(source.indexOf('async function loadProject('),source.indexOf('async function selectProject('));
  const open=async(search,hash,savedRoute)=>{
    const location={search,hash},opened=[];
    const load=new Function('location','opened',`const state={projects:[],project:null};
      const loadSession=async()=>{},api=async()=>[],ls=()=>${JSON.stringify(savedRoute)},ovLegacy=()=>undefined,selectGlobal=tab=>opened.push(tab),selectProject=()=>{};
      ${code}return loadProject;`)(location,opened);
    await load();
    return opened;
  };
  assert.deepEqual(await open('?agent=applier','','#/global/settings'),['agents']);
  assert.deepEqual(await open('','','#/global/settings'),['settings']);
  assert.deepEqual(await open('?agent=applier','#/global/settings',''),['settings']);
});

test('keys typed inside a terminal are not dashboard shortcuts',()=>{
  assert.match(fs.readFileSync(path.join(root,'js/agent-shortcuts.js'),'utf8'),/closest\('[^']*,\.xterm,/);
});
