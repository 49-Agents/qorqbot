'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {pathToFileURL} = require('node:url');
const path = require('node:path');
const fs = require('node:fs');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const fixture = pathToFileURL(path.join(__dirname, 'fixtures/signoff-chat-reference.html')).href;

// Real signoffs.js, signoffs.css and Fastmail renderer in Chrome with a mocked API: a Signoff in Chat is one row that opens Focus.
test('chat Signoffs: one row with icon, title, state and age that opens Focus', {skip: !available && 'Local Playwright Chromium is unavailable'}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable, args: ['--allow-file-access-from-files']});
  try {
    const page = await browser.newPage({viewport: {width: 800, height: 900}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(fixture);
    await page.evaluate(() => window.fixtureReady);
    const read = id => page.evaluate(id => read(id), id);

    const email = await read('email');
    assert.equal(email.tag, 'BUTTON');
    assert.equal(email.title, 'Send email to Ada Lindqvist');
    assert.equal(email.word, 'Waiting');
    assert.equal(email.age, '5 min ago');
    assert.equal(email.chevron, '›');
    assert.equal(email.icon, 'fastmail_send');
    assert.equal(email.label, 'Signoff: Send email to Ada Lindqvist, Waiting');
    assert.equal(email.fullWidth, true);
    assert(email.height >= 38 && email.height <= 46, `row height ${email.height}`);

    // Pending rows the owner decides stand out; decided rows and one that is not the owner's to decide are quieter.
    const words = {};
    for (const id of ['email', 'question', 'browser', 'sent', 'rejected', 'answered', 'done', 'other']) {
      const row = await read(id);
      words[id] = [row.word, row.waiting];
      // No content, editor or decision on the row: the row is the only visible button.
      assert.equal(row.visibleButtons, 1, id);
      assert.equal(row.content, 0, id);
      assert.equal(row.clipped, false, id);
      assert(row.height >= 38 && row.height <= 46, `${id} row height ${row.height}`);
    }
    assert.deepEqual(words, {email: ['Waiting', true], question: ['Waiting', true], browser: ['Waiting', true], sent: ['Approved · Sent', false],
      rejected: ['Rejected', false], answered: ['Answered', false], done: ['Done', false], other: ['Waiting', false]});
    const sent = await read('sent');
    assert.equal(sent.age, '2 min ago');
    // The waiting row has the accent edge and a stronger border; a decided row has neither.
    assert.deepEqual([email.edge, sent.edge], ['""', 'none']);
    assert.notEqual(email.border, sent.border);

    // A click, Enter and Space open the Signoff in Focus with its project and id.
    await page.click('.ref:nth-child(2) .sg-chat-row');
    await page.focus('.ref:nth-child(3) .sg-chat-row'); await page.keyboard.press('Enter');
    await page.focus('.ref:nth-child(5) .sg-chat-row'); await page.keyboard.press('Space');
    assert.deepEqual(await page.evaluate(() => focusOpened), [['demo', 'question'], ['demo', 'browser'], ['demo', 'rejected']]);

    // The row follows a decision made elsewhere on its next read.
    await page.evaluate(async () => {
      items.email = {...items.email, state: 'rejected', actionable: false, status_revision: 2, updated_at: new Date().toISOString(), decision: {at: new Date().toISOString(), kind: 'reject'}};
      await Promise.all([...sgViews].map(v => v.refresh()));
    });
    const decided = await read('email');
    assert.deepEqual([decided.word, decided.waiting, decided.age, decided.label], ['Rejected', false, 'Just now', 'Signoff: Send email to Ada Lindqvist, Rejected']);

    // A denied Signoff leaves no title behind, only the error and Retry; an unknown project mounts nothing.
    const denied = await page.evaluate(() => ({row: !row('denied').offsetParent, text: hosts.denied.innerText.replace(/\s+/g, ' ').trim(),
      unavailable, unresolved}));
    assert.equal(denied.row, true);
    assert.equal(denied.text, 'You cannot open this Signoff. Retry');
    assert.deepEqual([...new Set(denied.unavailable)], ['forbidden']);
    assert.equal(denied.unresolved, null);

    // Seeing a row in the chat is not viewing its Signoff.
    assert.deepEqual(await page.evaluate(() => viewedSignoffs), []);
    // The age keeps the shared wording.
    assert.deepEqual(await page.evaluate(() => [0, 5, 60, 1440].map(m => sgChangedAge(new Date(2000000000000 - m * 60000).toISOString(), 2000000000000))),
      ['Just now', '5 min ago', '1 hr ago', '1 d ago']);
    assert.deepEqual(await page.evaluate(() => [sgChangedAge('invalid'), sgChangedAt({}), sgChangedAt({created_at: '2026-11-01T00:00:00Z', updated_at: 'invalid'})]),
      ['', null, '2026-11-01T00:00:00.000Z']);
    // A disposed row leaves the shared refresh.
    assert.equal(await page.evaluate(() => { const before = sgViews.size; views.done.dispose(); return before - sgViews.size; }), 1);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
