'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {pathToFileURL} = require('node:url');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const chrome = ['/opt/google/chrome/chrome', '/usr/bin/google-chrome'].some(file => fs.existsSync(file));
const executable = process.env.CHROME_PATH || (chrome ? null : chromium?.executablePath());
const available = !!chromium && (chrome || (!!executable && fs.existsSync(executable)));
const launch = () => chromium.launch({headless: true, ...(executable ? {executablePath: executable} : {channel: 'chrome'}),
  args: ['--allow-file-access-from-files']});
const browserTest = (name, run) => test(name, {skip: !available && 'No local Chrome or Playwright Chromium'}, run);
const fixture = pathToFileURL(path.join(__dirname, 'fixtures/signoff-session-preview.html')).href;

test('a session start with its structured preview passes the dashboard approval gate', () => {
  const source = fs.readFileSync(path.join(__dirname, '../js/signoffs.js'), 'utf8');
  const start = source.indexOf('  function completePreview(s) {');
  const end = source.indexOf('  function appliedRefresh(s, slug) {', start);
  assert.ok(start >= 0 && end > start, 'the dashboard approval gate is present');
  const completePreview = vm.runInNewContext(source.slice(start, end) + '\ncompletePreview', {
    sgIsDraftReview: s => s.category === 'input_request' && s.input?.kind === 'draft_review',
    sgProposal: () => null,
  });
  const field = (path, after) => ({path, before: null, after});
  const resource = {resource_type: 'session', resource_id: 'new', label: 'Session'};
  const signoff = {state: 'pending', category: 'internal_change', operation_name: 'sessions_start',
    preview: {title: 'Start a session: Research', rationale: '', affected_scope: {kind: 'global'},
      resources: [resource], changes: [{kind: 'structured', resource, fields: [
        field('task', 'q7m4xk · Research'), field('workflow', 'flows/research'), field('type', 'general'),
        field('toolkits', []), field('client', 'configured'), field('model', 'configured'),
        field('effort', 'medium'), field('arguments', {topic: 'bees'}), field('brief', 'Research the topic.'),
      ]}], effects: ['The session opens when there is room.']}};

  assert.equal(completePreview(signoff), true);
  assert.equal(completePreview({...signoff, preview: {...signoff.preview, changes: []}}), false);
  assert.equal(completePreview({...signoff, preview: {...signoff.preview,
    changes: [{kind: 'structured', resource, fields: null}]}}), false);

  const typeRes = {resource_type: 'agent_type', resource_id: 'new', label: 'Agent type'};
  const typeSignoff = {state: 'pending', category: 'internal_change', operation_name: 'sessions_type_save',
    preview: {title: 'Save the agent type garden-tour-film', rationale: '', affected_scope: {kind: 'global'},
      resources: [typeRes], changes: [{kind: 'structured', resource: typeRes, fields: [
        field('id', 'garden-tour-film'), field('title', 'Garden tour film'),
        field('description', 'Cuts tour videos.'), field('instructions', 'Cut the video cleanly.'),
      ]}], effects: ['Writes operations/agents/garden-tour-film/type.yaml. Toolkits: none.']}};
  assert.equal(completePreview(typeSignoff), true);
  assert.equal(completePreview({...typeSignoff, preview: {...typeSignoff.preview, changes: []}}), false);
});

