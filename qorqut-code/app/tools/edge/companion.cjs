// Runs as the signed-in Windows user. The service supplies the agent's granted scope.
'use strict';
const {chromium} = require('playwright-core');
const {randomUUID} = require('node:crypto');
const {spawn} = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');

function webPage(url) {
  return /^https?:\/\//i.test(url);
}

async function connectEdge() {
  return chromium.connectOverCDP('msedge', {timeout:120000, noDefaults:true});
}

function prepareCommand([op, ...args]) {
  const [arg, value] = args;
  const options = {timeout:4000};
  if (op === 'get' && args.length === 1 && arg === 'title') return page => page.title();
  if (op === 'get' && args.length === 1 && arg === 'url') return page => page.url();
  if (op === 'read' && !args.length) return async page => (await page.locator('body').innerText(options)).slice(0, 24000);
  if ((op === 'snapshot' && !args.length) || (op === 'observe' && (!args.length || args.length === 1 && arg === 'overview')))
    return async page => (await page.ariaSnapshot({mode:'ai', ...options})).slice(0, 24000);
  if (op === 'goto' && args.length === 1 && webPage(arg)) {
    return async page => { await page.goto(arg, {waitUntil:'commit', ...options}); return page.url(); };
  }
  if (op === 'press' && args.length === 1) return page => page.keyboard.press(arg);
  const history = {'go-back':'goBack', 'go-forward':'goForward', reload:'reload'};
  if (Object.hasOwn(history, op) && !args.length)
    return async page => { await page[history[op]]({waitUntil:'commit', ...options}); return page.url(); };
  if (op === 'scroll' && ['up','down','left','right'].includes(arg) && args.length <= 2) {
    const distance = value === undefined ? 600 : Number(value);
    if (!Number.isSafeInteger(distance) || distance < 1 || distance > 10000) throw new Error('Invalid scroll distance.');
    return page => page.mouse.wheel(arg === 'left' ? -distance : arg === 'right' ? distance : 0,
                                    arg === 'up' ? -distance : arg === 'down' ? distance : 0);
  }
  if (/^@?(?:f\d+)?e\d+$/.test(arg || '')) {
    const locator = page => page.locator('aria-ref=' + arg.replace(/^@/, ''));
    if (args.length === 1 && ['click','dblclick','hover','focus','check','uncheck'].includes(op)) {
      return page => locator(page)[op](options);
    }
    if (args.length === 2 && ['fill','type','select'].includes(op)) {
      const name = {fill:'fill', type:'pressSequentially', select:'selectOption'}[op];
      return async page => { await locator(page)[name](value, options); };
    }
  }
  throw new Error('Use observe overview, snapshot, read, get title/url, goto, click/dblclick/hover/focus/check/uncheck REF, fill/type/select REF VALUE, press KEY or scroll DIRECTION.');
}

const viewMethods = new Set(['Page.startScreencast','Page.stopScreencast','Page.screencastFrameAck',
  'Emulation.setFocusEmulationEnabled','Input.dispatchMouseEvent','Input.dispatchKeyEvent','Input.insertText']);

