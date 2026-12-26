'use strict';
// node --test qorqut-code/dashboard/tests/extension-asset-names.test.js
// An extension's own script runs in the dashboard's page and uses the dashboard's Signoff and email helpers by name. Nothing in
// the dashboard's files shows that use, so a helper that looks unused here may still be needed there.
const {test}=require('node:test'), assert=require('node:assert/strict'), fs=require('node:fs'), path=require('node:path');
const js=path.join(__dirname,'../js'), extensions=path.join(__dirname,'../../extensions');
const scripts=dir=>fs.readdirSync(dir,{withFileTypes:true}).flatMap(entry=>entry.isDirectory()?scripts(path.join(dir,entry.name)):
  /\/assets\/[^/]+\.js$/.test(path.join(dir,entry.name))?[path.join(dir,entry.name)]:[]);
const defined=source=>[...source.matchAll(/^(?:async )?(?:function\*?|const|let|class) +([\w$]+)/gm)].map(m=>m[1]);

test('every Signoff and email helper an extension script uses is defined by the dashboard or by that script',()=>{
  const page=new Set(fs.readdirSync(js).filter(name=>name.endsWith('.js')).flatMap(name=>defined(fs.readFileSync(path.join(js,name),'utf8'))));
  const files=scripts(extensions);
  assert.ok(files.length>=4,'the extension scripts are found');
  for(const file of files){
    const source=fs.readFileSync(file,'utf8'), own=new Set(defined(source));
    const used=new Set([...source.matchAll(/(?<![\w$.'"-])((?:sg|conversation)[A-Z][\w$]*)/g)].map(m=>m[1]));
    assert.deepEqual([...used].filter(name=>!page.has(name) && !own.has(name)),[],path.basename(file));
  }
});
