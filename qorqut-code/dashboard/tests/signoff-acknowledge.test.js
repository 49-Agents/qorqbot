'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {spawnSync}=require('node:child_process');
const path=require('node:path');
const chrome=['google-chrome','chromium','chromium-browser'].find(bin=>spawnSync(bin,['--version']).status===0);

test('something to read has its own group, one Acknowledge button, Markdown text and an optional comment line', {skip:!chrome && 'Chrome not installed'},()=>{
  const file=path.join(__dirname,'fixtures/signoff-acknowledge.html');
  const run=spawnSync(chrome,['--headless=new','--no-sandbox','--disable-gpu','--allow-file-access-from-files','--window-size=800,1400','--virtual-time-budget=6000','--dump-dom','file://'+file],{encoding:'utf8',maxBuffer:1<<25});
  assert.equal(run.status,0,run.stderr);
  const match=/<pre id="out"[^>]*>(.*?)<\/pre>/s.exec(run.stdout);
  assert.ok(match,'Fixture must report a result');
  const out=JSON.parse(match[1].replace(/&quot;/g,'"').replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&amp;/g,'&'));
  assert.equal(out.error,undefined,JSON.stringify(out));
  for(const name of ['reportRows','dailyRows','readingView','ownGroup','markdown','oneButton','noAnswerField','commentBox','questionUnchanged','acknowledged','onePost','commentSent','inlineCard','disposed']) assert.equal(out[name],true,name);
  // Acknowledging says nothing: the request is the binding alone.
  assert.equal(out.payload.id,'report');
  assert.equal(out.payload.action,'respond');
  assert.deepEqual(Object.keys(out.payload.body).sort(),['expected_status_revision','idempotency_key','payload_hash','proposal_revision']);
  // Historical brief_submit input Signoffs open in the ordinary detail view without Copy for Expert.
  assert.equal(out.noCopyHelper,true);
  assert.equal(out.histPending.noCopy,true);
  assert.equal(out.histPending.title,'Pending guide');
  assert.equal(out.histPending.itemStatus,'Waiting');
  assert.equal(out.histPending.hasMarkdownHeading,true);
  assert.equal(out.histPending.hasMarkdownStrong,true);
  assert.equal(out.histPending.hasAnswerInput,true);
  assert.deepEqual(out.histPending.buttons,['Ask tomorrow','Send']);
  assert.equal(out.histAnswered.noCopy,true);
  assert.equal(out.histAnswered.title,'Answered guide');
  assert.equal(out.histAnswered.statusTag,'Answered');
  assert.equal(out.histAnswered.hasMarkdownHeading,true);
  assert.equal(out.histAnswered.hasSafeLink,true);
  assert.match(out.histAnswered.savedResponse,/Use a session\./);
  assert.deepEqual(out.histAnswered.buttons,[]);
  assert.equal(out.histCancelled.noCopy,true);
  assert.equal(out.histCancelled.title,'Cancelled guide');
  assert.equal(out.histCancelled.statusTag,'Withdrawn');
  assert.equal(out.histCancelled.previewText,'No longer needed.');
  assert.deepEqual(out.histCancelled.buttons,[]);
});
