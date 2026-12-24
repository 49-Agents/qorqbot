"""The notes-backlog scripts on fixtures: the register and file plans against a small instance, with a stubbed API.

The scripts are operator tools, so the fixture is a small instance root of the shape they read: a SQLite database
with the committed schema's own columns and projects' ``notes/`` folders. The approved backlog arrives as the CSV the
separate triage workflow produces (``path`` relative to ``operations/``, ``project_id``, ``action``,
``file_to_context``, optional ``author_id``). Nothing here talks to a live service: the dry-run paths send nothing,
and ``--apply`` is exercised only through a stub that records the requests it would have sent."""
import contextlib
import csv
import importlib.util
import io
import json
import sqlite3
import unittest
from pathlib import Path
from sys import path as sys_path
from tempfile import TemporaryDirectory
from uuid import uuid4

TOOLS = Path(__file__).resolve().parents[1] / "notes_backlog"
sys_path.insert(0, str(TOOLS))


def load(name):
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The scripts import this module by name, so the tests patch the one shared instance they resolve.
import backlog_common as common  # noqa: E402
register = load("register")
filing = load("file")

UUIDISH = str(uuid4())


class StubApi:
    """Records the requests the scripts would send, and answers with canned operation envelopes."""

    def __init__(self, replies=None):
        self.base = "http://127.0.0.1:1096"
        self.requests = []
        self.replies = list(replies or [])

    def post(self, path, body):
        self.requests.append((path, body))
        reply = self.replies.pop(0) if self.replies else {"status": "ok", "data": {"document": {"id": UUIDISH}}}
        return 200, reply


