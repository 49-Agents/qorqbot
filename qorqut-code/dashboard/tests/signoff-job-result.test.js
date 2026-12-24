'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../js/signoffs.js'), 'utf8');
const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

function loadStatusHelpers() {
  const statusBlock = source.slice(
    source.indexOf('function sgPlatformStatus'),
    source.indexOf('function sgEmailOutcomeHtml'),
  );
  const itemStart = source.indexOf('function sgItemStatus');
  const itemEnd = source.indexOf('\n}', itemStart) + 2;
  const itemBlock = source.slice(itemStart, itemEnd);
  const context = {
    sgIsAcknowledge: () => false,
    sgIsBrowserAction: () => false,
    sgIsApproveReject: () => false,
  };
  vm.createContext(context);
  vm.runInContext(`${statusBlock}\n${itemBlock}\nthis.sgItemStatus = sgItemStatus;`, context);
  return context.sgItemStatus;
}

function renderExecutionNotice(s, { executionOption = true } = {}) {
  const start = source.indexOf('if (options.execution && s.category === "platform_action" && s.state !== "pending")');
  const endMarker = 'controls += `<p class="sg-notice">${esc(s.execution.error.message)}</p>`;\n    }';
  const end = source.indexOf(endMarker, start) + endMarker.length;
  assert.ok(start > 0 && end > start, 'Expected execution notice block in signoffs.js');
  const block = source.slice(start, end);
  const context = {
    options: { execution: executionOption },
    s,
    verified: true,
    owner: () => true,
    sg: { slug: 'global', executions: new Map() },
    error: null,
    controls: '',
    esc,
    sgPlatformCancellation: () => ({ canCancel: false }),
  };
  vm.createContext(context);
  vm.runInContext(block, context);
  return context.controls;
}

const LABELS = { applied: 'Applied', approved: 'Approved', pending: 'Pending', failed: 'Failed' };

test('internal_change cards show job execution states while leaving synchronous and email signoffs unchanged', () => {
  const itemStatus = loadStatusHelpers();
  assert.equal(itemStatus({ category: 'internal_change', state: 'applied', decision_state: 'approved', execution_state: 'queued' }, LABELS), 'Approved · Queued');
  assert.equal(itemStatus({ category: 'internal_change', state: 'applied', decision_state: 'approved', execution_state: 'failed' }, LABELS), 'Approved · Failed');
  assert.equal(itemStatus({ category: 'internal_change', state: 'applied', decision_state: 'approved', execution_state: 'completed' }, LABELS), 'Approved · Completed');
  assert.equal(itemStatus({ category: 'internal_change', state: 'applied', decision_state: 'approved', execution_state: 'canceled' }, LABELS), 'Approved · Canceled');
  assert.equal(itemStatus({ category: 'internal_change', state: 'applied', decision_state: 'approved', execution_state: 'applied' }, LABELS), 'Applied');
  assert.equal(itemStatus({
    category: 'internal_change',
    state: 'applied',
    decision_state: 'approved',
    execution_state: 'failed',
    outcome: { kind: 'account_email', stage: 'applied', label: 'Sent' },
  }, LABELS), 'Approved · Sent');
});

test('a message with a send time says when it goes out, before and after the approval', () => {
  const start = source.indexOf('const sgSendTime ='), end = source.indexOf('\n}', source.indexOf('function sgItemStatus')) + 2;
  const context = { esc, sjDateTime: at => `[${at}]` };
  vm.createContext(context);
  vm.runInContext(`${source.slice(start, end)}\nthis.status = sgItemStatus; this.html = sgSendTimeHtml;`, context);
  const later = new Date(Date.now() + 3600e3).toISOString(), past = '2026-01-01T00:00:00Z';
  const card = (state, not_before) => context.html({ state, preview: { not_before } });
  assert.ok(card('pending', later).includes(`Goes out [${later}], also if you approve it earlier`));
  assert.match(card('pending', past), /now it goes out as soon as you approve it/);
  assert.ok(card('applied', later).includes(`Not before [${later}]`));
  const settled = more => context.html({ state: 'applied', preview: { not_before: later }, ...more });
  assert.ok(settled({ held_until: later }).includes(`Approved, goes out [${later}]`));
  assert.ok(settled({ execution_state: 'completed' }).includes(`Sent. It was planned for [${later}]`));
  assert.ok(settled({ execution_state: 'canceled', execution: { error: { message: 'it had not gone out yet' } } }).includes('Cancelled: it had not gone out yet'));
  assert.equal(card('pending', undefined), '');
  assert.equal(context.status({ state: 'applied', category: 'internal_change', execution_state: 'queued', held_until: later }, LABELS), `Approved · Goes out [${later}]`);
});

test('detail controls render the failed job error message for an applied internal_change signoff', () => {
  const html = renderExecutionNotice({
    id: 's-1',
    category: 'internal_change',
    state: 'applied',
    execution_state: 'failed',
    execution: {
      state: 'failed',
      error: { code: 'letters_error', message: 'letters_reminder_set is not available to agent identities' },
    },
  });
  assert.match(html, /class="sg-notice">letters_reminder_set is not available to agent identities</);
  assert.doesNotMatch(html, /retry-execution|cancel-execution/);
});
