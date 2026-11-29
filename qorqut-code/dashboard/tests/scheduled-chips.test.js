'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {spawnSync} = require('node:child_process');
const path = require('node:path');
const chrome = ['google-chrome', 'chromium', 'chromium-browser'].find(bin => spawnSync(bin, ['--version']).status === 0);

test('scheduled chips open their panel, say their time and clear their alert', {skip: !chrome && 'Chrome not installed'}, () => {
  const file = path.join(__dirname, 'fixtures/scheduled-chips.html');
  const run = spawnSync(chrome, ['--headless=new', '--no-sandbox', '--disable-gpu', '--allow-file-access-from-files',
    '--window-size=1100,900', '--virtual-time-budget=8000', '--dump-dom', 'file://' + file], {encoding: 'utf8', maxBuffer: 1 << 25});
  assert.equal(run.status, 0, run.stderr);
  const match = /<pre id="out"[^>]*>(.*?)<\/pre>/s.exec(run.stdout);
  assert.ok(match, 'Fixture must report a result');
  const out = JSON.parse(match[1].replace(/&quot;/g, '"').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&'));
  assert.equal(out.error, undefined, JSON.stringify(out));
  // 2 and 6: words, the short time and the title first in the tooltip.
  assert.equal(out.pendingText, true, JSON.stringify(out));
  assert.equal(out.noNull, true);
  assert.equal(out.todayText, true, JSON.stringify(out));
  assert.equal(out.otherText, true, JSON.stringify(out));
  assert.equal(out.noYear, true, JSON.stringify(out));
  assert.equal(out.tooltipFirstLine, true);
  // 1: every chip opens the panel at the When line, and the state's control is there.
  for (const id of ['approved', 'ran', 'expired', 'project', 'pending', 'today']) {
    assert.equal(out['open_' + id], true, id);
    assert.ok(/When:/.test(out['when_' + id] || ''), out['when_' + id]);
  }
  for (const control of ['approved', 'ran', 'expired', 'project', 'today']) assert.equal(out['control_' + control], true, control);
  // 5: the new time replaces the old one in the panel.
  assert.equal(out.changePosted, true);
  assert.ok(/2026|29 Nov|Nov 29|6:30/.test(out.changedWhen || ''), out.changedWhen);
  // The ended item's own alert toast is painted while its panel is closed and while it is open.
  assert.equal(out.toastWhileClosed, true, out.toastHeadline);
  assert.equal(out.toastWhileOpen, true, out.toastHeadline);
  // 3: Acknowledge is a viewed write and its chip leaves the strip.
  assert.equal(out.ackPosted, true);
  assert.equal(out.ackChipGone, true);
});
