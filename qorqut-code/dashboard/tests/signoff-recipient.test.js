'use strict';
// node --test qorqut-code/dashboard/tests/signoff-recipient.test.js
// The recipient shown for a Signoff in the queue list: signoffs.js helpers and each extension renderer's `recipient`.
const {test}=require('node:test'), assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm'), path=require('node:path');
const root=path.join(__dirname,'../../..'), read=p=>fs.readFileSync(path.join(root,p),'utf8');
const signoffs=read('qorqut-code/dashboard/js/signoffs.js');
const grab=name=>{const i=signoffs.indexOf(name);let j=signoffs.indexOf('\n}\n',i)+3;return signoffs.slice(i,j);};
function load(){
  const registered=new Map();
  const box={window:{},registerSignoffRenderer:(op,r)=>registered.set(op,r),SG_MESSAGE_RENDERERS:registered,esc:String,sgField:(l,h)=>h,
    sgNonblank:v=>typeof v==='string'&&v.trim()!=='',sgStringList:v=>Array.isArray(v)&&v.every(x=>typeof x==='string'&&x.trim()!==''),
    sgUnavailable:()=>({ok:false}),sgTextBlock:t=>t,sgEmailTextHtml:()=>'',sgEqual:(a,b)=>JSON.stringify(a)===JSON.stringify(b)};
  box.sgFrozenFields=(preview,type)=>{const cs=(preview&&Array.isArray(preview.changes)?preview.changes:[]).filter(c=>c&&c.kind==='structured'&&c.resource&&c.resource.resource_type===type);
    if(cs.length!==1||!Array.isArray(cs[0].fields))return null;return new Map(cs[0].fields.map(f=>[f.path,f.after]));};
  vm.createContext(box);
  vm.runInContext(grab('function sgAddressRecipient')+grab('function sgSignoffRecipient'),box);
  box.sgAddressRecipient=vm.runInContext('sgAddressRecipient',box);box.sgSignoffRecipient=vm.runInContext('sgSignoffRecipient',box);
  for(const p of ['qorqut-code/extensions/whatsapp/code/qorqut_whatsapp/assets/whatsapp.js','qorqut-code/extensions/slack/code/qorqut_slack/assets/slack.js',
    'qorqut-code/extensions/fastmail/code/qorqut_fastmail/assets/fastmail.js','qorqut-code/extensions/google/code/qorqut_google/assets/gmail.js'])vm.runInContext(read(p),box);
  return box;
}
const pv=(type,fields)=>({changes:[{kind:'structured',resource:{resource_type:type},fields:Object.entries(fields).map(([path,after])=>({path,after}))}]});
test('address lists: first address, name form, +N',()=>{
  const {sgAddressRecipient:a}=load();
  assert.equal(a(['ivor@example.com']),'ivor@example.com');assert.equal(a(['a@x.com','b@x.com','c@x.com']),'a@x.com +2');
  assert.equal(a(['Ivor Fields <ivor@example.com>','b@x.com']),'Ivor Fields +1');assert.equal(a(['"Ivor A" <ivor@example.com>']),'Ivor A');
  assert.equal(a(['<ivor@example.com>']),'ivor@example.com');assert.equal(a('solo@x.com'),'solo@x.com');
  assert.equal(a([]),'');assert.equal(a(null),'');assert.equal(a([5,{}]),'');
});
test('WhatsApp and Slack renderers return the name, the phone, or nothing',()=>{
  const b=load();
  const w=pv=>b.sgSignoffRecipient({operation_name:'whatsapp_send',preview:pv});
  const reg=(op)=>b.SG_MESSAGE_RENDERERS.get(op);
  assert.equal(reg('whatsapp_send').recipient(pv('whatsapp_account',{chat_id:'1@s.whatsapp.net',chat_name:' Dana Fielding ',text:'x'})),'Dana Fielding');
  assert.equal(reg('whatsapp_send').recipient(pv('whatsapp_account',{chat_id:'15551234567@s.whatsapp.net',chat_name:'15551234567@s.whatsapp.net',text:'x'})),'+15551234567');
  assert.equal(reg('whatsapp_send').recipient(pv('whatsapp_account',{chat_id:'15551234567@c.us',chat_name:'Unknown',text:'x'})),'+15551234567');
  assert.equal(reg('whatsapp_send').recipient(pv('whatsapp_account',{chat_id:'123-456@g.us',text:'x'})),'');
  assert.equal(reg('whatsapp_send').recipient({changes:[]}),'');assert.equal(reg('whatsapp_send').recipient(null),'');
  assert.equal(w(pv('whatsapp_account',{chat_id:'1555123456789@s.whatsapp.net',text:'x'})),'+1555123456789');
  const s=reg('slack_send');
  assert.equal(s.recipient(pv('slack_account',{conversation_id:'C1',conversation_name:'#general',text:'x'})),'#general');
  assert.equal(s.recipient(pv('slack_account',{conversation_id:'C1',conversation_name:'general',text:'x'})),'#general');
  assert.equal(s.recipient(pv('slack_account',{conversation_id:'D1',conversation_name:'Ada',text:'x'})),'Ada');
  assert.equal(s.recipient(pv('slack_account',{conversation_id:'D1',conversation_name:'D1',text:'x'})),'');
  assert.equal(s.recipient(undefined),'');
});
test('Fastmail and Gmail renderers return the To addresses',()=>{
  const b=load();
  for(const [op,type] of [['fastmail_reply','fastmail_account'],['email_send','fastmail_account'],['gmail_send','gmail_account'],
    ['gmail_forward','gmail_account'],['google_gmail_send','gmail_account'],['google_gmail_forward','gmail_account']]){
    const r=b.SG_MESSAGE_RENDERERS.get(op);assert.ok(r,op);
    assert.equal(r.recipient(pv(type,{from_address:'me@x.com',to:['ivor@example.com'],subject:'s',body:'b'})),'ivor@example.com');
    assert.equal(r.recipient(pv(type,{to:['Ivor <ivor@example.com>','b@x.com','c@x.com']})),'Ivor +2');
    assert.equal(r.recipient(pv(type,{subject:'s'})),'');assert.equal(r.recipient({}),'');
  }
  assert.equal(b.SG_MESSAGE_RENDERERS.get('gmail_send').recipient(pv('fastmail_account',{to:['a@x.com']})),'');
});
test('sgSignoffRecipient: renderer first, then any *_account to, then a To: effect, never throwing',()=>{
  const b=load(),r=s=>b.sgSignoffRecipient(s);
  assert.equal(r({operation_name:'fastmail_send',preview:pv('fastmail_account',{from_address:'m@x.com',to:['a@x.com','b@x.com'],subject:'s',body:'b'})}),'a@x.com +1');
  assert.equal(r({operation_name:'account_email_reply',preview:{...pv('fastmail_account',{to:['Ada L <ada@x.com>']}),effects:['To: other@x.com']}}),'Ada L');
  assert.equal(r({operation_name:'other_op',preview:pv('thing_account',{to:['z@x.com','y@x.com']})}),'z@x.com +1');
  assert.equal(r({operation_name:'other_op',preview:pv('thing_account',{to:'solo@x.com'})}),'solo@x.com');
  assert.equal(r({operation_name:'other_op',preview:{changes:[{kind:'structured',resource:{resource_type:'jobs'},fields:[]}],effects:['Queues a job',{description:'To:   Ada  '}]}}),'Ada');
  assert.equal(r({operation_name:'email_reply',preview:{changes:[{kind:'structured',resource:{resource_type:'jobs'},fields:[{path:'arguments_json',after:'{}'}]}]}}),'');
  for(const odd of [null,undefined,{},{preview:null},{preview:{changes:'x',effects:5}},{preview:{changes:[null,{kind:'structured',resource:null,fields:7}]}},{operation_name:'whatsapp_send',preview:7}])assert.equal(r(odd),'');
});
