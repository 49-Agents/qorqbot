"""The card of a pause reaches a dashboard that is opened during the pause: the real service, its real address, a real browser.

While the saved gate is closed every other request of the dashboard is refused, so a test of the function alone says nothing.
The browser is the one the dashboard's own tests use (``playwright`` under ``NODE_PATH``, ``CHROME_PATH``); without it the
case is skipped. ``QORQUT_TEST_PAGES`` names a folder for pictures of what the owner sees."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "distribution"))

import native_launch  # noqa: E402
from qorqut.service import main as service_main

import test_backup_open_sessions
import test_backup_window as windows

PAUSE = ("Changes have been paused since the last backup. Qorqbot could not write to its database. The disk may be full. Free some "
         "space. Changes open again by themselves.")
REFUSED = ("Qorqbot has been paused since the last backup. It could not write to its database. The disk may be full. Free some space. "
           "Changes open again by themselves.")
PAGE = r"""
const {chromium} = require('playwright');
const [origin, pictures] = process.argv.slice(1);
const lines = require('node:readline').createInterface({input: process.stdin})[Symbol.asyncIterator]();
(async () => {
  const browser = await chromium.launch({headless: true, executablePath: process.env.CHROME_PATH || undefined});
  try {
    const page = await browser.newPage({viewport: {width: 1280, height: 900}});
    const answers = {};
    page.on('response', answer => { const url = new URL(answer.url()); if (url.pathname.startsWith('/api/')) answers[url.pathname] = answer.status(); });
    const look = name => page.evaluate(() => [...document.querySelectorAll('.backup-notice')].map(bar => {
      const box = bar.getBoundingClientRect(), on = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
      return {text: bar.querySelector('span').firstChild.textContent, onTop: bar.contains(on),
        problem: bar.querySelector('.backup-notice-problem:not([hidden])')?.textContent || null};
    })).then(async cards => {
      if (pictures) await page.screenshot({path: `${pictures}/${name}.png`});
      console.log(JSON.stringify({cards, answers, others, body: (await page.evaluate(() => document.body.innerText)).slice(0, 4000)}));
    });
    await page.goto(origin + '/', {waitUntil: 'load', timeout: 60000});
    await page.locator('.backup-notice').first().waitFor({state: 'attached', timeout: 30000});
    await page.waitForTimeout(2000);
    // Everything else that could stand in the corner is asked for as well: it stays hidden beside the cards.
    const others = await page.evaluate(() => {
      toast('A short message'); notify({text: 'A reply', replyAgentId: 'a'}); setupNotice.show({chrome_installed: false});
      let host = document.querySelector('#sg-toast-host');
      if (!host) { host = document.createElement('div'); host.id = 'sg-toast-host'; document.querySelector('#toasts').append(host); }
      host.insertAdjacentHTML('beforeend', '<div>A signoff waits</div>');
      const found = [...document.querySelectorAll('.chrome-notice, #sg-toast-host > div, #toasts .toast')];
      return {asked: found.length, shown: found.filter(el => el.getClientRects().length).map(el => el.textContent)};
    });
    await look('paused');
    await lines.next();
    await page.locator('.backup-notice').nth(1).getByRole('button', {name: 'Dismiss'}).click();
    await page.locator('.backup-notice-problem:not([hidden])').waitFor({timeout: 30000});
    await look('close-refused');
    await lines.next();
    await page.waitForFunction(() => document.querySelectorAll('.backup-notice').length === 1, null, {timeout: 60000});
    await look('open-again');
    await lines.next();
    await page.locator('#project-retry').click();
    await page.locator('#project-retry').waitFor({state: 'detached', timeout: 30000});
    await page.waitForTimeout(2000);
    await look('tried-again');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
"""


def browser_ready():
    node = shutil.which("node")
    return bool(node) and subprocess.run([node, "-e", "require('playwright')"], capture_output=True, timeout=60).returncode == 0


@unittest.skipUnless(browser_ready(), "Playwright is not available to node")
class OpenedDuringThePause(windows.WindowCase):
    def serve_page(self):
        """The started service, answering at the address it was given."""
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        origin, apps, real = f"http://127.0.0.1:{port}", [], service_main.assemble
        with mock.patch.object(test_backup_open_sessions, "ORIGIN", origin), \
                mock.patch.object(service_main, "assemble", side_effect=lambda *a, **o: apps.append(real(*a, **o)) or apps[-1]):
            runtime = self.serve()
        server = uvicorn.Server(uvicorn.Config(apps[0], host="127.0.0.1", port=port, log_level="warning", access_log=False))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        def stop():
            server.should_exit = True
            thread.join(60)
        self.addCleanup(stop)
        self.wait("the server", lambda: server.started)
        return runtime, origin

    def test_the_owner_sees_the_card_and_what_comes_after_it(self):
        runtime, origin = self.serve_page()
        disk, _ = self.full_at_the_copy(runtime)
        runtime.maintenance_capture.poll_once()
        page = subprocess.Popen([shutil.which("node"), "-e", PAGE, origin, os.environ.get("QORQUT_TEST_PAGES", "")], text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(page.communicate)
        self.addCleanup(page.kill)

        def look(go=True):
            if go:
                page.stdin.write("go\n")
                page.stdin.flush()
            line = page.stdout.readline()
            self.assertTrue(line, page.stderr.read() if not line else "")
            if folder := os.environ.get("QORQUT_TEST_PAGES"):
                with (Path(folder) / "seen.jsonl").open("a") as seen:
                    seen.write(line)
            return json.loads(line)
        first = look(go=False)
        self.assertEqual([(card["text"], card["onTop"]) for card in first["cards"]][0], (PAUSE, True), first)
        self.assertEqual(len(first["cards"]), 2, first)
        self.assertIn("There was not enough space.", first["cards"][1]["text"])
        self.assertGreaterEqual(first["others"]["asked"], 2, first["others"])
        self.assertEqual(first["others"]["shown"], [])
        self.assertTrue(first["cards"][1]["onTop"])
        self.assertEqual(first["answers"]["/api/root/backup-notices"], 200)
        self.assertIn(503, first["answers"].values())               # the rest of the dashboard is refused in this state
        self.assertEqual(native_launch.running_notices(origin), [card["text"] for card in first["cards"]])   # ``./qorqbot status``
        self.assertEqual(look()["cards"][1]["problem"], REFUSED)
        disk.full = False
        self.wait("everything back", lambda: runtime.recovery_quiescer.paused is None)
        runtime.maintenance_capture.poll_once()
        (card,) = look()["cards"]
        self.assertIn("There was not enough space.", card["text"])
        self.assertIsNone(card["problem"])                          # the pause is over
        last = look()                                               # the page behind it still says the old thing until this
        self.assertNotIn("Could not load the dashboard", last["body"])
        self.assertNotIn(REFUSED, last["body"])


if __name__ == "__main__":
    unittest.main()
