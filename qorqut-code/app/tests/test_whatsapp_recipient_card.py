"""The exact frozen WhatsApp destination is visible on both send Signoffs."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import unittest

SCRIPT = Path(__file__).resolve().parents[2] / "extensions" / "whatsapp" / "code" / "qorqut_whatsapp" / "assets" / "whatsapp.js"
HARNESS = r"""
const vm = require('vm'), fs = require('fs');
const registered = new Map();
const box = {
  registerSignoffRenderer: (op, renderer) => registered.set(op, renderer),
  esc: s => String(s).replace(/[&<>"']/g, c => '&#' + c.charCodeAt(0) + ';'),
  sgField: (label, html) => `<div data-f="${label}">${html}</div>`,
  sgNonblank: v => typeof v === 'string' && v.trim() !== '',
  sgUnavailable: what => ({ok: false, what}),
  sgTextBlock: (value, label) => `<pre class="sg-text">${String(value)}</pre>`,
  sgFrozenFields: (preview, type) => {
    const changes = (preview?.changes || []).filter(c => c.kind === 'structured' && c.resource?.resource_type === type);
    if (changes.length !== 1 || !Array.isArray(changes[0].fields)) return null;
    return new Map(changes[0].fields.map(f => [f.path, f.after]));
  },
};
vm.createContext(box);
vm.runInContext(fs.readFileSync(process.env.SCRIPT, 'utf8'), box);
const fields = extra => ({changes: [{kind:'structured', resource:{resource_type:'whatsapp_account'},
  fields: Object.entries(extra).map(([path,after]) => ({path,after}))}]});
const text = registered.get('whatsapp_send');
const file = registered.get('whatsapp_send_file');
const out = {
  first: text.preview(fields({chat_id:'111@lid', chat_name:'Sam', text:'Hello'})),
  second: text.preview(fields({chat_id:'222@lid', chat_name:'Sam', text:'Hello'})),
  unknown: text.preview(fields({chat_id:'333@lid', chat_name:'', text:'Hi'})),
  invalid: text.preview(fields({chat_id:'', chat_name:'Sam', text:'Hello'})),
  escaped: text.preview(fields({chat_id:'<test>@lid', chat_name:'Sam <x>', text:'Hi'})),
  file: file.preview(fields({chat_id:'222@lid', chat_name:'Sam', file_name:'test.pdf', file_kind:'document',
    file_sha256:'abc123', file_size:123, caption:'Hi'})),
  textValues: text.values({preview:fields({chat_id:'111@lid',chat_name:'Sam',text:'Hello'})}),
  fileValues: file.values({preview:fields({chat_id:'222@lid',chat_name:'Sam',file_name:'test.pdf',file_kind:'document',caption:'Hi'})}),
};
process.stdout.write(JSON.stringify(out));
"""

@unittest.skipUnless(shutil.which("node"), "node is not installed")
class WhatsAppRecipientCardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        run = subprocess.run(["node", "-"], input=HARNESS, capture_output=True, text=True, timeout=30,
                             env={**os.environ, "SCRIPT": str(SCRIPT)})
        if run.returncode:
            raise AssertionError(run.stderr[-2000:])
        cls.out = json.loads(run.stdout)

    def test_same_name_different_frozen_destinations_are_distinguishable(self):
        a, b = self.out["first"], self.out["second"]
        self.assertTrue(a["ok"] and b["ok"])
        for card, expected, other in ((a, "111@lid", "222@lid"), (b, "222@lid", "111@lid")):
            self.assertIn("Sam", card["html"])
            self.assertIn('data-f="Chat ID"', card["html"])
            self.assertIn(expected, card["html"])
            self.assertNotIn(other, card["html"])
            self.assertEqual(card["hiddenResources"], ["whatsapp_account", "jobs"])

    def test_file_shows_the_frozen_destination_too(self):
        card = self.out["file"]
        self.assertTrue(card["ok"])
        self.assertIn("222@lid", card["html"])
        self.assertIn("test.pdf", card["html"])
        self.assertIn("abc123", card["html"])

    def test_unknown_name_retains_exact_id_and_missing_id_is_not_rendered(self):
        self.assertIn("333@lid", self.out["unknown"]["html"])
        self.assertEqual(self.out["invalid"], {"ok": False, "what": "WhatsApp message"})

    def test_recipient_fields_are_escaped_and_not_editable(self):
        card = self.out["escaped"]["html"]
        self.assertIn("&#60;test&#62;@lid", card)
        self.assertIn("Sam &#60;x&#62;", card)
        self.assertNotIn("<test>", card)
        self.assertEqual(self.out["textValues"], {"text": "Hello"})
        self.assertEqual(self.out["fileValues"], {"caption": "Hi"})

if __name__ == "__main__":
    unittest.main()
