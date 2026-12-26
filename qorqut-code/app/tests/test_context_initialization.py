"""Only a completed first setup may expose its publications to shared Context readers."""
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from qorqut.bootstrap.context_repository import provision_context_repository
from qorqut.instance_paths import InstancePaths
from qorqut.service.instance_arguments import instance_arguments
from qorqut_context import Conflict, Context, personal
from qorqut_context.git_store import CONFIG_PATH, CURRENT_CONFIG, LEGACY_VERSION, Git
from qorqut_context.integration.reading import SharedContextReader
from qorqut_context.schema import encode
from qorqut_system import private_files


@contextmanager
def instance():
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory).resolve()
        component = base / "engine"
        component.mkdir()
        paths = InstancePaths(base / "instance", {"context_engine": component})
        paths.operations.mkdir(parents=True)
        with closing(SharedContextReader(paths.context, paths.context_runtime)) as reader:
            yield paths, reader


def contents(paths):
    """Include Git refs, checkout, modes, runtime, drafts and index, even when a side is absent."""
    entries = {}
    for path in paths.operations.rglob("*"):
        digest = sha256(path.read_bytes()).digest() if path.is_file() else None
        entries[path.relative_to(paths.operations)] = (path.lstat().st_mode, digest)
    return entries


class Interrupted(BaseException):
    """Stop without the ordinary exception bookkeeping of an event publication."""


