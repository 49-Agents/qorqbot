'use strict';
// Shared by the Signoff speed tests: the real dashboard files in a browser page with only the network faked
// (fixtures/signoff-speed.html and signoff-speed-rig.js). One browser serves every test of a file; each test gets its own page.
// SPEED_ONLY=<text> runs only the tests whose name contains the text.
const {test,after}=require('node:test');
const path=require('node:path');
const fs=require('node:fs');
const {pathToFileURL}=require('node:url');
let chromium;
try { ({chromium}=require('playwright')); } catch (_) { /* Optional local browser dependency. */ }
const executable=process.env.CHROME_PATH || chromium?.executablePath();
const available=!!chromium && fs.existsSync(executable);
const only=process.env.SPEED_ONLY;
const browserTest=(name,run)=>test(name,{skip:(!available && 'Local Playwright Chromium is unavailable') || (only && !name.includes(only) && 'Not selected')},run);
const fixture=pathToFileURL(path.join(__dirname,'fixtures/signoff-speed.html')).href;
let shared=null;
after(async()=>{ if(shared) await (await shared).close(); });
// Opens the page. `setup(rig)` runs in the page before any dashboard file, to seed Signoffs and settings.
// `before(page)` runs before the page loads (to break storage, for instance).
async function open(setup=()=>{}, {viewport={width:900,height:800},before}={}) {
  shared ||= chromium.launch({headless:true,executablePath:executable,args:['--allow-file-access-from-files']});
  const context=await (await shared).newContext({viewport});
  const page=await context.newPage(), errors=[];
  page.setDefaultTimeout(4000);
  page.on('pageerror',error=>errors.push(error.message));
  await page.addInitScript(source=>{window.__setupSource=source;},setup.toString());
  await before?.(page);
  await page.goto(fixture);
  return {page,errors,context,close:()=>context.close()};
}
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
module.exports={browserTest,open,sleep};
