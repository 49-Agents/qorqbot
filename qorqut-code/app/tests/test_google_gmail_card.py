"""The Gmail Signoff card script (``assets/gmail.js``), run in node with the dashboard's helpers stubbed.

It must register exactly the three sending tools under their names and under the names they had before the extension came
under the contract (a Signoff stored under an old name is drawn the same way), never the Fastmail aliases, which would collide
when both are selected. It shows the frozen mail to the owner and lets the owner edit only the subject and the body."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import unittest

SCRIPT = Path(__file__).resolve().parents[2] / "extensions" / "google" / "code" / "qorqut_google" / "assets" / "gmail.js"
HARNESS = r"""
const vm = require('vm'), fs = require('fs');
const registered = new Map();
const eq = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const box = {
  registerSignoffRenderer: (op, renderer) => registered.set(op, renderer),
  esc: s => String(s).replace(/[&<>"']/g, c => '&#' + c.charCodeAt(0) + ';'),
  sgField: (label, html) => `<div data-f="${label}">${html}</div>`,
  sgNonblank: v => typeof v === 'string' && v.trim() !== '',
  sgStringList: v => Array.isArray(v) && v.every(x => typeof x === 'string' && x.trim() !== ''),
  sgUnavailable: what => ({ ok: false, what }),
  sgTextBlock: text => `<pre>${text}</pre>`,
  sgEqual: eq,
};
box.sgEmailTextHtml = (subject, body) => `<i data-s>${box.esc(subject)}</i><b data-b>${box.esc(body)}</b>`;
box.sgMailFiles = (extension, files) => files && files.length ? `<ul data-x="${extension}">${files.map(f => `<li>${box.esc(f.filename)}</li>`).join('')}</ul>` : '';
box.sgFrozenFields = (preview, type) => {
  const changes = (preview && Array.isArray(preview.changes) ? preview.changes : []).filter(c => c && c.kind === 'structured' && c.resource && c.resource.resource_type === type);
  if (changes.length !== 1 || !Array.isArray(changes[0].fields)) return null;
  const map = new Map();
  for (const f of changes[0].fields) { if (!f || typeof f.path !== 'string' || !('after' in f)) return null; map.set(f.path, f.after); }
  return map;
};
vm.createContext(box);
vm.runInContext(fs.readFileSync(process.env.SCRIPT, 'utf8'), box);
const fields = (extra = {}) => ({ changes: [{ kind: 'structured', resource: { resource_type: 'gmail_account' }, fields: Object.entries({
  account_id: 'g0123456789abcdef', from_address: 'owner@example.com', to: ['friend@example.org'], subject: 'Hello <b>', body: 'Hi & bye', ...extra,
}).map(([path, after]) => ({ path, after })) }] });
const send = registered.get('google_gmail_send');
const forwardEffects = ['Source body:\nFrom: a@example.net\nSubject: S\n\nOriginal text', 'Source attachments: None'];
const out = {
  names: [...registered.keys()].sort(),
  flags: [...registered.values()].map(r => [r.email, r.message]),
  send: send.preview(fields(), ['Approving queues this email for sending. Saving edits does not send it.'], 'google_gmail_send'),
  noTo: send.preview(fields({ to: [] }), [], 'google_gmail_send'),
  noBody: send.preview(fields({ body: 5 }), [], 'google_gmail_send'),
  forwardBare: registered.get('google_gmail_forward').preview(fields({ forward_message_id: 'm1' }), [], 'google_gmail_forward'),
  forward: registered.get('google_gmail_forward').preview(fields({ forward_message_id: 'm1' }), forwardEffects, 'google_gmail_forward'),
  forwardOld: registered.get('gmail_forward').preview(fields({ forward_message_id: 'm1' }), forwardEffects, 'gmail_forward'),
  sendOld: registered.get('gmail_send').preview(fields(), ['Approving queues this email for sending. Saving edits does not send it.'], 'gmail_send'),
  attachments: send.preview(fields({ attachments: [{ filename: 'a.pdf', content_type: 'application/pdf', sha256: 'x' }] }), [], 'google_gmail_send'),
  values: send.values({ preview: fields() }),
  noValues: send.values({ preview: { changes: [] } }),
  errors: [send.fieldError('subject', 'ok'), send.fieldError('subject', 'a\nb'), send.fieldError('body', ''), send.fieldError('body', 'a\0b'),
           send.fieldError('body', 'x'.repeat(50001)), send.fieldError('to', 'x'), send.fieldError('subject', 5)],
};
process.stdout.write(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class CardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        run = subprocess.run(["node", "-"], input=HARNESS, capture_output=True, text=True, timeout=30, env={**os.environ, "SCRIPT": str(SCRIPT)})
        if run.returncode:
            raise AssertionError(run.stderr[-2000:])
        cls.out = json.loads(run.stdout)

    def test_it_registers_exactly_the_three_sending_tools_and_their_old_names_as_email_message_cards(self):
        self.assertEqual(self.out["names"], ["gmail_forward", "gmail_reply", "gmail_send",
                                             "google_gmail_forward", "google_gmail_reply", "google_gmail_send"])
        self.assertEqual(self.out["flags"], [[True, True]] * 6)

    def test_a_mail_held_under_an_old_name_is_drawn_as_it_is_under_the_new_one(self):
        self.assertEqual(self.out["sendOld"], self.out["send"])
        self.assertEqual(self.out["forwardOld"], self.out["forward"])

    def test_the_owner_sees_the_frozen_mail_escaped_and_not_the_queue_machinery(self):
        card = self.out["send"]

        self.assertTrue(card["ok"])
        self.assertEqual(card["hiddenResources"], ["gmail_account", "jobs"])
        for shown in ('data-f="From"', "owner@example.com", 'data-f="To"', "friend@example.org", "Hello &#60;b&#62;", "Hi &#38; bye"):
            self.assertIn(shown, card["html"])
        self.assertNotIn("<b>", card["html"].replace('<b data-b>', ''))
        self.assertEqual(card["effects"], ["Approving queues this email for sending. Saving edits does not send it."])
        self.assertIn("a.pdf", self.out["attachments"]["html"])
        self.assertNotIn("sha256", self.out["attachments"]["html"])

    def test_a_plan_without_recipients_or_text_is_shown_as_unavailable_not_as_an_empty_mail(self):
        self.assertEqual(self.out["noTo"], {"ok": False, "what": "email"})
        self.assertEqual(self.out["noBody"], {"ok": False, "what": "email"})

    def test_a_forward_shows_its_source_and_is_unavailable_without_it(self):
        self.assertEqual(self.out["forwardBare"], {"ok": False, "what": "forwarded email content"})
        forward = self.out["forward"]
        self.assertTrue(forward["ok"])
        self.assertIn("Forwarded message", forward["html"])
        self.assertIn("Original text", forward["html"])
        self.assertEqual(forward["effects"], [])

    def test_only_the_subject_and_the_body_can_be_edited(self):
        self.assertEqual(self.out["values"], {"subject": "Hello <b>", "body": "Hi & bye"})
        self.assertIsNone(self.out["noValues"])
        self.assertEqual(self.out["errors"][0], "")
        self.assertIn("one line", self.out["errors"][1])
        self.assertIn("Enter text", self.out["errors"][2])
        self.assertIn("null characters", self.out["errors"][3])
        self.assertIn("at most 50,000", self.out["errors"][4])
        self.assertEqual(self.out["errors"][5:], ["This field cannot be edited."] * 2)


if __name__ == "__main__":
    unittest.main()