class InstanceFixture(unittest.TestCase):
    """A small instance: one active project of notes, one archived project, and their folders on disk."""

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.instance = self.root / "instance"
        (self.instance / "operations" / ".runtime").mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.instance / "operations" / ".runtime" / "operations.sqlite3",
                                          isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self.addCleanup(self.connection.close)
        self.connection.executescript("""
            CREATE TABLE projects (id TEXT PRIMARY KEY, slug TEXT, name TEXT, folder TEXT, archived_at TEXT);
            CREATE TABLE documents (id TEXT PRIMARY KEY, project_id TEXT, path TEXT, kind TEXT, archived INTEGER,
                                    metadata_json TEXT);
        """)
        self.project_id = str(uuid4())
        self.connection.execute("INSERT INTO projects VALUES (?,?,?,?,NULL)",
                                (self.project_id, "alpha", "Alpha", None))
        self.connection.execute("INSERT INTO projects VALUES (?,?,?,?, '2026-11-01T00:00:00Z')",
                                (str(uuid4()), "gone", "Gone", None))
        self.notes = self.instance / "operations" / "projects" / "alpha" / "notes"
        self.notes.mkdir(parents=True, exist_ok=True)
        (self.instance / "operations" / "projects" / "gone" / "notes").mkdir(parents=True)
        self.approved = self.root / "approved.csv"
        self.printed = io.StringIO()

    def note(self, name, text=""):
        target = self.notes / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text or f"# {name}\n", encoding="utf-8")
        return target

    def register_document(self, path, metadata="{}"):
        self.connection.execute("INSERT INTO documents VALUES (?,?,?,?,0,?)",
                                (str(uuid4()), self.project_id, path, "project_owned_note", metadata))

    def write_approved(self, rows):
        columns = ["path", "project_id", "action", "file_to_context", "author_id"]
        with open(self.approved, "w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)
        return self.approved

    def row(self, path, *, action="register", filing="yes", author=UUIDISH, project_id=None):
        return {"path": path, "project_id": project_id or self.project_id, "action": action,
                "file_to_context": filing, "author_id": author}

    def command(self, module, *argv):
        with contextlib.redirect_stdout(self.printed):
            status = module.main([*argv])
        return status, self.printed.getvalue()

    def dry_run(self, module, report=None):
        argv = ["--instance-root", str(self.instance), "--approved", str(self.approved), "--dry-run"]
        if report:
            argv += ["--report", str(report)]
        return self.command(module, *argv)

    def apply(self, module, api, report=None):
        original = common.OwnerApi
        common.OwnerApi = lambda base=common.DEFAULT_API, timeout=120.0: api
        try:
            argv = ["--instance-root", str(self.instance), "--approved", str(self.approved), "--apply"]
            if report:
                argv += ["--report", str(report)]
            return self.command(module, *argv)
        finally:
            common.OwnerApi = original


class RegisterDryRunTests(InstanceFixture):
    def test_register_rows_are_planned_with_their_note_paths(self):
        self.note("notes/one.md")
        self.write_approved([self.row("projects/alpha/notes/one.md")])
        report = self.root / "register-report.csv"
        api = StubApi()
        status, printed = self.dry_run(register, report)
        self.assertEqual(status, 0)
        self.assertIn("1 rows to register", printed)
        self.assertIn("dry run", printed)
        self.assertEqual(api.requests, [])
        with open(report, newline="", encoding="utf-8") as stream:
            outcomes = {row["path"]: row for row in csv.DictReader(stream)}
        self.assertEqual(outcomes["projects/alpha/notes/one.md"]["outcome"], "planned")
        self.assertEqual(outcomes["projects/alpha/notes/one.md"]["note_path"], "notes/one.md")

    def test_a_subprojects_note_path_is_relative_to_its_own_folder(self):
        subproject = str(uuid4())
        self.connection.execute("INSERT INTO projects VALUES (?,?,?,?,?)",
                                (subproject, "nested", "Nested", "alpha/subprojects/nested", None))
        folder = self.instance / "operations" / "projects" / "alpha" / "subprojects" / "nested" / "notes"
        folder.mkdir(parents=True)
        (folder / "deep.md").write_text("# Deep\n")
        self.write_approved([self.row("projects/alpha/subprojects/nested/notes/deep.md", filing="no",
                                      project_id=subproject)])
        report = self.root / "register-report.csv"
        self.dry_run(register, report)
        with open(report, newline="", encoding="utf-8") as stream:
            outcomes = {row["path"]: row for row in csv.DictReader(stream)}
        self.assertEqual(outcomes["projects/alpha/subprojects/nested/notes/deep.md"]["note_path"],
                         "notes/deep.md")

    def test_non_register_actions_unresolvable_projects_and_registered_paths_are_reported_not_planned(self):
        self.note("notes/one.md")
        self.note("notes/two.md")
        self.register_document("notes/two.md")
        self.write_approved([self.row("projects/alpha/notes/one.md"),
                             self.row("projects/alpha/notes/two.md"),
                             self.row("projects/alpha/notes/three.md", action="working_file"),
                             self.row("projects/other/notes/four.md"),
                             self.row("projects/gone/notes/five.md", project_id=str(uuid4()))])
        report = self.root / "register-report.csv"
        api = StubApi()
        status, printed = self.dry_run(register, report)
        self.assertEqual(status, 0)
        self.assertEqual(api.requests, [])
        with open(report, newline="", encoding="utf-8") as stream:
            outcomes = {row["path"]: row["outcome"] for row in csv.DictReader(stream)}
        self.assertEqual(outcomes, {"projects/alpha/notes/one.md": "planned",
                                    "projects/alpha/notes/two.md": "already_registered",
                                    "projects/other/notes/four.md": "outside_project",
                                    "projects/gone/notes/five.md": "unknown_project"})

    def test_a_missing_required_column_is_refused_before_anything_runs(self):
        path = self.root / "bad.csv"
        path.write_text("path,project_id\nprojects/alpha/notes/one.md,x\n", encoding="utf-8")
        with self.assertRaises(SystemExit):
            register.main(["--instance-root", str(self.instance), "--approved", str(path), "--dry-run"])


class RegisterApplyTests(InstanceFixture):
    def test_the_apply_posts_notes_register_with_a_stable_idempotency_key(self):
        self.note("notes/one.md")
        self.write_approved([self.row("projects/alpha/notes/one.md")])
        api = StubApi()
        status, _ = self.apply(register, api)
        self.assertEqual(status, 0)
        (path, body), = api.requests
        self.assertEqual(path, "/api/project/alpha/operations/notes_register")
        self.assertEqual(body, {"target_project_id": self.project_id, "path": "notes/one.md",
                                "author_id": UUIDISH,
                                "idempotency_key": register.idempotency_key(self.project_id, "notes/one.md")})

    def test_an_error_envelope_is_reported_without_stopping_the_run(self):
        self.note("notes/one.md")
        self.note("notes/two.md")
        self.write_approved([self.row("projects/alpha/notes/one.md"), self.row("projects/alpha/notes/two.md")])
        api = StubApi([{"status": "error", "error": {"code": "conflict", "message": "already registered elsewhere"}}])
        status, printed = self.apply(register, api)
        self.assertEqual(status, 0)
        self.assertEqual(len(api.requests), 2)
        self.assertIn("1 error", printed)


class FileDryRunTests(InstanceFixture):
    def test_marked_notes_are_planned_with_their_document_ids(self):
        self.register_document("notes/one.md")
        self.note("notes/one.md")
        self.write_approved([self.row("projects/alpha/notes/one.md")])
        report = self.root / "file-report.csv"
        api = StubApi()
        status, printed = self.dry_run(filing, report)
        self.assertEqual(status, 0)
        self.assertIn("1 notes to file", printed)
        self.assertEqual(api.requests, [])
        with open(report, newline="", encoding="utf-8") as stream:
            outcomes = {row["path"]: row for row in csv.DictReader(stream)}
        self.assertEqual(outcomes["projects/alpha/notes/one.md"]["outcome"], "planned")
        self.assertTrue(outcomes["projects/alpha/notes/one.md"]["document_id"])

    def test_unmarked_unregistered_and_already_filed_rows_are_reported_not_planned(self):
        self.connection.execute("INSERT INTO documents VALUES (?,?,?,?,0,?)",
                                (UUIDISH, self.project_id, "notes/two.md", "project_owned_note", "{}"))
        self.connection.execute("INSERT INTO documents VALUES (?,?,?,?,0,?)",
                                (str(uuid4()), self.project_id, "notes/three.md", "project_owned_note",
                                 json.dumps({"upload_id": "u"})))
        self.note("notes/three.md")
        self.note("notes/four.md")
        self.write_approved([self.row("projects/alpha/notes/one.md"),
                             self.row("projects/alpha/notes/two.md"),
                             self.row("projects/alpha/notes/three.md"),
                             self.row("projects/alpha/notes/four.md", filing="no"),
                             self.row("projects/gone/notes/five.md", filing="yes", project_id=str(uuid4()))])
        report = self.root / "file-report.csv"
        status, _ = self.dry_run(filing, report)
        self.assertEqual(status, 0)
        with open(report, newline="", encoding="utf-8") as stream:
            outcomes = {row["path"]: row["outcome"] for row in csv.DictReader(stream)}
        self.assertEqual(outcomes, {"projects/alpha/notes/one.md": "not_registered",
                                    "projects/alpha/notes/two.md": "planned",
                                    "projects/alpha/notes/three.md": "already_filed",
                                    "projects/gone/notes/five.md": "unknown_project"})


class FileApplyTests(InstanceFixture):
    def test_the_apply_uploads_through_the_project_note_route(self):
        self.connection.execute("INSERT INTO documents VALUES (?,?,?,?,0,?)",
                                (UUIDISH, self.project_id, "notes/one.md", "project_owned_note", "{}"))
        self.write_approved([self.row("projects/alpha/notes/one.md")])
        api = StubApi()
        status, _ = self.apply(filing, api)
        self.assertEqual(status, 0)
        (path, body), = api.requests
        self.assertEqual(path, f"/api/project/alpha/notes/{UUIDISH}/upload")
        self.assertEqual(body, {"target_project_id": self.project_id})

    def test_a_conflict_from_a_same_version_submission_reads_as_already_filed(self):
        self.connection.execute("INSERT INTO documents VALUES (?,?,?,?,0,?)",
                                (UUIDISH, self.project_id, "notes/one.md", "project_owned_note", "{}"))
        self.write_approved([self.row("projects/alpha/notes/one.md")])
        api = StubApi([{"status": "error", "error": {"code": "conflict",
                                                     "message": "This version is already submitted"}}])
        status, printed = self.apply(filing, api)
        self.assertEqual(status, 0)
        self.assertIn("1 already_filed", printed)


if __name__ == "__main__":
    unittest.main()
