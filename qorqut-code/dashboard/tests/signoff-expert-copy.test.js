'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {existsSync}=require('node:fs');
let chromium; try { ({chromium}=require('playwright')); } catch (_) { try { ({chromium}=require('playwright-core')); } catch (_) {} }
const {pathToFileURL}=require('node:url');
const path=require('node:path');
const chrome=[process.env.CHROME_PATH,'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe','/usr/bin/google-chrome','/usr/bin/chromium'].find(p=>p && existsSync(p));
test('verified owner brief cards copy the exact reading instruction with a selectable fallback', {skip:(!chrome || !chromium) && 'Local Playwright and Chrome are unavailable'},async()=>{
  const file=pathToFileURL(path.join(__dirname,'fixtures/signoff-expert-copy.html')).href;
  const browser=await chromium.launch({headless:true,executablePath:chrome,args:['--allow-file-access-from-files']});
  let out;
  try {
    const page=await browser.newPage();
    await page.goto(file);
    await page.waitForFunction(()=>document.getElementById('out').textContent.length>0);
    out=JSON.parse(await page.locator('#out').textContent());
  } finally { await browser.close(); }
  assert.equal(out.error,undefined,out.error);
  for(const key of ['unverified','allowed','excluded','unsafeIdRejected','stateUnchanged','failureFallback','missingFallback','verifiedAfterRead','nonowner','noWrites']) assert.equal(out[key],true,key);
  assert.equal(out.line,'Read brief Signoff `12abcdef-1234-5678-9abc-123456789012` with `signoffs_get` using `response_detail="text"`. If the result is cut, restart with `brief_cursor="start"` and read all pages. Follow the Operations and Context originals, related work and later changes. Explain what I want and why, what exists, what changed and what remains unclear. Cite the originals and flag anything you couldn’t open. Stop there for this turn.');
  assert.equal(out.copiedStatus,'Copied for Expert.');
  assert.equal(out.failureStatus,'Clipboard unavailable. Select and copy the instruction below.');
});
