'use strict';
// node --test qorqut-code/dashboard/tests/signoff-whatsapp-file.test.js
// The card one proposed WhatsApp file gets: the recipient, a thumbnail or a kind label, the file's name, kind, size and
// digest, and the caption as the one editable field.
const {test}=require('node:test'), assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm'), path=require('node:path');
const root=path.join(__dirname,'../../..'), read=p=>fs.readFileSync(path.join(root,p),'utf8');
function load(){
  const registered=new Map();
  const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  const box={window:{},registerSignoffRenderer:(op,r)=>registered.set(op,r),SG_MESSAGE_RENDERERS:registered,esc,
    sgField:(l,h)=>`<div class="sg-content-row" data-sg-field="${esc(String(l).toLowerCase())}"><span class="sg-content-label">${esc(l)}</span><span class="sg-content-value">${h}</span></div>`,
    sgNonblank:v=>typeof v==='string'&&v.trim()!=='',sgStringList:v=>Array.isArray(v)&&v.every(x=>typeof x==='string'&&x.trim()!==''),
    sgUnavailable:()=>({ok:false}),sgEqual:(a,b)=>JSON.stringify(a)===JSON.stringify(b),
    sgTextBlock:(t,label)=>`<div class="sg-text" tabindex="0" role="region" aria-label="${esc(label)}">${esc(t)}</div>`};
  box.sgFrozenFields=(preview,type)=>{const cs=(preview&&Array.isArray(preview.changes)?preview.changes:[]).filter(c=>c&&c.kind==='structured'&&c.resource&&c.resource.resource_type===type);
    if(cs.length!==1||!Array.isArray(cs[0].fields))return null;return new Map(cs[0].fields.map(f=>[f.path,f.after]));};
  vm.createContext(box);
  vm.runInContext(read('qorqut-code/extensions/whatsapp/code/qorqut_whatsapp/assets/whatsapp.js'),box);
  return box;
}
const pv=fields=>({changes:[{kind:'structured',resource:{resource_type:'whatsapp_account'},fields:Object.entries(fields).map(([path,after])=>({path,after}))}]});
const SHA='0123456789abcdef'.repeat(4);
const FILE={chat_id:'15551230001@s.whatsapp.net',chat_name:'Dana',file_name:'report.pdf',file_kind:'document',file_mime:'application/pdf',
  file_size:2048,file_sha256:SHA,caption:'Look & see',thumbnail:''};
const card=(fields={})=>load().SG_MESSAGE_RENDERERS.get('whatsapp_send_file').preview(pv({...FILE,...fields}));
test('a file proposal shows the recipient, the file facts and the editable caption',()=>{
  const b=load(), reg=b.SG_MESSAGE_RENDERERS.get('whatsapp_send_file');
  assert.ok(reg,'whatsapp_send_file renderer');assert.equal(reg.message,true);
  const shown=reg.preview(pv(FILE));
  assert.equal(shown.ok,true);
  assert.match(shown.html,/Dana/);
  assert.match(shown.html,/report\.pdf/);
  assert.match(shown.html,/Document/);
  assert.match(shown.html,/2 KB/);
  assert.match(shown.html,/SHA-256 0123456789ab/);
  assert.match(shown.html,/data-sg-edit-field="caption"/);
  assert.match(shown.html,/Look &amp; see/);
  assert.deepEqual([...shown.hiddenResources],['whatsapp_account','jobs']);
});
test('a thumbnail is shown only for a base64 JPEG, otherwise the kind label is',()=>{
  const b=load(), reg=b.SG_MESSAGE_RENDERERS.get('whatsapp_send_file');
  const jpeg=pv({...FILE,file_kind:'image',thumbnail:'data:image/jpeg;base64,AAAA'});
  assert.match(reg.preview(jpeg).html,/<img class="sg-file-thumbnail" alt="" src="data:image\/jpeg;base64,AAAA">/);
  const png=pv({...FILE,file_kind:'image',thumbnail:'data:image/png;base64,AAAA'});
  notImage(reg.preview(png).html);
  notImage(reg.preview(pv(FILE)).html);
  assert.match(card({file_kind:'voice'}).html,/Voice note/);
  assert.match(card({file_kind:'video',file_size:64*1048576}).html,/64\.0 MB/);
});
function notImage(html){assert.doesNotMatch(html,/<img/);assert.match(html,/sg-file-kind-label/);}
test('the file name and the caption are escaped',()=>{
  const shown=card({file_name:'<img src=x onerror=alert(1)>',caption:'<script>alert(1)</script>'});
  assert.doesNotMatch(shown.html,/<img src=x/);
  assert.doesNotMatch(shown.html,/<script>/);
  assert.match(shown.html,/&lt;img src=x onerror=alert\(1\)&gt;/);
  assert.match(shown.html,/&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
});
test('the caption is the only editable field, and an empty one is allowed',()=>{
  const b=load(), reg=b.SG_MESSAGE_RENDERERS.get('whatsapp_send_file');
  assert.equal(reg.values({preview:pv(FILE)}).caption,'Look & see');
  assert.equal(reg.values({preview:pv({...FILE,caption:''})}).caption,'');
  assert.equal(reg.values({preview:{changes:[]}}),null);
  assert.equal(reg.fieldError('caption',''), '');
  assert.equal(reg.fieldError('caption','x'.repeat(1024)), '');
  assert.notEqual(reg.fieldError('caption','x'.repeat(1025)), '');
  assert.notEqual(reg.fieldError('caption','bad\u0000caption'), '');
  assert.notEqual(reg.fieldError('text','anything'), '');
  assert.notEqual(reg.fieldError('caption',null), '');
});
test('a thin preview cannot be approved and the recipient falls back to the phone or nothing',()=>{
  const b=load(), reg=b.SG_MESSAGE_RENDERERS.get('whatsapp_send_file');
  assert.equal(reg.preview(pv({...FILE,file_name:''})).ok,false);
  assert.equal(reg.preview(pv({...FILE,file_kind:''})).ok,false);
  assert.equal(reg.preview({changes:[]}).ok,false);
  assert.equal(reg.preview(null).ok,false);
  assert.equal(reg.recipient(pv(FILE)),'Dana');
  assert.equal(reg.recipient(pv({...FILE,chat_id:'15551234567@s.whatsapp.net',chat_name:'15551234567@s.whatsapp.net'})),'+15551234567');
  assert.equal(reg.recipient(pv({...FILE,chat_id:'123-456@g.us',chat_name:''})),'');
  assert.equal(reg.recipient(null),'');
});