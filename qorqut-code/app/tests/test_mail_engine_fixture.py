"""``mail_engine_fixture``: each situation it makes is really there, and its cleanup ends every engine. Nothing here starts a
recovery; the one test with a ``MailEngine`` uses only its ordinary first start."""
import os
import signal
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))

import mail_engine_fixture as fixture  # noqa: E402
from mail_engine_fixture import LOCK_FILE, Scene, until  # noqa: E402

from qorqut.mail_engine import files, owner  # noqa: E402
from qorqut.mail_engine.client import ENDPOINT_FILE  # noqa: E402


class Engines(unittest.TestCase):
    def setUp(self):
        self.scene = Scene(self)

    def test_the_lock_code_is_the_real_one_unchanged(self):
        copy = self.scene.root / "stub" / "engine_email" / "instance_lock.py"
        self.assertEqual(copy.read_bytes(), Path(fixture.real_lock.__file__).read_bytes())
        self.assertNotEqual(str(copy), fixture.real_lock.__file__)

    def test_a_direct_engine_answers_holds_the_lock_and_wrote_its_own_record(self):
        left = self.scene.engine()
        self.assertTrue(self.scene.answers(left.url))
        self.assertEqual(left.record["pid"], left.process.pid)
        self.assertFalse(self.scene.lock_free())
        with self.assertRaises(OSError):                              # a second holder is refused
            fixture.real_lock.acquire(self.scene.directory / LOCK_FILE)
        self.assertEqual(self.scene.starts(), 1)

    def test_an_engine_behind_a_launcher_has_another_pid_and_outlives_the_launcher(self):
        left = self.scene.engine(launcher=True)
        self.assertNotEqual(left.record["pid"], left.process.pid)
        left.process.kill()
        left.process.wait()
        self.assertTrue(self.scene.answers(left.url))
        self.assertFalse(self.scene.lock_free())

    def test_an_engine_outlives_its_killed_service(self):
        service = self.scene.service()
        url = self.scene.endpoint()["url"]
        service.kill()
        self.assertEqual(service.wait(), -signal.SIGKILL if os.name == "posix" else 1)
        self.assertTrue(self.scene.answers(url))
        self.assertTrue(self.scene.engines_alive())
        self.assertFalse(self.scene.lock_free())

    def test_the_unrelated_child_runs_and_touches_nothing_here(self):
        other = self.scene.unrelated()
        self.assertEqual(other.args[-2:], ["-m", "engine_email"])
        self.assertIsNone(until(lambda: other.poll() is not None, 1))
        self.assertEqual((self.scene.starts(), self.scene.engines_alive()), (0, False))

    def test_a_stubborn_engine_ignores_the_signal_and_an_ordinary_one_does_not(self):
        ordinary = self.scene.engine("one")
        ordinary.process.terminate()
        self.assertIsNotNone(until(lambda: ordinary.process.poll() is not None, 5))
        self.scene.set("stubborn")
        stubborn = self.scene.engine("two")
        stubborn.process.terminate()
        self.assertIsNone(until(lambda: stubborn.process.poll() is not None, 1))
        self.assertTrue(self.scene.answers(stubborn.url))


class Situations(unittest.TestCase):
    def setUp(self):
        self.scene = Scene(self)
        self.left = self.scene.engine()

    def kind(self):
        return owner.read_owner(self.scene.directory, self.scene.instance)[0]

    def test_a_replaced_lock_is_another_file_while_the_engine_still_holds_the_first(self):
        lock = self.scene.directory / LOCK_FILE
        before = lock.stat().st_ino
        self.scene.replace_lock()
        self.assertNotEqual(lock.stat().st_ino, before)
        self.assertEqual((self.scene.root / "first.lock").stat().st_ino, before)
        self.assertTrue(self.scene.lock_free())
        self.assertTrue(self.scene.engines_alive())
        with self.assertRaises(OSError):
            fixture.real_lock.acquire(self.scene.root / "first.lock")

    def test_a_removed_lock_is_gone_and_a_made_one_is_free(self):
        self.scene.remove_lock()
        self.assertFalse((self.scene.directory / LOCK_FILE).exists())
        self.scene.make_lock()
        self.assertTrue(self.scene.lock_free())

    def test_damaged_foreign_changed_and_missing_records_read_as_what_they_are(self):
        self.assertEqual(self.kind(), owner.VALID)
        self.scene.change_record(birth="another")
        self.assertEqual((self.kind(), self.scene.record()["birth"]), (owner.VALID, "another"))
        self.scene.change_record(instance="/somewhere/else")
        self.assertEqual(self.kind(), owner.FOREIGN)
        self.scene.damage_record()
        self.assertEqual(self.kind(), owner.DAMAGED)
        owner.remove_owner(self.scene.directory)
        self.assertEqual(self.kind(), owner.ABSENT)

    def test_a_snapshot_names_what_changed_by_content_and_never_shows_it(self):
        before = self.scene.snapshot()
        self.assertEqual(sorted(before), sorted([owner.OWNER_FILE, owner.LAUNCH_FILE, ENDPOINT_FILE]))
        path = self.scene.directory / owner.OWNER_FILE
        path.write_bytes(before[owner.OWNER_FILE])                    # the same content at a later time
        self.assertEqual(self.scene.changed(before), [])
        files.write_private(self.scene.directory, ENDPOINT_FILE, b"other")
        files.write_private(self.scene.directory, owner.STOP_FILE, b"new")
        path.unlink()
        self.assertEqual(self.scene.changed(before), sorted([ENDPOINT_FILE, owner.OWNER_FILE, owner.STOP_FILE]))


class Cleanup(unittest.TestCase):
    """What ``close`` leaves, also after a test that failed."""

    def closed(self, make):
        """Run ``make`` in a test that then fails, and return its scene after the cleanup and its one failure."""
        seen = []

        class Failing(unittest.TestCase):
            def runTest(case):
                seen.append(Scene(case))
                make(seen[0])
                case.fail("on purpose")
        result = unittest.TestResult()
        Failing().run(result)
        self.assertEqual((len(result.failures), [text for _case, text in result.errors]), (1, []))
        self.assertIn("on purpose", result.failures[0][1])
        return seen[0]

    def test_an_engine_behind_a_killed_launcher_or_service_or_with_a_replaced_lock_is_ended_after_a_failure(self):
        def launcher(scene):
            left = scene.engine(launcher=True)
            left.process.kill()
            left.process.wait()
            urls.append(left.url)

        def service(scene):
            child = scene.service()
            urls.append(scene.endpoint()["url"])
            child.kill()
            child.wait()

        def replaced(scene):
            urls.append(scene.engine().url)
            scene.replace_lock()

        for make in (launcher, service, replaced):
            with self.subTest(make.__name__):
                urls = []
                scene = self.closed(make)
                self.assertFalse(scene.answers(urls[0]))
                self.assertFalse(scene.root.exists())
                self.assertEqual([child for child in scene.children if child.poll() is None], [])

    def test_an_engine_that_is_still_there_afterwards_is_an_error(self):
        scene = Scene(mock.Mock())
        with mock.patch.object(scene, "engines_alive", return_value=True), self.assertRaises(AssertionError):
            scene.close(seconds=0.2)
        self.assertFalse(scene.root.exists())


if __name__ == "__main__":
    unittest.main()