def interrupt(step, number, when):
    owner = Context if step == "_ensure_index" else Git
    original = getattr(owner, step)
    calls = 0

    def cut(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == number and when == "before":
            raise Interrupted
        result = original(*args, **kwargs)
        if calls == number and when == "after":
            raise Interrupted
        return result

    return patch.object(owner, step, cut)


class ContextInitializationTests(unittest.TestCase):
    def retry_and_read(self, paths, reader, *, failure=None):
        before = contents(paths)
        retry = subprocess.run([sys.executable, "-s", "-B", "-m", "qorqut.bootstrap.context_repository",
                                *instance_arguments(paths)], capture_output=True, text=True, timeout=60)
        self.assertEqual(contents(paths), before)
        home = reader.home()
        self.assertEqual(contents(paths), before)
        if failure:
            self.assertEqual((retry.returncode, home["status"]), (1, "unavailable"), retry.stderr)
            message = home["reason"]["message"]
            self.assertEqual(home, {"status": "unavailable", "revision": None,
                                    "reason": {"code": failure, "message": message}})
            self.assertEqual(reader.status(), home)
            phrases = (("preserve the store", "restore from a verified backup", "start again")
                       if failure == "initialization_incomplete" else ("could not be verified", "preserve", "retry"))
            for phrase in phrases:
                self.assertIn(phrase, message.lower())
                self.assertIn(phrase, retry.stderr.lower())
            self.assertFalse(retry.stdout)
        else:
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertIn("already existed", retry.stdout)
        return home

    def check_publication(self, number):
        for step in ("commit", "publish", "checkout", "_ensure_index"):
            for when in ("before", "after"):
                with self.subTest(step=step, when=when), instance() as (paths, reader):
                    with interrupt(step, number, when), self.assertRaises(Interrupted):
                        provision_context_repository(paths)
                    self.retry_and_read(paths, reader, failure="initialization_incomplete")

    def test_interrupted_vocabulary(self):
        self.check_publication(1)

    def test_interrupted_person_event(self):
        self.check_publication(2)

    def test_interrupted_canonical_pointer(self):
        self.check_publication(3)

    def test_failure_between_vocabulary_and_person(self):
        with instance() as (paths, reader):
            with patch.object(personal, "initialize", side_effect=OSError), self.assertRaises(OSError):
                provision_context_repository(paths)
            self.retry_and_read(paths, reader, failure="initialization_incomplete")

    def test_stop_before_or_after_git_init_leaves_an_unpublished_directory(self):
        for when, code in (("before", "repository_empty"), ("after", "no_published_revision")):
            with self.subTest(when=when), instance() as (paths, reader):
                with interrupt("run", 1, when), self.assertRaises(Interrupted):
                    provision_context_repository(paths)
                home = self.retry_and_read(paths, reader)
                self.assertEqual((home["status"], home["reason"]["code"]), ("not_initialized", code))

    def test_tracking_failure_cannot_publish(self):
        with instance() as (paths, reader):
            with patch.object(private_files, "create_entry", side_effect=OSError), self.assertRaises(OSError):
                provision_context_repository(paths)
            self.assertFalse(Git(paths.context).run("show-ref", check=False))
            home = self.retry_and_read(paths, reader)
            self.assertEqual(home["reason"]["code"], "no_published_revision")

    def test_completed_setup_retains_person_history_and_runtime_binding(self):
        with instance() as (paths, reader):
            self.assertEqual(reader.home()["status"], "not_initialized")
            self.assertFalse(paths.context.exists())
            result = provision_context_repository(paths)
            self.assertTrue(result.created)
            context = Context(paths.context, paths.context_runtime)
            vocabulary, person, pointer = context.git.run("rev-list", "--reverse", "HEAD").decode().splitlines()
            home = self.retry_and_read(paths, reader)
            self.assertEqual(result.revision, pointer)
            self.assertEqual(home["revision"], pointer)
            self.assertEqual(context.index.revision(), pointer)
            self.assertTrue(reader.home(revision=vocabulary)["empty"])
            event = reader.home(revision=person)
            self.assertIsNone(event["personal_context"])
            self.assertEqual(event["nodes"][0]["ref"], home["personal_context"]["ref"])
            self.assertEqual(home["personal_context"]["attributes"], {"basic_entity_type": ["person"]})
            other = paths.operations / "other"
            with closing(SharedContextReader(paths.context, other)) as wrong:
                self.assertEqual(wrong.home()["reason"]["code"], "runtime_binding_mismatch")
            with self.assertRaises(Conflict):
                Context(paths.context, other).pending()
            self.assertFalse(other.exists())

    def test_intentional_profile_free_setup(self):
        with instance() as (paths, reader):
            context = Context.initialize(paths.context, paths.context_runtime, personal_context=False)
            home = self.retry_and_read(paths, reader)
            self.assertEqual(home["revision"], context.git.head())
            self.assertTrue(home["empty"])
            self.assertIsNone(home["personal_context"])

    def test_unmarked_legacy_graph_without_runtime(self):
        with instance() as (paths, reader):
            paths.context.mkdir()
            git = Git(paths.context)
            git.run("init", "-b", "main")
            files = {CONFIG_PATH: encode(dict(CURRENT_CONFIG, format_version=LEGACY_VERSION)),
                     "graph/catalogs/nodes.json": encode({"basic_entity_type": []}),
                     "graph/catalogs/edges.json": encode({})}
            revision = git.commit(files, paths.operations, None, "Legacy vocabulary")
            git.publish(revision, None)
            git.checkout(None, revision)
            home = self.retry_and_read(paths, reader)
            self.assertEqual(home["revision"], revision)
            self.assertIsNone(home["personal_context"])
            self.assertFalse(paths.context_runtime.exists())

    def test_unmarked_empty_and_foreign_directories(self):
        with instance() as (paths, reader):
            paths.context.mkdir()
            self.assertEqual(self.retry_and_read(paths, reader)["reason"]["code"], "repository_empty")
            (paths.context / "unrelated").write_bytes(b"keep")
            self.assertEqual(self.retry_and_read(paths, reader)["reason"]["code"], "not_a_context_repository")
            self.assertFalse(paths.context_runtime.exists())

    def test_non_file_marker_is_unverifiable(self):
        with instance() as (paths, reader):
            Context.initialize(paths.context, paths.context_runtime)
            (paths.context / ".git" / "qorqut-context" / "initializing").mkdir()
            self.retry_and_read(paths, reader, failure="operation_unavailable")

    def test_marker_inspection_error_is_retryable_on_the_same_reader(self):
        with instance() as (paths, reader):
            Context.initialize(paths.context, paths.context_runtime)
            home = reader.home()
            before = contents(paths)
            lstat = Path.lstat

            def deny_marker(path):
                if path.name == "initializing":
                    raise PermissionError("inspection refused")
                return lstat(path)

            with patch.object(Path, "lstat", deny_marker):
                with self.assertRaisesRegex(Conflict, "could not be verified"):
                    provision_context_repository(paths)
                self.assertEqual(reader.home()["reason"]["code"], "operation_unavailable")
            self.assertEqual(contents(paths), before)
            self.assertEqual(self.retry_and_read(paths, reader), home)

    def test_interrupted_later_refresh_keeps_old_and_new_revisions_readable(self):
        for step in ("checkout", "_ensure_index"):
            with self.subTest(step=step), instance() as (paths, reader):
                context = Context.initialize(paths.context, paths.context_runtime)
                old = reader.home()
                event = context.begin("add", "foundation/later.txt", content=b"Later input", submitted_by="fixture",
                                      metadata={"kind": "note", "title": "Later", "origin": "fixture"})
                context.stage_handoff_note(event.event_id, "")
                with interrupt(step, 1, "before"), self.assertRaises(Interrupted):
                    context.publish(event.event_id)
                new = self.retry_and_read(paths, reader)
                self.assertNotEqual(old["revision"], context.git.head())
                self.assertEqual(new["revision"], context.git.head())
                self.assertEqual(new["totals"]["events"], old["totals"]["events"] + 1)
                self.assertEqual(reader.home(revision=old["revision"]), old)
                self.assertEqual(new["personal_context"], old["personal_context"])
