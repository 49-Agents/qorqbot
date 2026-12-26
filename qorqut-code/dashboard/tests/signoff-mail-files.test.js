'use strict';
// node --test qorqut-code/dashboard/tests/signoff-mail-files.test.js
// Both mail cards show each file's name, size and type, and the name opens the fixed copy that will be sent.
const {test}=require('node:test'), assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm'), path=require('node:path');
const root=path.join(__dirname,'../../..'), read=p=>fs.readFileSync(path.join(root,p),'utf8');
const grab=(source,name)=>{const i=source.indexOf(name);return source.slice(i,source.indexOf('\n}\n',i)+3);};
function load(){
  const registered=new Map();
  const box={window:{},registerSignoffRenderer:(op,r)=>registered.set(op,r),sgField:(l,h)=>`<div data-f="${l}">${h}</div>`,
    esc:v=>String(v).replace(/[&<>"']/g,c=>'&#'+c.charCodeAt(0)+';'),sgNonblank:v=>typeof v==='string'&&v.trim()!=='',
    sgStringList:v=>Array.isArray(v)&&v.every(x=>typeof x==='string'&&x.trim()!==''),sgUnavailable:()=>({ok:false}),sgTextBlock:t=>t,sgEmailTextHtml:()=>''};
  box.sgFrozenFields=preview=>new Map(Object.entries(preview));
  vm.createContext(box);
  vm.runInContext(grab(read('qorqut-code/dashboard/js/core.js'),'function fmtBytes')+grab(read('qorqut-code/dashboard/js/signoffs.js'),'function sgMailFiles'),box);
  for(const p of ['fastmail/code/qorqut_fastmail/assets/fastmail.js','google/code/qorqut_google/assets/gmail.js'])
    vm.runInContext(read('qorqut-code/extensions/'+p),box);
  return registered;
}
const mail=attachments=>({from_address:'me@example.com',to:['ada@example.com'],subject:'s',body:'b',attachments});
test('both mail cards link each file to the fixed copy of its own extension',()=>{
  const cards=load(), sha='a'.repeat(64);
  for(const [op,extension] of [['fastmail_send','fastmail'],['google_gmail_send','google']]){
    const {html}=cards.get(op).preview(mail([{filename:'a "1".pdf',content_type:'application/pdf',size:59392,sha256:sha}]),[],op);
    assert.ok(html.includes(`href="/api/root/extensions/${extension}/file?sha256=${sha}&#38;name=a%20%221%22.pdf"`),html);
    assert.ok(html.includes('>a &#34;1&#34;.pdf</a> · 58 KB · application/pdf'),html);
    // A card held from before files were named by source has no fixed copy: its names alone.
    const old=cards.get(op).preview(mail([{filename:'a.txt',content_type:'text/plain',sha256:'x'}]),[],op).html;
    assert.ok(old.includes('<li>a.txt</li>')&&!old.includes('<a '),old);
  }
});
