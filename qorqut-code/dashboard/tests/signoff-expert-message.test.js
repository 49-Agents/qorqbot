'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const escape = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const source = fs.readFileSync(path.join(__dirname, '../js/signoffs.js'), 'utf8');

function loadPreviewHelpers() {
  const common = source.slice(source.indexOf('function sgFrozenFields('), source.indexOf('// Short recipient text'));
  const start = source.indexOf("registerSignoffRenderer('expert_message_send'");
  const render = source.slice(start, source.indexOf('\n});', start) + 4);
  const previewContext = {
    window: {},
    esc: escape,
    sgEqual: (a, b) => JSON.stringify(a) === JSON.stringify(b),
    sgTextBlock: (text, label) => `<div aria-label="${escape(label)}">${escape(text)}</div>`,
  };
  vm.createContext(previewContext);
  vm.runInContext(`${common}\n${render}\nthis.renderer=window.signoffMessageRenderer('expert_message_send');`, previewContext);
  return previewContext.renderer;
}

function loadOutcomeAndDetailHelpers() {
  const frozenStart = source.indexOf('function sgFrozenFields(');
  const frozenEnd = source.indexOf('const sgUnavailable');
  const statusBlock = source.slice(source.indexOf('function sgPlatformStatus'), source.indexOf('function sgEmailOutcomeHtml'));
  const itemStart = source.indexOf('function sgItemStatus');
  const expertEnd = source.indexOf('\n}', source.indexOf('function sgExpertOutcomeHtml')) + 2;
  const ctrlStart = source.indexOf('if (s.state !== "pending" && s.error?.message');
  const ctrlEnd = source.indexOf('const changedNote =', ctrlStart);
  const retryableLine = source.match(/  const expertExpected = .*;\n  const expertRetryable = .*;/)[0];
  const context = {
    esc: escape,
    sgEqual: (a, b) => JSON.stringify(a) === JSON.stringify(b),
    sgIsAcknowledge: () => false,
    sgIsBrowserAction: () => false,
    sgIsApproveReject: () => false,
    options: {},
  };
  vm.createContext(context);
  vm.runInContext(
    `${source.slice(frozenStart, frozenEnd)}\n${statusBlock}\n${source.slice(itemStart, expertEnd)}\n${retryableLine}\n`
    + `this.sgItemStatus = sgItemStatus;\nthis.sgExpertOutcomeHtml = sgExpertOutcomeHtml;\n`
    + `this.renderControls = (s, {ownerId = 'o1', verified = true, busy = false} = {}) => {\n`
    + `  let controls = ''; const error = null, sg = {error: null}, owner = () => ownerId;\n`
    + `  ${source.slice(ctrlStart, ctrlEnd)}\n  return controls;\n};`,
    context,
  );
  return context;
}

test('an Expert message uses the Expert icon and displays its exact class, session and message', () => {
  const queue = fs.readFileSync(path.join(__dirname, '../js/attention-queue.js'), 'utf8');
  const queueBody = queue.slice(queue.indexOf('  const messageOperations='), queue.indexOf('  function paint(host){'));
  const context = {window: {}, esc: escape, T_VIEW_ICON: {}, CHAT_VIEW_ICONS: {}, SG_BELL: ''};
  vm.createContext(context);
  vm.runInContext(`(()=>{${queueBody}\nthis.queue={signoffIcon};})()`, context);
  assert.match(context.queue.signoffIcon({operation_name:'expert_message_send'}), /data-signoff-kind="expert"/);

  const renderer = loadPreviewHelpers();
  const fields = [{path:'class_id',after:'legal'},{path:'class_title',after:'Legal <expert>'},{path:'message',after:'Hello <b>world</b>\nSecond line'}];
  const preview = {changes:[{kind:'structured',resource:{resource_type:'expert_message'},fields}]};
  const card = renderer.preview(preview);
  assert.equal(card.ok, true);
  assert.equal(renderer.recipient(preview), 'Legal <expert>');
  assert.match(card.html, /Legal &lt;expert&gt; \(legal\)/);
  assert.match(card.html, /Hello &lt;b&gt;world&lt;\/b&gt;\nSecond line/);
  assert.equal(renderer.preview({changes:[]}).ok, false);

  const sessionPreview = {changes:[{kind:'structured',resource:{resource_type:'expert_message'},fields:[
    {path:'class_id',after:'legal'}, {path:'class_title',after:'Legal'},
    {path:'session_id',after:'sess-1'}, {path:'session_name',after:'Contract <review>'},
    {path:'message',after:'Check clause 4'},
  ]}]};
  const sessionCard = renderer.preview(sessionPreview);
  assert.equal(sessionCard.ok, true);
  assert.equal(renderer.recipient(sessionPreview), 'Contract <review> (sess-1) · Legal');
  assert.match(sessionCard.html, /Contract &lt;review&gt; \(sess-1\)/);
  assert.match(sessionCard.html, /Legal \(legal\)/);
  assert.match(sessionCard.html, /Check clause 4/);
  assert.equal(renderer.preview({changes:[{kind:'structured',resource:{resource_type:'expert_message'},fields:[
    {path:'class_id',after:'legal'}, {path:'class_title',after:'Legal'}, {path:'session_id',after:'sess-1'}, {path:'message',after:'x'},
  ]}]}).ok, false);
});

