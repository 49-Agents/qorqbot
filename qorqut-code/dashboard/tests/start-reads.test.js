'use strict';
// The start reads the session and the projects at once, and still waits for both.
const {test}=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync(require.resolve('../js/core.js'),'utf8');
const slice=(from,to)=>{const a=source.indexOf(from),b=source.indexOf(to,a);assert.ok(a>=0&&b>a,from);return source.slice(a,b);};
const code=slice('state.session = null;','const evUrl =')+slice('async function loadProject(','async function selectProject(');
const tick=()=>new Promise(resolve=>setImmediate(resolve));

function setup(){
 const calls=[],opened=[],content={innerHTML:''},retry={};
 const ctx={state:{projects:[],project:null},location:{hash:'',search:''},URLSearchParams,ls:()=>'',ovLegacy:()=>undefined,esc:String,
  coreData:body=>{if(body.status!=='ok')throw new Error('No session');return body.data;},
  $:selector=>selector==='#content'?content:retry,selectGlobal:name=>opened.push(name),selectProject:slug=>opened.push(slug),
  api:path=>new Promise((resolve,reject)=>calls.push({path,resolve,reject}))};
 vm.createContext(ctx);vm.runInContext(code,ctx);
 return {ctx,calls,opened,content,retry};
}

test('the session and the projects are asked together and both are awaited',async()=>{
 const {ctx,calls,opened}=setup(),done=ctx.loadProject();
 assert.deepEqual(calls.map(call=>call.path),['/session','/project']);
 calls[1].resolve([{slug:'a'}]);await tick();
 assert.deepEqual(opened,[],'nothing opens before the session is known');
 calls[0].resolve({status:'ok',data:{is_owner:true}});await done;
 assert.deepEqual(opened,['agents']);assert.equal(ctx.state.projects.length,1);assert.equal(ctx.state.session.is_owner,true);
});

test('a failed session still opens; a project read that fails first shows the error screen and nothing is unhandled',async()=>{
 const one=setup(),opened=one.ctx.loadProject();
 one.calls[0].reject(new Error('Down'));one.calls[1].resolve([]);await opened;
 assert.equal(one.ctx.state.session,null);assert.deepEqual(one.opened,['agents']);

 const unhandled=[],note=error=>unhandled.push(error);process.on('unhandledRejection',note);
 try{
  const two=setup(),failed=two.ctx.loadProject();
  two.calls[1].reject(new Error('No projects'));await tick();await tick();
  assert.equal(two.content.innerHTML,'');
  two.calls[0].resolve({status:'ok',data:{}});await failed;
  assert.match(two.content.innerHTML,/Could not load the dashboard.*No projects/);
  assert.equal(two.retry.onclick,two.ctx.loadProject);assert.deepEqual(unhandled,[]);
 }finally{process.off('unhandledRejection',note);}
});
