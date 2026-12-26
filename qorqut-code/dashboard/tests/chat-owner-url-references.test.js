'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const available = !!chromium && fs.existsSync(executable);
const root = path.join(__dirname, '..');

async function openChatPage(browser) {
  const page = await browser.newPage();
  await page.route('http://chat.test/', route => route.fulfill({contentType:'text/html', body:'<main id="chat" style="height:400px;width:400px"></main>'}));
  await page.goto('http://chat.test/');
  await page.evaluate(() => {
    window.esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
    window.state = {projects: []};
    window.post = () => new Promise(() => {});
  });
  await page.addScriptTag({path: path.join(root, 'js/safe-links.js')});
  await page.addScriptTag({path: path.join(root, 'js/feedback.js')});
  await page.addScriptTag({path: path.join(root, 'js/chat-view.js')});
  return page;
}

test('owner URLs remain links without automatic external cards, while agent cards and local references remain', {skip: !available && 'Local Playwright Chromium is unavailable'}, async () => {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await openChatPage(browser);
    await page.evaluate(() => {
      window.view = mountChatView(document.querySelector('#chat'), {});
      window.text = 'https://example.com/page https://example.com/photo.png [bad](javascript:alert)';
      window.draw = () => view.render({entries:[{key:'owner', speaker:'user', text}, {key:'agent', speaker:'agent', text}], pending:[{key:'pending', speaker:'user', state:'failed', resendable:true, text}], composer:{hidden:true}});
      draw();
    });
    const owner = page.locator('[data-id="owner"]'), agent = page.locator('[data-id="agent"]'), pending = page.locator('[data-input-id="pending"]');
    for (const row of [owner, pending]) {
      assert.equal(await row.locator('.gchat-body a.safe-link').count(), 2);
      assert.equal(await row.locator('.gchat-references').count(), 0);
      assert.equal(await row.locator('a[href^="javascript:"]').count(), 0);
      assert.equal(await row.locator('a.safe-link').first().getAttribute('href'), 'https://example.com/page');
    }
    assert.equal(await agent.locator('.gchat-ref-row').count(), 2);
    assert.equal(await agent.locator('.gchat-file-reference').count(), 1);
    await page.evaluate(() => draw());
    assert.equal(await owner.locator('.gchat-references').count(), 0);
    assert.equal(await pending.locator('.gchat-references').count(), 0);
    assert.equal(await agent.locator('.gchat-ref-row').count(), 2);
    await page.evaluate(() => view.render({entries:[{key:'local', speaker:'user', text:'[upload](/files/view?path=%2Foperations%2Fagents%2Fa%2Fdownloads%2Ffile.pdf) https://example.com/page', references:[{key:'explicit', label:'Explicit', value:{type:'task', id:'other', label:'Explicit'}}]}, {key:'typed', speaker:'agent', text:'https://example.com/page', typedReferences:[{type:'task', id:'task', label:'Task'}]}], pending:[], composer:{hidden:true}}));
    const local = page.locator('[data-id="local"]');
    assert.equal(await local.locator('.gchat-file-reference').count(), 1);
    assert.equal(await local.locator('.gchat-body a.safe-link').count(), 1);
    assert.equal(await local.locator('.gchat-body').textContent(), ' https://example.com/page');
    assert.equal(await page.locator('[data-id=typed] .gchat-typed').count(), 1);
    assert.equal(await local.locator('[data-ref-key=explicit]').count(), 1);
  } finally { await browser.close(); }
});

test('inline workspace files open the same preview as their cards and preserve native new-tab actions', {skip: !available && 'Local Playwright Chromium is unavailable'}, async () => {
  const browser = await chromium.launch({headless:true, executablePath:executable});
  try {
    const page = await openChatPage(browser);
    const localUrl = 'http://chat.test/files/view?path=agents/a/report.pdf';
    const externalUrl = 'https://other.test/files/view?path=remote.pdf';
    page.setDefaultTimeout(5000);
    await page.evaluate(({localUrl, externalUrl}) => {
      window.previews = [];
      const view = mountChatView(document.querySelector('#chat'), {onFilePreview: ref => previews.push(ref)});
      view.render({entries:[{key:'reply', speaker:'agent', text:`[Report](${localUrl}) [Other site](${externalUrl})`}], pending:[], composer:{hidden:true}});
    }, {localUrl, externalUrl});
    const link = page.getByRole('link', {name:'Report', exact:true});
    await link.click();
    await link.press('Enter');
    await page.getByRole('button', {name:'Preview Report', exact:true}).click();
    const expected = {href:localUrl, title:'Report'};
    assert.deepEqual(await page.evaluate(() => previews), [expected, expected, expected]);
    assert.equal(page.context().pages().length, 1);
    for (const [anchor, type, options, href] of [
      [link, 'click', {ctrlKey:true}, localUrl],
      [link, 'click', {metaKey:true}, localUrl],
      [link, 'auxclick', {button:1}, localUrl],
      [page.getByRole('link', {name:'Other site', exact:true}), 'click', {}, externalUrl],
    ]) {
      // Observe the decision after the chat handler, before the browser follows the link.
      const native = await anchor.evaluate((el, {type, options}) => {
        let followsLink;
        document.addEventListener(type, event => {
          followsLink = !event.defaultPrevented;
          event.preventDefault();
        }, {capture:true, once:true});
        el.dispatchEvent(new MouseEvent(type, {bubbles:true, cancelable:true, ...options}));
        return {followsLink, href:el.href, target:el.target};
      }, {type, options});
      assert.deepEqual(native, {followsLink:true, href, target:'_blank'});
    }
    assert.equal(await page.evaluate(() => previews.length), 3);
  } finally { await browser.close(); }
});
