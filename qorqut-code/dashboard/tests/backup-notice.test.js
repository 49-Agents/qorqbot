const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const notice = require('../js/backup-notice.js');

let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* optional local browser test dependency */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && !!executable && fs.existsSync(executable);
const skip = !available && 'Playwright Chromium unavailable';

const FAILED = {id: 'a', kind: 'failed', text: 'The backup of 13 December did not finish. It took too long. There is no good backup yet.'};
const CUT = {id: 'b', kind: 'cut_off', text: 'The last backup was cut off because Qorqbot ended while it was running. Your data was not changed.'};
const PAUSED = {id: 'paused:waiting:slack_listener', kind: 'paused',
  text: 'A backup could not start because a part of Qorqbot (Slack) did not stop in time. Changes are paused until it does. If this is still shown after a few minutes, restart Qorqbot.'};

test('only whole notices that were not closed are shown', () => {
  assert.deepStrictEqual(notice.visible({notices: [FAILED, {id: 'x'}, null, CUT]}, new Set(['a'])), [CUT]);
  for (const nothing of [null, {}, {notices: 'no'}]) assert.deepStrictEqual(notice.visible(nothing), []);
});

test('the page loads the card after the corner stack it stands in', () => {
  const page = fs.readFileSync(path.join(__dirname, '../index.html'), 'utf8');
  assert.ok(page.indexOf('/js/setup-notice.js') > 0 && page.indexOf('/js/setup-notice.js') < page.indexOf('/js/backup-notice.js'));
});

// The style files of the page itself, in its order: a rule in one of them decides what shows in the corner.
const STYLES = [...fs.readFileSync(path.join(__dirname, '../index.html'), 'utf8').matchAll(/<link rel="stylesheet" href="\/([^"]+)">/g)]
  .map(found => path.join(__dirname, '..', found[1]));

async function open(t, notices, refuse = false, chrome = true) {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 1120, height: 800}});
  await page.clock.install();
  await page.setContent('<main class="app">Dashboard</main>');
  assert.ok(STYLES.length > 50);
  for (const file of STYLES) await page.addStyleTag({path: file});
  await page.evaluate(([values, refused, chrome]) => {
    window.esc = value => String(value ?? '');
    window.coreData = value => { if (value.error) throw new Error(value.error); return value; };
    window.PAUSE = 'Qorqbot is paused for maintenance. Try again in a minute.';
    Object.assign(window, {notices: values, posts: [], reads: 0, refused, failing: false});
    window.api = async url => {
      if (url !== '/root/backup-notices') return {chrome_installed: chrome};
      window.reads += 1;
      if (window.failing) throw new Error('restarting');
      return {notices: window.notices};
    };
    window.post = async (url, body) => {
      window.posts.push([url, body]);
      if (window.refused) return {error: window.PAUSE};
      window.notices = window.notices.filter(item => item.id !== body.close);
      return {notices: window.notices};
    };
  }, [notices, refuse, chrome]);
  await page.addScriptTag({path: path.join(__dirname, '../js/setup-notice.js')});
  await page.addScriptTag({path: path.join(__dirname, '../js/backup-notice.js')});
  return {page, bars: page.locator('.setup-notices .backup-notice')};
}

test('cards stay until each is closed, and closing is saved', {skip}, async t => {
  const {page, bars} = await open(t, [FAILED, CUT]);
  await bars.getByText(CUT.text).waitFor();
  assert.deepStrictEqual(await bars.evaluateAll(all => all.map(bar => bar.innerText.replace('×', '').trim())), [FAILED.text, CUT.text]);
  // Nothing covers the close button, and the whole text can be read.
  for (const bar of await bars.all()) {
    assert.strictEqual(await bar.getAttribute('role'), 'alert');
    const box = await bar.boundingBox();
    assert.ok(box.x >= 0 && box.y >= 0 && box.x + box.width <= 1120 && box.y + box.height <= 800);
  }
  await page.clock.runFor(notice.CHECK_MS * 3);
  assert.strictEqual(await bars.count(), 2);
  assert.ok(await page.evaluate(() => window.reads) >= 3);
  await bars.first().getByRole('button', {name: 'Dismiss'}).click();
  await bars.getByText(FAILED.text).waitFor({state: 'detached'});
  await bars.getByText(CUT.text).waitFor();
  assert.deepStrictEqual(await page.evaluate(() => window.posts), [['/root/backup-notices', {close: 'a'}]]);
});

