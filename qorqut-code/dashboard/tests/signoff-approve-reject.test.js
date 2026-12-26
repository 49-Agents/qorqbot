'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {spawnSync}=require('node:child_process');
const path=require('node:path');
const chrome=['google-chrome','chromium','chromium-browser'].find(bin=>spawnSync(bin,['--version']).status===0);

test('an ask whose only answers are Approve and Reject also offers Ask tomorrow', {skip:!chrome && 'Chrome not installed'},()=>{
  const file=path.join(__dirname,'fixtures/signoff-approve-reject.html');
  const run=spawnSync(chrome,['--headless=new','--no-sandbox','--disable-gpu','--allow-file-access-from-files','--window-size=800,1400','--virtual-time-budget=8000','--dump-dom','file://'+file],{encoding:'utf8',maxBuffer:1<<25});
  assert.equal(run.status,0,run.stderr);
  const match=/<pre id="out"[^>]*>(.*?)<\/pre>/s.exec(run.stdout);
  assert.ok(match,'Fixture must report a result');
  const out=JSON.parse(match[1].replace(/&quot;/g,'"').replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&amp;/g,'&'));
  assert.equal(out.error,undefined,JSON.stringify(out));
  assert.deepEqual(out.p1Buttons,[['Ask tomorrow','ask-tomorrow',null,false],['Reject','respond','reject',false],['Approve','respond','approve',false]]);
  assert.equal(out.p1Choices,0);
  assert.equal(out.p1Placeholder,'Add a note (optional)');
  assert.equal(out.p1PrimaryApprove,true);
  // Each button sends the ordinary respond request with its own choice and the note, if any.
  assert.deepEqual(out.posts,[{id:'p1',action:'respond',choices:['approve'],notes:'Ship it'},{id:'p2',action:'respond',choices:['reject'],notes:''}]);
  // An answered one says Approved or Rejected; any other ask keeps its own words.
  assert.deepEqual(out.statuses,['Approved','Rejected','Waiting']);
  // Any other ask keeps its choices and Send.
  assert.deepEqual(out.otherButtons,[['Ask tomorrow','ask-tomorrow',null,false],['Send','respond',null,false]]);
  assert.equal(out.otherChoices,3);
  assert.equal(out.otherPlaceholder,'Something else…');
});