test('Expert message outcome and retry control stay scoped to expert_message_send; every card that was not carried out says why', () => {
  const {sgItemStatus, sgExpertOutcomeHtml, renderControls} = loadOutcomeAndDetailHelpers();
  const labels = {pending:'Pending', approved:'Approved, applying', applied:'Applied', failed:'Failed'};
  const sessionPreview = {changes:[{kind:'structured',resource:{resource_type:'expert_message'},fields:[
    {path:'class_id',after:'legal'}, {path:'class_title',after:'Legal'},
    {path:'session_id',after:'sess-1'}, {path:'session_name',after:'sess-1'}, {path:'message',after:'Hi'},
  ]}]};
  const oldPreview = {changes:[{kind:'structured',resource:{resource_type:'expert_message'},fields:[
    {path:'class_id',after:'legal'}, {path:'class_title',after:'Legal'}, {path:'message',after:'Hi'},
  ]}]};

  assert.equal(sgItemStatus({operation_name:'expert_message_send', state:'approved'}, labels), 'Approved · Awaiting delivery');
  assert.equal(sgItemStatus({operation_name:'expert_message_send', state:'applied', preview:sessionPreview}, labels), 'Approved · Sent');
  assert.equal(sgItemStatus({operation_name:'expert_message_send', state:'applied', preview:oldPreview}, labels), 'Applied');
  assert.equal(sgExpertOutcomeHtml({operation_name:'expert_message_send', state:'applied', preview:oldPreview}), '');
  assert.match(sgExpertOutcomeHtml({operation_name:'expert_message_send', state:'applied', preview:sessionPreview}), /Sent[\s\S]*accepted the message/);
  assert.match(sgExpertOutcomeHtml({operation_name:'expert_message_send', state:'failed', error:{effect_status:'partial_or_uncertain'}}), /Check the conversation/);
  assert.match(sgExpertOutcomeHtml({operation_name:'expert_message_send', state:'failed', error:{code:'busy_elsewhere', retryable:true}}),
    /Let the active answer finish or close that client, then click Retry\./);

  const failed = {id:'s1', operation_name:'expert_message_send', state:'failed', decision:{kind:'approve'},
    error:{code:'still_open_elsewhere', message:'Close Remote Control <client>.', retryable:true}};
  const retryHtml = renderControls(failed);
  assert.match(retryHtml, /Close Remote Control &lt;client&gt;\./);
  assert.match(retryHtml, /data-sg="retry"/);
  assert.doesNotMatch(renderControls({...failed, error:{code:'not_found', message:'Archived.', retryable:false}}), /data-sg="retry"/);
  for (const state of ['failed', 'conflicted']) {
    const other = renderControls({id:'s2', operation_name:'generic_change', state, error:{code:'busy', message:'Other error', retryable:true}});
    assert.match(other, /Other error/);
    assert.doesNotMatch(other, /data-sg=/);
  }
});
