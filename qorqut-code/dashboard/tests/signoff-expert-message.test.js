'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const escape = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

test('an Expert message uses the Expert icon and displays its exact class and message', () => {
  const queue = fs.readFileSync(path.join(__dirname, '../js/attention-queue.js'), 'utf8');
  const queueBody = queue.slice(queue.indexOf('  const messageOperations='), queue.indexOf('  function paint(host){'));
  const context = {window: {}, esc: escape, T_VIEW_ICON: {}, CHAT_VIEW_ICONS: {}, SG_BELL: ''};
  vm.createContext(context);
  vm.runInContext(`(()=>{${queueBody}\nthis.queue={signoffIcon};})()`, context);
  assert.match(context.queue.signoffIcon({operation_name:'expert_message_send'}), /data-signoff-kind="expert"/);

  const source = fs.readFileSync(path.join(__dirname, '../js/signoffs.js'), 'utf8');
  const common = source.slice(source.indexOf('function sgFrozenFields('), source.indexOf('// Short recipient text'));
  const start = source.indexOf("registerSignoffRenderer('expert_message_send'");
  const render = source.slice(start, source.indexOf('\n});', start) + 4);
  const previewContext = {window: {}, esc: escape, sgEqual: (a,b) => JSON.stringify(a) === JSON.stringify(b),
    sgTextBlock: (text,label) => `<div aria-label="${escape(label)}">${escape(text)}</div>`};
  vm.createContext(previewContext);
  vm.runInContext(`${common}\n${render}\nthis.renderer=window.signoffMessageRenderer('expert_message_send');`, previewContext);
  const fields = [{path:'class_id',after:'legal'},{path:'class_title',after:'Legal <expert>'},{path:'message',after:'Hello <b>world</b>\nSecond line'}];
  const preview = {changes:[{kind:'structured',resource:{resource_type:'expert_message'},fields}]};
  const card = previewContext.renderer.preview(preview);
  assert.equal(card.ok, true);
  assert.equal(previewContext.renderer.recipient(preview), 'Legal <expert>');
  assert.match(card.html, /Legal &lt;expert&gt;/);
  assert.match(card.html, /Hello &lt;b&gt;world&lt;\/b&gt;\nSecond line/);
  assert.equal(previewContext.renderer.preview({changes:[]}).ok, false);
});
