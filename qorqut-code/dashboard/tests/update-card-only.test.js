'use strict';
// node --test qorqut-code/dashboard/tests/update-card-only.test.js
// The corner shows two kinds of notification card: the update card and an urgent note (a time-critical reminder). Every other note
// is dropped, and the update callers mark theirs.
const {test}=require('node:test'), assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm'), path=require('node:path');
const source=name=>fs.readFileSync(path.join(__dirname,'../js',name),'utf8');
test('notify shows a note only when it is marked as an update card or as urgent',()=>{
  class Node {constructor(){this.listeners={};this.style={setProperty(){}};this.classList={add(){},remove(){}};} addEventListener(n,f){this.listeners[n]=f} setAttribute(){} remove(){} }
  const box={children:[],appendChild(n){this.children.push(n)}};
  const ctx={document:{createElement:()=>new Node()},$:()=>box,esc:String,agentGlyph:()=>'',requestAnimationFrame(){},setTimeout:()=>0,clearTimeout(){},Date,Promise};
  vm.createContext(ctx);const s=source('core.js');vm.runInContext(s.slice(s.indexOf('const NOTE_MAX'),s.indexOf('// ---------------------------------------------------------------- byte formatting'))+'\nthis.notify=notify;this.toast=toast;',ctx);
  ctx.notify('plain text');ctx.toast('a toast');ctx.notify({text:'Reply',replyAgentId:'a'});ctx.notify({text:'Due',reminder:true});ctx.notify({text:'Event',icon:'<svg/>'});
  assert.equal(box.children.length,0,'nothing but an update card is shown');
  ctx.notify({text:'Qorqbot 2.0 is ready',update:true,sub:'New version',actions:[{label:'Later',run(){}}]});
  assert.equal(box.children.length,1);assert.match(box.children[0].innerHTML,/Qorqbot 2\.0 is ready/);assert.match(box.children[0].className,/has-actions/);
  ctx.notify({text:'In 5 min: Client call at 3:00 PM',sub:'Time-critical · due now',reminder:true,urgent:true,actions:[{label:'Done',run(){}}]});
  assert.equal(box.children.length,2);assert.match(box.children[1].innerHTML,/In 5 min: Client call/);assert.match(box.children[1].className,/reminder-toast/);
});
test('both update callers mark their note as an update card',()=>{
  assert.match(source('account-gate.js'),/notify\(\{update: true, text: notice\.text, sub: 'New version'/);
  assert.match(source('app-update.js'),/notify\(\{update: true, text, sub: 'Update'/);
});
test('the other corner surfaces stay hidden, but for a card about backups: the setup notices and the Signoff notice host',()=>{
  const css=fs.readFileSync(path.join(__dirname,'../app.css'),'utf8');
  assert.ok(css.includes('.setup-notices:not(:has(> .backup-notice)), .setup-notices > :not(.backup-notice), #sg-toast-host { display: none !important; }'));
  assert.match(fs.readFileSync(path.join(__dirname,'../css/file-viewer.css'),'utf8'),/\.fv-toast \{ display: none !important; \}/);
});
