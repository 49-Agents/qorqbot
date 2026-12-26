// The first run's questions: the draft, Esc, and the answers sent as the owner's first Chat message.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

let chromium;
try { ({chromium} = require('playwright')); } catch (_) { /* optional local browser test dependency */ }
const executable = process.env.CHROME_PATH || chromium?.executablePath();
const browserOnly = {skip: !(chromium && executable && fs.existsSync(executable)) && 'Playwright Chromium unavailable'};
const file = name => path.join(__dirname, '..', name);

// Loads (or reloads) the tab: the dashboard parts the questions use, then the walkthrough's own boot.
async function open(page, {entries = [], ready = true} = {}) {
  await page.goto('http://qorqbot.test/');
  await page.addStyleTag({path: file('css/onboarding.css')});
  await page.evaluate(({entries, ready}) => {
    window.posts = []; window.sent = []; window.said = [];
    window.coreData = value => value;
    window.api = async url => url === '/root/onboarding' ? {status: 'new', step: 'assistant'}
      : url === '/root/agent-clients' ? {claude: {installed: ready, signed_in: ready}} : {entries, inputs: []};
    window.post = async (url, body) => { window.posts.push(body); return body; };
    window.say = text => window.said.push(text); window._modal = null; window.state = {scope: 'global', globalTab: 'agents'};
    window.agentWorkspaceEmbedded = () => false; window.globalRosterAgent = () => true;
    window.globalAgentProfiles = [{agent_id: 'o', role_id: 'ordubashy'}];
    window.globalChatBase = id => `/root/agents/${id}/chat`; window.globalAgentsNavigate = async () => true;
    document.querySelector('.global-agents').openAgent = () => {};
    document.querySelector('.gchat-composer').onsubmit = event => { event.preventDefault(); window.sent.push(event.target.querySelector('textarea').value); };
  }, {entries, ready});
  await page.addScriptTag({path: file('js/onboarding-plan.js')});
  await page.addScriptTag({path: file('js/onboarding.js')});
  await page.evaluate(() => onboarding.boot());
}

async function withTab(run) {
  const browser = await chromium.launch({headless: true, executablePath: executable});
  try {
    const page = await browser.newPage();
    await page.route('http://qorqbot.test/', route => route.fulfill({contentType: 'text/html', body: `<main class="app"><div class="global-agents">
      <section class="global-agent-session"><div id="global-agent-chat"><form class="gchat-composer"><textarea></textarea><button class="gchat-send">Send</button></form></div></section></div></main>`}));
    await run(page);
  } finally { await browser.close(); }
}
const statuses = page => page.evaluate(() => window.posts.map(item => item.status));

test('the answers survive Esc and a reload, and go to Ordubashy as the first message', browserOnly, () => withTab(async page => {
  await open(page);
  await page.fill('#onboarding-name', 'Sam');
  await page.getByLabel('Gmail').check();
  await page.keyboard.press('Escape');
  assert.strictEqual(await page.locator('.onboarding').count(), 0);
  assert.deepStrictEqual(await statuses(page), ['in_progress']);
  await open(page);
  assert.strictEqual(await page.inputValue('#onboarding-name'), 'Sam');
  assert.ok(await page.getByLabel('Gmail').isChecked());
  await page.click('[data-tour-start]');
  await page.waitForFunction(() => window.sent.length);
  assert.deepStrictEqual(await page.evaluate(() => window.sent), ['Hi, help me get set up.\n\nName: Sam\nTools to connect: Gmail']);
  assert.strictEqual((await statuses(page)).at(-1), 'completed');
  assert.ok(await page.evaluate(() => document.activeElement.matches('.gchat-composer textarea')));
  assert.strictEqual(await page.evaluate(() => sessionStorage.getItem('qorqbot:onboarding-draft')), null);
}));

test('an owner who already wrote is not asked, and without a ready client the questions wait', browserOnly, () => withTab(async page => {
  await open(page, {entries: [{speaker: 'user'}]});
  assert.strictEqual(await page.locator('.onboarding').count(), 0);
  assert.deepStrictEqual(await statuses(page), ['completed']);
  await open(page, {ready: false});
  assert.strictEqual(await page.locator('.onboarding').count(), 0);
  assert.deepStrictEqual(await page.evaluate(() => window.said), ['Connect Claude Code or Codex under Settings > Agents to start Ordubashy.']);
}));
