import {join} from 'node:path';
import {pathToFileURL} from 'node:url';

const MAIL_HOSTS = ['outlook.cloud.microsoft', 'outlook.office.com', 'outlook.office365.com'];
const LOGIN_HOSTS = ['login.microsoftonline.com', 'login.live.com', 'login.microsoft.com'];

function within(ms, work) {
  let timer;
  const deadline = new Promise((_, reject) => { timer = setTimeout(reject, ms, new Error('probe_timeout')); });
  return Promise.race([work, deadline]).finally(() => clearTimeout(timer));
}

async function look(page, address) {
  let host;
  try { host = new URL(page.url()).hostname; } catch { return {}; }
  if (LOGIN_HOSTS.includes(host)) return {login: true};
  if (!MAIL_HOSTS.includes(host)) return {};
  let seen = {};
  try {
    seen = await within(2000, page.evaluate(owner => ({
      named: window.name === `qorqut-email:${owner}`,
      login: document.querySelector('input[type="password"], input[type="email"]') !== null,
    }), address.toLowerCase()));
    const mailbox = page.getByRole('treeitem', {name: address, exact: true});
    return {...seen, ready: await within(2000, mailbox.count()) === 1};
  } catch {
    return {...seen, failed: true};
  }
}

/** One status word for a connected browser; only reads, and never closes it. */
export async function inspect(browser, address) {
  const [context] = browser.contexts();
  if (!context) return 'connection_failed';
  // All pages at once: a hung tab must not use up the time of the others.
  const pages = await Promise.all(context.pages().map(page => look(page, address)));
  const named = pages.filter(page => page.named);
  const relevant = named.length ? named : pages;
  if (relevant.some(page => page.failed)) return 'connection_failed';
  if (named.length ? named.every(page => page.ready) : pages.some(page => page.ready)) return 'healthy';
  // A separate login page counts even beside a named tab.
  const login = relevant.some(page => page.login) || pages.some(page => page.login && !('named' in page));
  return login ? 'login_required' : 'mailbox_not_ready';
}

async function probe({bridge_root: root, cdp_url: endpoint, address}) {
  let playwright;
  try {
    playwright = await import(pathToFileURL(join(root, 'node_modules/playwright-core/index.mjs')).href);
  } catch { return 'configuration_error'; }
  let browser;
  try { browser = await playwright.chromium.connectOverCDP(endpoint, {timeout: 8000}); } catch { return 'connection_failed'; }
  return inspect(browser, address);
}

async function main() {
  let input = '';
  for await (const chunk of process.stdin) {
    input += chunk;
    if (input.length > 16384) throw new Error('oversize');
  }
  return within(14000, probe(JSON.parse(input)));
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const status = await main().catch(() => 'connection_failed');
  process.stdout.write(JSON.stringify({status}), () => process.exit(0));
}