browserTest('creation cards render plain fields with full brief and working Approve/Reject, while edits keep diffs', async () => {
  const browser = await launch();
  try {
    const page = await browser.newPage({viewport: {width: 800, height: 760}, deviceScaleFactor: 1});
    const errors = [];
    page.setDefaultTimeout(6000);
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(fixture);

    const inspectCard = async id => {
      await page.evaluate(id => openItem(id), id);
      await page.waitForSelector(`.sg-row[data-id="${id}"] .sg-detail-footer [data-sg="approve"]:not([disabled])`);
      return page.evaluate(id => {
        const row = document.querySelector(`.sg-row[data-id="${id}"]`);
        const wrap = row.querySelector('.sg-changes-wrap');
        return {
          heading: wrap.querySelector('h3')?.textContent,
          subheadings: [...wrap.querySelectorAll('h4')].map(h => h.textContent),
          labels: [...wrap.querySelectorAll('.sg-change dt')].map(d => d.textContent),
          values: [...wrap.querySelectorAll('.sg-change dd')].map(d => d.textContent),
          noneCount: wrap.querySelectorAll('.sg-none').length,
          arrowCount: wrap.querySelectorAll('.sg-arrow').length,
          moreCount: wrap.querySelectorAll('.sg-more-changes').length,
          wrapText: wrap.textContent,
          fullText: wrap.querySelector('.sg-text')?.textContent || '',
          buttons: [...row.querySelectorAll('.sg-detail-footer .sg-actions button')].map(b => [b.textContent, b.dataset.sg, !b.disabled]),
          overflow: document.documentElement.scrollWidth > innerWidth,
        };
      }, id);
    };

    const sessionCard = await inspectCard('session');
    assert.equal(sessionCard.heading, 'New session');
    assert.deepEqual(sessionCard.subheadings, []);
    assert.deepEqual(sessionCard.labels, ['Task', 'Type', 'Toolkits', 'Client', 'Model', 'Effort', 'Brief']);
    assert.equal(sessionCard.values[0], 'q7m4xk · Find book fairs with stands');
    assert.equal(sessionCard.noneCount, 0);
    assert.equal(sessionCard.arrowCount, 0);
    assert.equal(sessionCard.moreCount, 0);
    assert.doesNotMatch(sessionCard.wrapText, /Proposed change|Show all changes|\bNone\b|→/);
    assert.equal(sessionCard.fullText, await page.evaluate(() => testHarness.LONG_BRIEF));
    assert.deepEqual(sessionCard.buttons, [['Later', 'later', true], ['Approve', 'approve', true], ['Reject', 'reject', true]]);
    assert.equal(sessionCard.overflow, false);

    if (process.env.CARD_LOOK_SHOT) {
      await page.locator('.agfocus-surface').screenshot({path: process.env.CARD_LOOK_SHOT});
    }

    // Approve button sends the approval request.
    await page.click('.sg-row[data-id="session"] .sg-detail-footer [data-sg="approve"]');
    await page.waitForFunction(() => testHarness.calls.length === 1);
    const approveCall = await page.evaluate(() => testHarness.calls[0]);
    assert.match(approveCall.url, /\/session\/approve$/);
    await page.evaluate(() => testHarness.releaseWrite());
    await page.waitForTimeout(50);

    // Schedule creation card renders "New session schedule", When, and full brief.
    const schedCard = await inspectCard('schedule');
    assert.equal(schedCard.heading, 'New session schedule');
    assert.deepEqual(schedCard.labels, ['Workflow', 'Type', 'Client', 'Model', 'Arguments › Topic', 'When', 'Brief']);
    assert.equal(schedCard.noneCount, 0);
    assert.equal(schedCard.arrowCount, 0);
    assert.equal(schedCard.moreCount, 0);
    assert.equal(schedCard.fullText, await page.evaluate(() => testHarness.SCHED_BRIEF));
    assert.deepEqual(schedCard.buttons, [['Later', 'later', true], ['Approve', 'approve', true], ['Reject', 'reject', true]]);

    // Reject button works too.
    await page.click('.sg-row[data-id="schedule"] .sg-detail-footer [data-sg="reject"]');
    await page.waitForFunction(() => testHarness.calls.length === 2);
    const rejectCall = await page.evaluate(() => testHarness.calls[1]);
    assert.match(rejectCall.url, /\/schedule\/reject$/);
    await page.evaluate(() => testHarness.releaseWrite());
    await page.waitForTimeout(50);

    // Edit cards keep their before/after diff and "Show all changes" folding.
    const editCard = await inspectCard('edit');
    assert.equal(editCard.heading, 'Proposed change');
    assert.ok(editCard.arrowCount > 0, 'edit card keeps before -> after arrows');
    assert.equal(editCard.moreCount, 1, 'edit card keeps Show all changes for > 4 fields');

    // Agent type creation card renders "New agent type", ordered fields with full instructions last, and no load error.
    const typeCard = await inspectCard('agentType');
    assert.equal(typeCard.heading, 'New agent type');
    assert.deepEqual(typeCard.subheadings, []);
    assert.deepEqual(typeCard.labels, ['ID', 'Title', 'Description', 'Toolkits', 'Client', 'Model', 'Effort', 'Workflow', 'Instructions']);
    assert.equal(typeCard.values[0], 'garden-tour-film');
    assert.equal(typeCard.noneCount, 0);
    assert.equal(typeCard.arrowCount, 0);
    assert.equal(typeCard.moreCount, 0);
    assert.doesNotMatch(typeCard.wrapText, /Proposed change|Show all changes|\bNone\b|→/);
    assert.equal(typeCard.fullText, await page.evaluate(() => testHarness.TYPE_INSTRUCTIONS));
    assert.equal(await page.locator('.sg-row[data-id="agentType"] .sg-notice').count(), 0);
    assert.doesNotMatch(await page.locator('.sg-row[data-id="agentType"]').innerText(), /could not be loaded/);
    assert.deepEqual(typeCard.buttons, [['Later', 'later', true], ['Approve', 'approve', true], ['Reject', 'reject', true]]);
    assert.equal(typeCard.overflow, false);
    if (process.env.TYPE_CARD_SHOT) {
      await page.locator('.agfocus-surface').screenshot({path: process.env.TYPE_CARD_SHOT});
    }

    // Agent type edit card renders as a Proposed change diff.
    const typeEditCard = await inspectCard('agentTypeEdit');
    assert.equal(typeEditCard.heading, 'Proposed change');
    assert.deepEqual(typeEditCard.subheadings, ['Agent type: garden-tour-film']);
    assert.ok(typeEditCard.arrowCount > 0, 'agent type edit card shows before -> after arrows');
    assert.deepEqual(typeEditCard.buttons, [['Later', 'later', true], ['Approve', 'approve', true], ['Reject', 'reject', true]]);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});
