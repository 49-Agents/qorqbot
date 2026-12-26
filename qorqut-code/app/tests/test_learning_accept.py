"""The owner's decision on a saved learning, through the dashboard's own routes and in a real runtime.

Accepting a ``context`` learning freezes it as a Context source: one upload, one source version, one filing and one job. The
plan is saved before its file is written, so an accept that a crash cut off there is finished by the next start, also when an
older version prepared it. When it cannot be finished, the learning stays open and its card tells the owner.

The instance is made from this checkout's last commit (``instance_template``). The background worker and the filing loop are
kept from starting, so nothing files the source and no client runs."""
import json
from pathlib import Path
import tempfile
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import InvocationOptions, canonical_hash, new_id

from test_extension_runtime import REPOSITORY, _commit, remove_tree, stop_runtime

ORIGIN = "http://127.0.0.1:8765"
TEXT = "Reports name their <source> & date."
COUNTED = ("documents WHERE path LIKE 'context/_inbox/%'", "context_source_versions", "context_filings", "jobs")


class Cut(BaseException):
    """The process ends here. It is no ``Exception``, so nothing of the product handles it."""


class LearningAcceptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        commit = _commit()
        if commit is None:
            raise unittest.SkipTest("needs a Git checkout of the repository")
        from instance_template import seeded_instance
        root = Path(tempfile.mkdtemp()).resolve()
        cls.addClassCleanup(remove_tree, root)
        cls.export = root / "export"
        cls.paths, cls.created = seeded_instance(
            root / "instance", cls.export, repository=REPOSITORY, commit=commit,
            removed=("openrouter", "slack", "whatsapp", "imessage", "google", "mail", "fastmail", "telegram"))

    def setUp(self):
        self.runtime = None
        self.addCleanup(self.stop)
        self.start()

    def stop(self):
        runtime, self.runtime = self.runtime, None
        if runtime is not None:
            stop_runtime(runtime)

    def start(self):
        """The service's start. It recovers what a process before it left unfinished."""
        from starlette.testclient import TestClient
        from qorqut.background.integration import attach_background
        from qorqut.service.local import LocalFiles
        from qorqut.service.runtime import build_runtime
        from qorqut.service.web import create_app
        from qorqut.transport.auth import Authentication
        from qorqut.transport.compatibility import DashboardCompatibility
        self.stop()
        self.runtime = build_runtime(self.export, paths=self.paths, make_tables=True)
        # The programs are attached as the service attaches them, but neither their worker nor the filing loop runs.
        attach_background(self.runtime, self.runtime.programs).start = lambda: None
        self.runtime.context_services.start = lambda: None
        self.runtime.start()
        auth = Authentication(self.runtime.database, self.paths, bootstrap_token="t" * 43,
                              integration_adapter=self.runtime.selection.integration_adapter)
        app = create_app(self.runtime, origins=(ORIGIN,), authentication=auth, manage_lifecycle=False,
                         compatibility=DashboardCompatibility(self.runtime, background=self.runtime.background,
                                                              local_files=LocalFiles(self.runtime)))
        self.client = TestClient(app, base_url=ORIGIN)
        self.client.cookies.set("qorqut_session", auth.issue_browser())

    def send(self, identity, action, **body):
        return self.client.post(f"/api/root/learnings/{identity}/{action}", json=body, headers={"origin": ORIGIN})

    def decide(self, identity, state, **body):
        response = self.send(identity, "state", state=state, **body)
        self.assertEqual(response.status_code, 200, response.text)

    def learning(self):
        identity = new_id()
        with self.runtime.database.transaction() as uow:
            uow.repository("learning_candidates", project_id=None).insert({"id": identity, "candidate_json": {
                "id": identity, "bucket": "context", "tag": "rule", "scope": "global", "text": TEXT, "said_by": "owner",
                "confidence": 0.9, "created": "2026-12-01T10:00:00Z", "evidence": {"session": "made-up", "turns": ["T1"],
                                                                                  "owner_quote": TEXT}}})
        return identity

    def rows(self, sql, *values):
        with self.runtime.database.read() as uow:
            return [dict(row) for row in uow.connection.execute(sql, values)]

    def count(self):
        return {what: self.rows(f"SELECT COUNT(*) AS n FROM {what}")[0]["n"] for what in COUNTED}

    def listed(self, identity):
        response = self.client.get("/api/root/learnings")
        self.assertEqual(response.status_code, 200, response.text)
        return next((item for item in response.json()["items"] if item["id"] == identity), None)

    def receipts(self, identity):
        return [row["state"] for row in self.rows("SELECT state, change_set FROM apply_receipts ORDER BY created_at")
                if identity.encode() in row["change_set"]]

    def assert_accepted(self, identity, before, text=TEXT, note=""):
        """One source with exactly the learning's text and metadata, and one filing and job for it."""
        from qorqut.composition.locations import document_root
        from qorqut_context.integration.filing import envelope
        from qorqut_operations.documents.serialization import split_document
        self.assertEqual(self.count(), {what: number + 1 for what, number in before.items()})
        row = self.rows("SELECT filing_json FROM learning_candidates WHERE id=?", identity)[0]
        filing = json.loads(row["filing_json"])
        document = self.rows("SELECT path, kind, metadata_json FROM documents WHERE id=?", filing["upload_id"])[0]
        _, stored = split_document((document_root(self.paths, None, document["path"]) / document["path"]).read_bytes())
        queued = self.rows("SELECT i.payload_json, v.source_digest FROM context_filings f JOIN context_inputs i ON i.id=f.input_id "
                           "JOIN context_source_versions v ON v.id=f.source_version_id WHERE f.job_id=?", filing["job_id"])[0]
        content = json.loads(queued["payload_json"])["content"]
        source = envelope.parse(content)
        self.assertEqual(envelope.fingerprint(content), queued["source_digest"])
        escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        self.assertEqual(source["body"], '<learning format="1" tag="rule">\n<text>' + escaped + "</text>\n<owner-note>" + note
                         + '</owner-note>\n<source scope="global" learning-id="' + identity + '" />\n</learning>\n')
        self.assertEqual(stored.strip(), source["body"].strip())
        self.assertEqual(filing["snapshot_hash"], canonical_hash(source["body"]))
        self.assertEqual(source["metadata"], {
            "document_kind": document["kind"], "origin": "upload", "date": json.loads(document["metadata_json"])["date"],
            "title": "Rule: " + text, "source": "accepted-learning", "format": "learning-v1",
            "uploaded_by": self.created["owner_principal_id"], "learning_tag": "rule", "source_snapshot_hash": filing["snapshot_hash"],
            "references": [{"resource_type": "learning_candidates", "resource_id": identity, "project_id": None}]})
        self.assertIsNone(self.listed(identity))
        self.assertEqual(self.receipts(identity)[-1], "applied")
        self.assertEqual(self.rows("SELECT * FROM resource_claims"), [])

    def cut_off(self, identity):
        """The owner accepts, and the process ends after the plan is saved and before its file is written."""
        from qorqut.bootstrap.initialize import owner_context
        def cut(receipt_id):
            raise Cut
        self.runtime.application.file_executor.file_applier.apply = cut
        with self.assertRaises(Cut):
            self.runtime.application.invoke(owner_context(self.created["owner_principal_id"]), "learnings_review",
                                            {"learning_id": identity, "state": "accepted"},
                                            InvocationOptions(idempotency_key=new_id(), expected_revision=1))
        self.assertEqual(self.receipts(identity), ["applying"])
        self.assertIn("intake_pending", self.listed(identity))

    def test_the_owner_accepts(self):
        identity, before = self.learning(), self.count()
        self.decide(identity, "accepted", note="Use it.")
        self.assert_accepted(identity, before, note="Use it.")

    def test_the_owner_accepts_an_edited_text(self):
        identity, before = self.learning(), self.count()
        self.assertEqual(self.send(identity, "edit", text="Reports name their source.").status_code, 200)
        self.decide(identity, "accepted")
        self.assert_accepted(identity, before, "Reports name their source.")

    def test_the_owner_rejects(self):
        identity, before = self.learning(), self.count()
        self.decide(identity, "rejected", note="Not a rule.")
        self.assertEqual(self.count(), before)
        item = self.listed(identity)
        self.assertEqual((item["state"], item["filing"]), ("rejected", {}))
        self.assertNotIn("intake_failed", item)

    def test_the_next_start_finishes_a_cut_off_accept_once(self):
        identity, before = self.learning(), self.count()
        self.cut_off(identity)
        self.assertEqual(self.count(), before)
        self.start()
        self.assert_accepted(identity, before)
        self.assertEqual(self.runtime.application.file_executor.recover_pending(self.runtime.application), [])
        self.assert_accepted(identity, before)

    def test_a_cut_off_accept_that_cannot_be_finished_is_told_to_the_owner(self):
        identity, before = self.learning(), self.count()
        other = self.learning()
        self.cut_off(identity)
        with self.runtime.database.transaction() as uow:   # another writer, as the product's own edit waits for the accept
            candidates = uow.repository("learning_candidates", project_id=None)
            row = candidates.get(identity)
            candidates.update(identity, {"agent_note": "changed"}, expected_revision=row["revision"])
        self.start()
        self.assertEqual(self.count(), before)
        self.assertEqual(self.rows("SELECT * FROM resource_claims"), [])
        item = self.listed(identity)
        self.assertEqual((item["state"], item["text"]), ("open", TEXT))
        self.assertEqual(set(item["intake_failed"]), {"state", "at"})
        self.assertEqual(item["intake_failed"]["state"], "conflicted")
        self.assertNotIn("intake_failed", self.listed(other))
        # The next decision ends the notice; it can be the same approval again.
        self.decide(identity, "rejected", note="Not now.")
        self.assertNotIn("intake_failed", self.listed(identity))
        self.decide(identity, "open")
        self.assertNotIn("intake_failed", self.listed(identity))
        self.decide(identity, "accepted")
        self.assert_accepted(identity, before, note="Not now.")


if __name__ == "__main__":
    unittest.main()
