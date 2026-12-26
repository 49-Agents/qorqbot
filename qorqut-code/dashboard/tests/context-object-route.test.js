'use strict';
// A Context object's address (#/global/context/object/<ref>): the Learning Applier's Context page while Testing mode is on,
// and while it is off the Context graph in Ordubashy's pane with that record selected.
const {test}=require('node:test'), assert=require('node:assert/strict'), fs=require('node:fs'), path=require('node:path'), vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../js/agent-workspace.js'),'utf8');
const ADDRESS='#/global/context/object/node%3Aab12c';

function setup(testing) {
  let answered=false;   // the Testing mode preference is unknown, and so reads as off, until it has been asked for
  const mounted=[], element={classList:{add(){}},replaceChildren(){}};
  const ctx={T_VIEW_LABEL:{},T_VIEW_ICON:{},SVG_BRAIN:'',URLSearchParams,window:{addEventListener(){}},embeddedAgentPane:false,
    workspaceNavigation:0,location:{hash:ADDRESS,pathname:'/',search:''},
    history:{state:null,replaceState(state,_,url){this.state=state;ctx.location.hash=url.slice(url.indexOf('#'));}},
    testingModeReady:async()=>{answered=true;},testingModeEnabled:()=>answered&&testing,
    loadGlobalAgentProfiles:async()=>[{agent_id:'o',role:{id:'ordubashy'}},{agent_id:'la',role:{id:'learning-applier'}}],
    globalRosterAgent:()=>true,ls(){},$:()=>element,document:{createElement:()=>({})},
    contextBrainMount:(host,options)=>{mounted.push(options.ref);return ()=>{};}};
  vm.createContext(ctx);
  vm.runInContext(source,ctx);
  const open=async address=>{
    ctx.location.hash=address;
    await ctx.agentWorkspaceRedirect(ctx.agentWorkspaceLegacyDestination('context',address));
    return {...vm.runInContext('agentWorkspaceRequest',ctx)};
  };
  return {ctx,mounted,open};
}

test('with Testing mode off an object address opens the Context graph with that record, also after a reload',async()=>{
  const {ctx,mounted,open}=setup(false);
  const request={agentId:'o',view:'context_graph',route:'object/node%3Aab12c'};
  assert.deepEqual(await open(ADDRESS),request);
  assert.equal(ctx.location.hash,'#/global/agents');
  assert.deepEqual({...ctx.agentWorkspaceRehydrate()},request,'a reload restores the same view and record');
  const mount=()=>ctx.agentWorkspaceMount({workspaceScope:'global',workspaceRole:'ordubashy',agentId:'o',el:{},view:'context_graph'},'context_graph');
  assert.ok(mount());
  vm.runInContext('agentWorkspaceRequest=null',ctx);
  mount();
  assert.deepEqual(mounted,['node:ab12c','node:ab12c'],'the pane mounted again keeps the record');
  // Only an object's address moves: the other Context pages stay the Learning Applier's.
  assert.equal((await open('#/global/context/people')).agentId,'la');
});

test('with Testing mode on an object address opens the Context page as before',async()=>{
  const {open}=setup(true);
  assert.deepEqual(await open(ADDRESS),{agentId:'la',view:'global_context',route:'object/node%3Aab12c'});
});
