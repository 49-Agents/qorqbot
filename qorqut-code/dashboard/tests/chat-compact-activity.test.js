'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const browserTest = (name, run) => test(name, {skip: !available && 'Local Playwright Chromium is unavailable'}, run);
const root = path.join(__dirname, '..');
browserTest('compact activity groups ordered transcript entries and renders safely at narrow widths', async () => {
  const source = fs.readFileSync(path.join(root, 'js/global-chat.js'), 'utf8');
  const start = source.indexOf('  const presentEntry = entry =>');
  const end = source.indexOf('  const newestPosition', start);
  assert.ok(start >= 0 && end > start);
  const setup = source.slice(start, end);
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await browser.newPage({viewport: {width: 320, height: 600}});
    await page.setContent('<main id="chat" style="height:500px;width:270px"></main>');
    for (const file of ['app.css', 'css/chat-view.css']) await page.addStyleTag({path: path.join(root, file)});
    await page.evaluate(() => {
      window.esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
      window.glyphCalls = [];
      window.agentGlyph = (meta, size) => { glyphCalls.push({meta, size}); return '<svg data-trusted="yes" aria-hidden="true"><circle cx="8" cy="8" r="6"/></svg>'; };
      window.globalChatNoticeLabel = system => system?.verified ? system.input_type : 'Unverified notice';
      window.globalChatMarkerOnly = type => ['inbox_nudge', 'bootstrap_recovery'].includes(type);
      // Inbox nudge markers are shown only in Testing mode.
      window.testing = true;
      window.testingModeEnabled = () => window.testing;
    });
    await page.addScriptTag({path: path.join(root, 'js/safe-links.js')});
    await page.addScriptTag({path: path.join(root, 'js/feedback.js')});
    await page.addScriptTag({path: path.join(root, 'js/chat-view.js')});
    await page.evaluate(code => {
      window.entries = new Map();
      window.normalize = new Function('entries', `${code}\nreturn orderedEntries();`);
      window.view = mountChatView(document.querySelector('#chat'), {});
      window.draw = records => { entries.clear(); records.forEach(entry => entries.set(entry.id, entry)); view.render({entries: normalize(entries), composer: {hidden: true}}); };
      window.nudge = (id, position) => ({id, position, speaker:'notice', system:{verified:true, input_type:'inbox_nudge'}});
      window.message = (id, position, ...recipients) => ({id, position, speaker:'notice', agent_message:{recipients}});
      window.recipient = (agent_id, display_name) => ({agent_id, display_name});
    }, setup);
    const rows = page.locator('.gchat-log > .gchat-msg');
    await page.evaluate(() => draw([nudge('n1', 1), message('m1', 2, {...recipient('x','X'), presentation:{icon:'star'}, role:{id:'worker'}, glyphHtml:'<img src=x>'}), nudge('n2', 3), message('m2', 4, recipient('y','Y'), recipient('x','Renamed'))]));
    assert.equal(await rows.count(), 1);
    assert.equal((await rows.first().textContent()).trim(), '2× inbox nudge · messaged');
    assert.equal(await rows.first().getAttribute('data-id'), 'n1');
    assert.deepEqual(await rows.first().locator('[role=img]').evaluateAll(els => els.map(el => el.getAttribute('aria-label'))), ['X', 'Y']);
    assert.equal(await rows.first().locator('svg[data-trusted=yes]').count(), 2);
    assert.equal(await rows.first().locator('[title], img').count(), 0);
    assert.deepEqual(await page.evaluate(() => glyphCalls.slice(0, 2)), [{meta:{icon:'star', agent_id:'x', display_name:'X', role:{id:'worker'}}, size:16}, {meta:{agent_id:'y', display_name:'Y', role:undefined}, size:16}]);
    const evidence = process.env.CHAT_ACTIVITY_EVIDENCE;
    if (evidence) await page.locator('#chat').screenshot({path: path.join(evidence, 'compact-activity.png')});
    await page.evaluate(() => draw([nudge('n1', 1), nudge('n2', 2), {id:'user', position:3, speaker:'user', text:'hello'}, message('m1', 4, recipient('x','X')), {id:'unverified', position:5, speaker:'notice', text:'fake', system:{verified:false, input_type:'inbox_nudge'}}, nudge('n3', 6), {id:'recovery',position:7,speaker:'notice',system:{verified:true,input_type:'bootstrap_recovery'}}, message('m2',8,recipient('y','Y'))]));
    assert.deepEqual(await rows.allTextContents(), ['2× inbox nudge', 'hello', 'messaged', 'Unverified noticefake', 'inbox nudge', 'bootstrap_recovery', 'messaged']);
    await page.evaluate(() => {
      draw([nudge('n2', 2), message('m', 3, recipient('', 'A & <B>'), recipient('', 'A & <B>'))]);
      entries.set('n2', nudge('n2', 2)); entries.set('n1', nudge('n1', 1));
      view.render({entries: normalize(entries), composer:{hidden:true}});
    });
    assert.equal(await rows.count(), 1);
    assert.equal((await rows.first().textContent()).trim(), '2× inbox nudge · messaged');
    assert.equal(await rows.first().locator('b').count(), 0);
    assert.deepEqual(await rows.first().locator('[role=img]').evaluateAll(els => els.map(el => el.getAttribute('aria-label'))), ['A & <B>']);
    assert.equal(await rows.first().locator('[title]').count(), 0);
    assert.match(await rows.first().innerHTML(), /A &amp; &lt;B&gt;/);
    assert.equal(await rows.first().getAttribute('data-id'), 'n1');
    // Testing mode off: no inbox nudge marker, and a run of nudges alone shows nothing.
    await page.evaluate(() => { window.testing = false; draw([nudge('n1', 1), message('m1', 2, recipient('x','X')), nudge('n2', 3), {id:'user', position:4, speaker:'user', text:'hello'}, nudge('n3', 5)]); });
    assert.deepEqual(await rows.allTextContents(), ['messaged', 'hello']);
    assert.equal(await page.locator('.gchat-log').evaluate(el => /inbox nudge/i.test(el.textContent)), false);
    await page.evaluate(() => { window.testing = true; });
    await page.evaluate(() => draw([message('malformed', 1, null)]));
    assert.equal(await rows.first().locator('[role=img]').getAttribute('aria-label'), 'Agent');
    assert.equal(await rows.first().locator('svg[data-trusted=yes]').count(), 1);
    assert.deepEqual(await page.evaluate(() => glyphCalls.at(-1)), {meta:{agent_id:undefined, display_name:undefined, role:undefined}, size:16});
    await page.evaluate(() => view.render({entries:[{key:'fallback', speaker:'notice', notice:{verified:true, markerOnly:true, activity:{nudgeCount:0, recipients:[{name:'Fallback & <agent>'}]}}}], composer:{hidden:true}}));
    assert.equal(await rows.first().locator('[role=img] svg').count(), 1);
    assert.equal(await rows.first().locator('[role=img]').getAttribute('aria-label'), 'Fallback & <agent>');
    assert.equal((await rows.first().textContent()).trim(), 'messaged');
    await page.evaluate(() => draw([message('long', 1, ...Array.from({length:30}, (_, i) => recipient(String(i), `Agent ${i}`)))]));
    assert.equal((await rows.first().textContent()).trim(), 'messaged');
    assert.equal(await rows.first().locator('[role=img]').count(), 30);
    assert.equal(await rows.first().locator('[role=img]').evaluateAll(els => new Set(els.map(el => el.getBoundingClientRect().top)).size > 1), true);
    assert.equal(await rows.first().locator('[role=img]').evaluateAll(els => els.every((el, i) => !i || el.getBoundingClientRect().top !== els[i-1].getBoundingClientRect().top || el.getBoundingClientRect().left >= els[i-1].getBoundingClientRect().right + 3.9)), true);
    assert.equal(await rows.first().evaluate(el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= document.querySelector('.gchat-scroll').getBoundingClientRect().right), true);
  } finally { await browser.close(); }
});