function companion(connect = connectEdge) {
  let connecting;
  const pages = new Map(), ids = new WeakMap(), views = new Map(), commands = new Map();
  async function browser() {
    if (!connecting) connecting = connect().then(b => {
      b.on('disconnected', () => { connecting = null; pages.clear(); views.clear(); });
      return b;
    }).catch(() => { connecting = null; throw new Error('Open edge://inspect/#remote-debugging in Windows Edge, allow remote debugging, and approve the connection.'); });
    // Keep Edge's consent prompt open across short service requests. Only the connection
    // continues in the background. An operation that timed out will never run later.
    let timer;
    try {
      return await Promise.race([connecting, new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('Waiting for Windows Edge. Approve the debugging connection in Edge, then retry.')), 6500);
      })]);
    } finally { clearTimeout(timer); }
  }
  function register(page) {
    if (!ids.has(page)) {
      const key = randomUUID().replaceAll('-', '').toUpperCase();
      ids.set(page, key); pages.set(key, page);
      page.once('close', () => pages.delete(key));
    }
    return ids.get(page);
  }
  const eligible = page => page && !page.isClosed() && (webPage(page.url()) || page.url() === 'about:blank');
  async function describe(page) {
    return {id:register(page), title:(await page.title().catch(() => '')).slice(0,300), url:page.url().slice(0,2000)};
  }
  async function serialized(key, run) {
    const work = (commands.get(key) || Promise.resolve()).catch(() => {}).then(run);
    commands.set(key, work);
    try { return await work; } finally { if (commands.get(key) === work) commands.delete(key); }
  }
  function checkTabCommand([op, ...args]) {
    if (op === 'tab-list' && !args.length || op === 'tab-new' && (args.length === 0 || args.length === 1 && (webPage(args[0]) || args[0] === 'about:blank'))
      || op === 'tab-select' && args.length === 1 && /^[A-F0-9]{32}$/.test(args[0])
      || op === 'tab-close' && (!args.length || args.length === 1 && /^[A-F0-9]{32}$/.test(args[0]))) return;
    throw new Error('Use tab-list, tab-new [http(s) URL], tab-select ID, or tab-close [ID].');
  }
  async function manageTabs(op, tab, args, exclude) {
    const context = (await browser()).contexts()[0];
    if (!context) throw new Error('Open a window in Windows Edge and reconnect.');
    const available = context.pages().filter(page => eligible(page) && !exclude.includes(register(page)));
    let current = available.find(page => ids.get(page) === tab);
    async function choose(candidates) {
      if (!candidates.length) return context.newPage();
      const visible = await Promise.all(candidates.map(page => page.evaluate(() =>
        document.hasFocus() ? 2 : document.visibilityState === 'visible' ? 1 : 0).catch(() => -1)));
      return candidates[visible.indexOf(Math.max(...visible))];
    }
    if (op === 'browser-acquire') return describe(current || await choose(available));
    checkTabCommand(args);
    const [command, arg] = args;
    if (command === 'tab-list') {
      const tabs = await Promise.all(available.map(describe));
      return {output:JSON.stringify(tabs.map(item => ({...item, current:item.id === tab})))};
    }
    if (command === 'tab-new') {
      current = await context.newPage();
      try {
        if (arg) await current.goto(arg, {waitUntil:'commit',timeout:6000});
      } catch (error) { await current.close().catch(() => {}); throw error; }
    } else {
      const target = arg ? available.find(page => ids.get(page) === arg) : current;
      if (!target) throw new Error('This Edge tab is unavailable. Run tab-list to see the current tabs.');
      if (command === 'tab-select') current = target;
      else {
        if (!current || current === target) current = await choose(available.filter(page => page !== target));
        await target.close();
      }
    }
    await current.bringToFront();
    const selected = await describe(current);
    return {tab:selected, output:JSON.stringify(selected)};
  }
  function forgetView(id) {
    const view = views.get(id);
    if (!view) return;
    views.delete(id);
    clearTimeout(view.expiry);
    view.wake?.();
    return view.session.detach().catch(() => {});
  }
  function renewView(id, view) {
    // A service that exits abruptly cannot send detach. Release its screencast after the last poll.
    clearTimeout(view.expiry);
    view.expiry = setTimeout(() => forgetView(id), 30000);
    view.expiry.unref();
  }
  return async function dispatch({op, tab, view: id, method, params, args, timeout, whole = false, exclude = []}) {
    if (op === 'browser-acquire' || op === 'tab-command')
      return serialized('whole-browser', () => manageTabs(op, tab, args, exclude));
    if (op === 'barrier' && whole) return serialized('whole-browser', () => null);
    if (op === 'tabs') {
      const b = await browser();
      const list = [];
      for (const page of b.contexts()[0]?.pages() || []) {
        if (!webPage(page.url()) || page.isClosed()) continue;
        // One closing tab must not prevent selection of the others.
        list.push(await describe(page));
      }
      return list;
    }
    if (op === 'detach') { await forgetView(id); return null; }
    const page = pages.get(tab);
    if (!eligible(page)) throw new Error('The Edge page is unavailable. Acquire the browser again.');
    if (op === 'validate') {
      args.forEach(command => whole && command[0].startsWith('tab-') ? checkTabCommand(command) : prepareCommand(command));
      return null;
    }
    if (op === 'command' || op === 'barrier') {
      const execute = op === 'command' ? prepareCommand(args) : () => null;
      return serialized(whole ? 'whole-browser' : tab, async () => {
        if (!eligible(page)) throw new Error('The Edge tab is unavailable.');
        return (await execute(page)) ?? '';
      });
    }
    if (op === 'attach') {
      const session = await page.context().newCDPSession(page);
      const key = randomUUID(), view = {tab, session, frames:[]};
      views.set(key, view);
      renewView(key, view);
      session.on('Page.screencastFrame', frame => {
        if (view.frames.length >= 2) {
          const dropped = view.frames.shift();
          session.send('Page.screencastFrameAck', {sessionId:dropped.sessionId}).catch(() => {});
        }
        view.frames.push(frame); view.wake?.();
      });
      session.on('close', () => { clearTimeout(view.expiry); views.delete(key); view.wake?.(); });
      return key;
    }
    const view = views.get(id);
    if (!view || view.tab !== tab) throw new Error('The Edge view is closed.');
    renewView(id, view);
    if (op === 'send' && viewMethods.has(method)) { await view.session.send(method, params); return null; }
    if (op === 'next') {
      if (!view.frames.length) await new Promise(resolve => {
        const done = () => { clearTimeout(timer); view.wake = null; resolve(); };
        const timer = setTimeout(done, Math.min(500, Math.max(1, timeout)));
        view.wake = done;
      });
      return view.frames.shift() || null;
    }
    throw new Error('Unknown Edge operation.');
  };
}

if (require.main === module) {
  if (process.platform !== 'win32') throw new Error('Start the companion from Windows.');
  const [distro = 'Ubuntu-24.04', user = 'qorqbot'] = process.argv.slice(2);
  const relay = spawn('wsl.exe', ['-d', distro, '-u', user, '--exec', 'python3', '-u', '-c',
    fs.readFileSync(path.join(__dirname, 'relay.py'), 'utf8')], {stdio:['pipe','pipe','inherit'], windowsHide:true});
  const dispatch = companion();
  readline.createInterface({input:relay.stdout}).on('line', async line => {
    const {id, request} = JSON.parse(line);
    let reply;
    try { reply = {id, result:await dispatch(request)}; }
    catch (e) { reply = {id, error:String(e.message || e).slice(0,500)}; }
    if (relay.stdin.writable) relay.stdin.write(JSON.stringify(reply) + '\n');
  });
  relay.on('exit', code => process.exit(code ?? 1));
  relay.stdin.on('error', () => process.exit(1));
  console.log('Edge companion started. In the Qorqbot Browser panel choose Use my Edge.');
}
module.exports = {companion};
