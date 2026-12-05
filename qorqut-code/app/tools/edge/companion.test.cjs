'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const {chromium} = require('playwright-core');
const {companion} = require('./companion.cjs');

test('a selected Edge page receives agent commands and live input even after switching tabs', {skip:process.platform !== 'win32'}, async () => {
  const server = http.createServer((req, res) => {
    res.setHeader('content-type','text/html');
    res.end('<title>' + (req.url === '/second' ? 'Second' : 'First') +
      '</title><input aria-label="Name"><button onclick="document.title=\'Clicked\'">Test click</button>');
  });
  await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
  const temp = await fs.realpath(os.tmpdir());
  const profile = await fs.mkdtemp(path.join(temp, 'qorqbot-test-edge-'));
  let context;
  try {
    context = await chromium.launchPersistentContext(profile, {channel:'msedge', headless:true, args:['--remote-debugging-port=0']});
    const first = await context.newPage(), second = await context.newPage();
    const url = 'http://127.0.0.1:' + server.address().port;
    await first.goto(url); await second.goto(url + '/second');
    const [port] = (await fs.readFile(path.join(profile, 'DevToolsActivePort'), 'utf8')).split(/\r?\n/);
    const rpc = companion(() => chromium.connectOverCDP('http://127.0.0.1:' + port, {noDefaults:true}));
    const tab = (await rpc({op:'tabs'})).find(item => item.title === 'First').id;
    const agent = args => rpc({op:'command',tab,args});
    const snapshot = await agent(['observe','overview']);
    const ref = /button "Test click" \[ref=(\w+)\]/.exec(snapshot)[1];
    await assert.rejects(rpc({op:'validate', tab, args:[['click',ref],['tab-close']]}));
    assert.equal(await first.title(),'First');
    await second.bringToFront();
    await agent(['click',ref]);
    assert.equal(await agent(['get','title']),'Clicked');
    assert.equal(await second.title(),'Second');
    const field = /textbox "Name" \[ref=(\w+)\]/.exec(await agent(['snapshot']))[1];
    await agent(['focus',field]);
    const view = await rpc({op:'attach',tab});
    const send = (method,params) => rpc({op:'send',tab,view,method,params});
    await send('Page.startScreencast',{format:'jpeg',quality:60});
    await send('Input.insertText',{text:'from the panel'});
    assert.equal(await first.getByRole('textbox').inputValue(),'from the panel');
    assert.equal(await second.getByRole('textbox').inputValue(),'');
    let frame;
    for(let attempt=0; attempt<8 && !frame; attempt++)
      frame = await rpc({op:'next',tab,view,timeout:500});
    assert.ok(frame?.data.length > 100);
    await send('Page.screencastFrameAck',{sessionId:frame.sessionId});
    await rpc({op:'detach',tab,view});
    assert.equal(first.isClosed(),false);
    await first.close();
    // The companion has its own CDP connection and receives the target-closed notification asynchronously.
    for (let i = 0; i < 40 && (await rpc({op:'tabs'})).some(item => item.id === tab); i++)
      await new Promise(resolve => setTimeout(resolve, 25));
    await assert.rejects(agent(['get','title']), /unavailable/);
    assert.equal(await second.title(),'Second');
    const chosen = await rpc({op:'browser-acquire'});
    const runTab = (tab, args, exclude = []) => rpc({op:'tab-command', tab, args, exclude});
    const list = JSON.parse((await runTab(chosen.id, ['tab-list'])).output);
    const secondId = list.find(item => item.title === 'Second').id;
    await assert.rejects(runTab(chosen.id, ['tab-select',secondId], [secondId]));
    const opened = (await runTab(chosen.id, ['tab-new', url])).tab;
    assert.equal(opened.title,'First');
    assert.equal((await runTab(opened.id, ['tab-select',secondId])).tab.title,'Second');
    assert.equal((await runTab(secondId, ['tab-close',opened.id])).tab.id,secondId);
    const blank = (await runTab(secondId, ['tab-new'])).tab;
    assert.equal(await rpc({op:'command', whole:true, tab:blank.id, args:['get','url']}),'about:blank');
    await runTab(blank.id, ['tab-close']);
    const remaining = JSON.parse((await runTab(secondId, ['tab-list'])).output);
    const fresh = await rpc({op:'browser-acquire', exclude:remaining.map(item => item.id)});
    assert.equal(fresh.url,'about:blank');
    assert.ok(!remaining.some(item => item.id === fresh.id));
  } finally {
    await context?.close();
    server.close();
    if (path.dirname(await fs.realpath(profile)) === temp)
      await fs.rm(profile,{recursive:true,force:true,maxRetries:3});
  }
});
