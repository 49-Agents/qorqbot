// The first Signoff after a first walkthrough: the walkthrough's card points at its icon in Focus, once per installation.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* optional local browser test dependency */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && !!executable && fs.existsSync(executable);
const read = file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8');
const browserOnly = {skip: !available && 'Playwright Chromium unavailable'};

test('the attention queue offers the pointer whenever it paints Signoffs, and the tour decides', () => {
  const queue = read('js/attention-queue.js');
  const paint = queue.slice(queue.indexOf('function paintSignoffs(){'), queue.indexOf('async function loadSignoffs(){'));
  assert.match(paint, /if\(signoffs\.length && typeof onboarding!=='undefined'\)onboarding\.signoffHint\(\);/);
  const tour = read('js/onboarding.js');
  assert.match(tour, /if \(hint !== 'armed' \|\| root \|\| _modal/);
  assert.match(tour, /post\('\/root\/onboarding', \{signoff_hint: 'shown'\}\)/);
});

async function page(browser, saved) {
  const page = await browser.newPage({viewport: {width: 1200, height: 800}});
  await page.setContent(`<main class="app" style="display:flex;height:100vh">
    <section id="chat" style="flex:1"><button id="other">Chat</button></section>
    <aside id="agpad" style="width:380px;padding:20px"><div class="focus-signoffs">
      <button type="button" class="focus-signoff-chip" data-signoff-key="s1" style="width:28px;height:28px">?</button>
    </div></aside></main>`);
  await page.addStyleTag({path: path.join(__dirname, '../css/onboarding.css')});
  await page.evaluate(saved => {
    window.posts = []; window.opened = 0;
    window.esc = value => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
    window.coreData = value => value;
    window.api = async () => saved;
    window.post = async (url, body) => { window.posts.push({url, body}); return {...saved, ...body}; };
    window.toast = () => {}; window._modal = null; window.state = {scope: 'global', globalTab: 'agents'};
    window.agentWorkspaceEmbedded = () => false; window.globalAgentProfiles = []; window.globalRosterAgent = () => true;
    document.querySelector('[data-signoff-key="s1"]').addEventListener('click', () => { window.opened += 1; });
  }, saved);
  await page.addScriptTag({path: path.join(__dirname, '../js/onboarding-plan.js')});
  await page.addScriptTag({path: path.join(__dirname, '../js/onboarding.js')});
  return page;
}

test('an armed pointer shows once, spotlights the Signoff, and a click on it opens it and ends the pointer', browserOnly, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const p = await page(browser, {version: 1, status: 'completed', step: 'chat', signoff_hint: 'armed'});
    await p.evaluate(() => onboarding.boot());
    await p.locator('.onboarding-card h2', {hasText: 'your first signoff'}).waitFor();
    assert.match(await p.locator('#onboarding-description').innerText(), /Click the highlighted signoff to open it/);
    assert.deepStrictEqual(await p.evaluate(() => window.posts), [{url: '/root/onboarding', body: {signoff_hint: 'shown'}}]);
    const hit = await p.evaluate(() => {
      const chip = document.querySelector('[data-signoff-key="s1"]'), box = chip.getBoundingClientRect();
      const other = document.querySelector('#other').getBoundingClientRect();
      return {chip: document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2) === chip,
        dimmed: document.elementFromPoint(other.x + 5, other.y + 5)?.className,
        described: chip.getAttribute('aria-describedby')};
    });
    assert.ok(hit.chip, 'the Signoff stays clickable');
    assert.match(hit.dimmed, /onboarding-shade/, 'the rest of the screen is dimmed and takes no clicks');
    assert.match(hit.described, /onboarding-description/);
    await p.click('[data-signoff-key="s1"]');
    await p.locator('.onboarding').waitFor({state: 'detached'});
    assert.strictEqual(await p.evaluate(() => window.opened), 1, 'the click still opens the Signoff');
    await p.evaluate(() => onboarding.signoffHint());
    assert.strictEqual(await p.locator('.onboarding').count(), 0, 'shown once');
  } finally { await browser.close(); }
});

test('the pointer finds an icon that stacks a kind of Signoff', browserOnly, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const p = await page(browser, {version: 1, status: 'completed', step: 'chat', signoff_hint: 'armed'});
    await p.evaluate(() => { const chip = document.querySelector('[data-signoff-key="s1"]'); chip.removeAttribute('data-signoff-key'); chip.dataset.signoffGroup = 'approval'; });
    await p.evaluate(() => onboarding.boot());
    await p.locator('.onboarding-card h2', {hasText: 'your first signoff'}).waitFor();
    assert.match(await p.locator('[data-signoff-group="approval"]').getAttribute('aria-describedby'), /onboarding-description/);
    await p.click('[data-signoff-group="approval"]');
    await p.locator('.onboarding').waitFor({state: 'detached'});
    assert.strictEqual(await p.evaluate(() => window.opened), 1);
  } finally { await browser.close(); }
});

test('no pointer unless armed; Esc and an answered Signoff end it', browserOnly, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    for (const saved of [{version: 1, status: 'completed', step: 'chat'}, {version: 1, status: 'completed', step: 'chat', signoff_hint: 'shown'}]) {
      const p = await page(browser, saved);
      await p.evaluate(() => onboarding.boot());
      await p.evaluate(() => onboarding.signoffHint());
      assert.strictEqual(await p.locator('.onboarding').count(), 0, JSON.stringify(saved));
      assert.deepStrictEqual(await p.evaluate(() => window.posts), []);
      await p.close();
    }
    const armed = {version: 1, status: 'completed', step: 'chat', signoff_hint: 'armed'};
    const esc = await page(browser, armed);
    await esc.evaluate(() => onboarding.boot());
    await esc.locator('.onboarding-card').waitFor();
    await esc.keyboard.press('Escape');
    await esc.locator('.onboarding').waitFor({state: 'detached'});
    assert.deepStrictEqual(await esc.evaluate(() => window.posts.map(item => item.body)), [{signoff_hint: 'shown'}], 'Esc saves no walkthrough progress');
    const gone = await page(browser, armed);
    await gone.evaluate(() => onboarding.boot());
    await gone.locator('.onboarding-card').waitFor();
    await gone.evaluate(() => document.querySelector('[data-signoff-key="s1"]').remove());
    await gone.locator('.onboarding').waitFor({state: 'detached'});
  } finally { await browser.close(); }
});
