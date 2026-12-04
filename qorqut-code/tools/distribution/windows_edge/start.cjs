'use strict';
const fs = require('node:fs');
const path = require('node:path');
const {spawnSync} = require('node:child_process');

function start() {
  if (process.platform !== 'win32' || Number(process.versions.node.split('.')[0]) < 22)
    throw new Error('Run Start-Edge.cmd with Node.js 22 or later on Windows.');
  const [distro = 'Ubuntu-24.04', install = ''] = process.argv.slice(2);
  const setup = fs.readFileSync(path.join(__dirname, 'configure.py'), 'utf8');
  const result = spawnSync('wsl.exe', ['-d', distro, '--exec', 'python3', '-', install], {
    input:setup, encoding:'utf8', stdio:['pipe','pipe','inherit']
  });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error('Edge setup did not complete. See README.txt.');
  const {root, changed} = JSON.parse(result.stdout);
  if (changed) console.log('Edge configured. If Qorqbot is already running, restart it in Ubuntu.');
  console.log('Keep this window open while using Edge. Press Ctrl+C to stop the companion.');
  const relay = spawnSync(process.execPath, [path.join(__dirname, 'companion.cjs'), distro, '', root + '/runtime/venv/bin/python'], {stdio:'inherit'});
  if (relay.error) throw relay.error;
  process.exitCode = relay.status ?? 1;
}

try { start(); } catch (error) { console.error(error.message); process.exitCode = 1; }