test('only the cards about backups show in the corner; the Chrome notice and the Signoff notices stay hidden beside them', {skip}, async t => {
  const {page, bars} = await open(t, [], false, false);
  await page.locator('.chrome-notice').waitFor({state: 'attached'});
  await page.evaluate(() => document.body.insertAdjacentHTML('beforeend', '<div id="sg-toast-host"><div>A signoff waits</div></div>'));
  const others = async () => [await page.locator('.chrome-notice').isVisible(), await page.locator('#sg-toast-host > div').isVisible()];
  assert.deepStrictEqual(await others(), [false, false]);
  assert.strictEqual(await page.locator('.setup-notices').isVisible(), false);
  await page.evaluate(item => { window.notices = [item]; }, FAILED);
  await page.clock.runFor(notice.CHECK_MS);
  await bars.getByText(FAILED.text).waitFor();
  assert.strictEqual(await page.locator('.chrome-notice').count(), 1);
  assert.deepStrictEqual(await others(), [false, false]);
  await bars.getByRole('button', {name: 'Dismiss'}).click();
  await bars.waitFor({state: 'detached'});
  assert.strictEqual(await page.locator('.setup-notices').isVisible(), false);
  assert.deepStrictEqual(await others(), [false, false]);
});

test('a later failure is a new card, and a good backup takes the old one away', {skip}, async t => {
  const {page, bars} = await open(t, [FAILED]);
  await bars.getByText(FAILED.text).waitFor();
  await bars.getByRole('button', {name: 'Dismiss'}).click();
  await page.evaluate(item => { window.notices = [{...item, id: 'c', text: 'The next one.'}]; }, FAILED);
  await page.clock.runFor(notice.CHECK_MS);
  await bars.getByText('The next one.').waitFor();
  await page.evaluate(() => { window.notices = []; });
  await page.clock.runFor(notice.CHECK_MS);
  await bars.waitFor({state: 'detached'});
});

test('a pause goes by itself, is closed for this page only, and is told again when it comes again', {skip}, async t => {
  const {page, bars} = await open(t, [PAUSED]);
  await bars.getByText(PAUSED.text).waitFor();
  await bars.getByRole('button', {name: 'Dismiss'}).click();
  await page.clock.runFor(notice.CHECK_MS);
  assert.strictEqual(await bars.count(), 0);
  assert.deepStrictEqual(await page.evaluate(() => window.posts), []);
  await page.evaluate(() => { window.notices = []; });
  await page.clock.runFor(notice.CHECK_MS);
  await page.evaluate(item => { window.notices = [item]; }, PAUSED);
  await page.clock.runFor(notice.CHECK_MS);
  await bars.getByText(PAUSED.text).waitFor();
  await page.evaluate(() => { window.notices = []; });
  await page.clock.runFor(notice.PAUSED_MS);
  await bars.waitFor({state: 'detached'});
});

test('a server that cannot answer changes nothing, and a card that could not be closed stays and says why', {skip}, async t => {
  const {page, bars} = await open(t, [FAILED], true);
  await bars.getByText(FAILED.text).waitFor();
  await page.evaluate(() => { window.failing = true; });
  await page.clock.runFor(notice.CHECK_MS);
  assert.strictEqual(await bars.count(), 1);
  await page.evaluate(() => { window.failing = false; });
  await bars.getByRole('button', {name: 'Dismiss'}).click();
  await bars.getByText('Qorqbot is paused for maintenance.').waitFor();
  await page.clock.runFor(notice.CHECK_MS);
  await bars.getByText(FAILED.text).waitFor();
  await page.evaluate(() => { window.refused = false; });
  await bars.getByRole('button', {name: 'Dismiss'}).click();
  await bars.waitFor({state: 'detached'});
});

test('why a card could not be closed goes with the pause', {skip}, async t => {
  const {page, bars} = await open(t, [PAUSED, FAILED], true);
  const why = bars.getByText('Qorqbot is paused for maintenance.');
  await bars.filter({hasText: FAILED.text}).getByRole('button', {name: 'Dismiss'}).click();
  await why.waitFor();
  await page.clock.runFor(notice.PAUSED_MS);
  assert.strictEqual(await why.isVisible(), true);
  await page.evaluate(item => { window.notices = [item]; }, FAILED);
  await page.clock.runFor(notice.PAUSED_MS);
  await why.waitFor({state: 'hidden'});
  assert.deepStrictEqual(await bars.evaluateAll(all => all.map(bar => bar.innerText.replace('×', '').trim())), [FAILED.text]);
});

test('a text is never read as markup', {skip}, async t => {
  const {page, bars} = await open(t, [{...FAILED, text: '<img src=x onerror="window.bad = 1"> text'}]);
  await bars.getByText('text').waitFor();
  assert.strictEqual(await bars.locator('img').count(), 0);
  assert.strictEqual(await page.evaluate(() => window.bad), undefined);
});
