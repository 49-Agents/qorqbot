"""A published search owns its scratch index until SQLite has finished with it."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from qorqut_context import Context, ContextError, Pipeline, SQLiteIndex, graph_edits
from qorqut_context.integration.reading import SharedContextReader
from qorqut_operations.contracts import DomainError

READER_LOG = "qorqut_context.integration.reading.reader"


class SearchLifetimeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.context = Context.initialize(root / "repository", root / "runtime", personal_context=False)
        self.reader = SharedContextReader(self.context.root, self.context.runtime)
        self.addCleanup(self.reader.close)
        self.alpha = self.publish("Alpha")

    def publish(self, phase):
        operations = []
        for key in ("node1", "node2", "other"):
            attributes = {"basic_entity_type": ["project"], "phase": [phase if key != "other" else "excluded"]}
            record = {"id": key, "summary": f"{phase} {key}", "attributes": attributes}
            operations.append({"op": "put_node", "record": record, "explanation": "Update project",
                               "citations": ["self"], "support_after": ["self"]})
        plan = {"format": graph_edits.FORMAT, "expected_revision": self.context.git.head(),
                "rationale": "Publish projects", "operations": operations}
        receipt = Pipeline(self.context).submit_edit(plan, submitted_by="test", event_id=phase.lower())
        return receipt["published_commit"]

    def find(self, phase, **options):
        return self.reader.find(phase, kind="node", attributes={"phase": [phase]}, **options)

    def assert_page(self, page, revision, phase, *keys):
        self.assertEqual((page["status"], page["revision"], page["match"]), ("ready", revision, "all_words"))
        self.assertEqual([(item["summary"], item["attributes"]["phase"]) for item in page["items"]],
                         [(f"{phase} {key}", [phase]) for key in keys])

    @contextmanager
    def paused_searches(self, count, *, error=None):
        """Stop only the worker searches between index acquisition and opening their SQLite connections."""
        matched = SQLiteIndex.matched
        ready = threading.Barrier(count + 1, timeout=30)
        releases = [threading.Event() for _ in range(count)]
        paths = [None] * count
        worker = threading.local()

        def pause(index, revision, *args, **kwargs):
            if hasattr(worker, "slot"):
                paths[worker.slot] = index.path
                ready.wait()
                if not releases[worker.slot].wait(30):
                    raise TimeoutError("Search did not resume")
                if error is not None:
                    raise error
            return matched(index, revision, *args, **kwargs)

        def search(slot):
            worker.slot = slot
            return self.find("Alpha", limit=1)

        def resume(slot):
            releases[slot].set()
            page = searches[slot].result(timeout=30)
            self.assert_page(page, self.alpha, "Alpha", "node1")
            self.assertTrue(page["page"]["has_more"])
            return page["page"]["next_cursor"]

        with patch.object(SQLiteIndex, "matched", pause), ThreadPoolExecutor(max_workers=count) as pool:
            searches = [pool.submit(search, slot) for slot in range(count)]
            try:
                ready.wait()
                self.assertEqual(len(set(paths)), 1)
                self.assertGreater(paths[0].stat().st_size, 0)
                yield paths[0], resume
            finally:
                for release in releases:
                    release.set()

    def publish_and_search_newer_revisions(self):
        revisions = set()
        for phase in ("Bravo", "Cedar"):
            revision = self.publish(phase)
            revisions.add(revision)
            self.assertEqual(self.context.index.revision(), revision)
            self.assert_page(self.find(phase), revision, phase, "node1", "node2")
        return revisions

    def test_eviction_waits_for_both_searches_and_the_cursor_still_pins_alpha(self):
        with self.paused_searches(2) as (path, resume):
            original = path.stat()
            newer = self.publish_and_search_newer_revisions()
            cursor = resume(0)
            self.assertTrue(os.path.samestat(original, path.stat()))
            self.assertEqual(resume(1), cursor)
        self.assertEqual({p.stem for p in path.parent.iterdir()}, newer)
        self.assertEqual(self.find("Alpha")["items"], [])
        rest = self.find("Alpha", cursor=cursor)
        self.assert_page(rest, self.alpha, "Alpha", "node2")
        self.assertFalse(rest["page"]["has_more"])
        self.reader.close()
        self.assertFalse(path.parent.exists())

    def test_a_new_search_of_an_evicted_but_active_revision_reuses_the_database(self):
        with self.paused_searches(1) as (path, resume):
            original = path.stat()
            self.publish_and_search_newer_revisions()
            self.assertTrue(path.is_file())
            with patch.object(SQLiteIndex, "rebuild", side_effect=AssertionError("Replaced the active index")):
                self.assert_page(self.find("Alpha", revision=self.alpha), self.alpha, "Alpha", "node1", "node2")
            self.assertTrue(os.path.samestat(original, path.stat()))
            resume(0)
        files = list(path.parent.iterdir())
        self.assertEqual(len(files), 2)
        self.assertTrue(all(p.stat().st_size > 0 for p in files))

    def assert_closed(self):
        self.assertEqual(self.find("Alpha"), {
            "status": "unavailable", "revision": None,
            "reason": {"code": "reader_closed", "message": "The Context reader is closed"},
        })
        self.assertEqual(self.reader.status(), {"status": "ready", "revision": self.alpha, "reason": None})

    def test_close_denies_new_searches_and_removes_scratch_after_the_last_search(self):
        self.assertEqual(self.reader.status(), {"status": "ready", "revision": self.alpha, "reason": None})
        with self.paused_searches(2) as (path, resume):
            self.reader.close()
            self.reader.close()
            self.assert_closed()
            resume(0)
            self.reader.close()
            self.assertTrue(path.is_file())
            resume(1)
        self.assertFalse(path.parent.exists())
        self.assert_closed()

    def test_close_between_graph_lookup_and_search_admission_denies_the_query(self):
        lookup = self.reader._graph

        def close_after_lookup(*args):
            graph = lookup(*args)
            self.reader.close()
            return graph

        with patch.object(self.reader, "_graph", close_after_lookup), patch.object(SQLiteIndex, "matched") as match:
            self.assert_closed()
            match.assert_not_called()

    def test_matching_failures_release_the_index_and_preserve_the_diagnostic(self):
        for error in (ContextError("stale"), OSError("read failed")):
            with patch.object(SQLiteIndex, "matched", side_effect=error), self.assertRaises(DomainError) as caught:
                self.find("Alpha")
            self.assertIs(caught.exception.__cause__, error)
            self.assertEqual((caught.exception.code, caught.exception.retryable), ("operation_unavailable", True))

        diagnostic = sqlite3.OperationalError("unrelated database failure")
        with self.paused_searches(1, error=diagnostic) as (path, resume):
            self.reader.close()
            with self.assertRaises(sqlite3.OperationalError) as caught:
                resume(0)
        self.assertIs(caught.exception, diagnostic)
        self.assertFalse(path.parent.exists())

    def check_transient_lock(self, error=None):
        with self.paused_searches(1, error=error) as (path, resume):
            newer = self.publish_and_search_newer_revisions()
            with patch.object(Path, "unlink", side_effect=PermissionError("locked")), self.assertLogs(READER_LOG):
                if error is None:
                    resume(0)
                else:
                    with self.assertRaises(type(error)) as caught:
                        resume(0)
                    self.assertIs(caught.exception, error)
            self.assertTrue(path.is_file())
        self.assert_page(self.find("Cedar"), self.context.git.head(), "Cedar", "node1", "node2")
        self.assertEqual({p.stem for p in path.parent.iterdir()}, newer)

    def test_a_transient_lock_preserves_the_result_and_removal_is_retried(self):
        self.check_transient_lock()

    def test_a_transient_lock_preserves_the_match_error_and_removal_is_retried(self):
        self.check_transient_lock(sqlite3.OperationalError("original match failure"))

    def test_a_persistent_lock_is_reported_and_a_later_close_retries_cleanup(self):
        with self.paused_searches(1) as (path, resume):
            self.publish_and_search_newer_revisions()
            with patch.object(Path, "unlink", side_effect=PermissionError("locked")), self.assertLogs(READER_LOG):
                resume(0)
                self.assert_page(self.find("Cedar"), self.context.git.head(), "Cedar", "node1", "node2")
            with patch.object(shutil, "rmtree", side_effect=PermissionError("locked")), self.assertLogs(READER_LOG):
                self.assertIsNone(self.reader.close())
            self.assertTrue(path.is_file())
            self.assertEqual(self.find("Cedar")["reason"]["code"], "reader_closed")
        self.reader.close()
        self.assertFalse(path.parent.exists())
