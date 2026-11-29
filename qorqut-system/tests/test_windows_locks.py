"""Locks on Windows, held against a second process.

Windows locks a byte range of a file, and its lock call gives up after a short wait of its own. These tests state what
the layer must do: one holder at a time across processes, shared holders side by side, a failure at once when the caller
asks for it, a wait that lasts as long as the caller needs, and a lock that ends with its handle.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

from qorqut_system import locks

import windows_helpers as helpers

HOLDER = """
import sys, time
from qorqut_system import locks
exclusive = sys.argv[1] == "exclusive"
wait = sys.argv[2] == "wait"
folder, hold = sys.argv[3], float(sys.argv[4])
handle = locks.open_lock(folder, "lock")
try:
    try:
        handle.acquire(exclusive=exclusive, wait=wait)
    except BlockingIOError:
        print("refused", flush=True)
    else:
        print("taken", flush=True)
        time.sleep(hold)
        handle.release()
        print("released", flush=True)
finally:
    handle.close()
"""


@unittest.skipUnless(helpers.WINDOWS, "Windows locks a file in a way the Unix tests cannot show")
class LocksAcrossProcesses(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="qorqut-locks-"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.held = locks.open_lock(self.folder, "lock")
        self.addCleanup(self.held.close)

    def hold_here(self, *, exclusive=True):
        self.held.acquire(exclusive=exclusive, wait=False)

    def answer(self, *, exclusive=True, wait=False, hold=0.0):
        """What a second process finds: ``taken`` or ``refused``, and how long it took to say so."""
        process = helpers.child(HOLDER, "exclusive" if exclusive else "shared", "wait" if wait else "now",
                                self.folder, hold)
        self.addCleanup(helpers.close_child, process)
        started = time.monotonic()
        line = process.stdout.readline().strip()
        elapsed = time.monotonic() - started
        if not line:
            _out, err = process.communicate(timeout=10)
            self.fail(f"the second process said nothing: {err.strip()}")
        return line, elapsed, process

    def test_an_exclusive_lock_holds_off_another_process_at_once(self):
        self.hold_here()
        line, elapsed, _process = self.answer()
        self.assertEqual(line, "refused")
        self.assertLess(elapsed, 3.0, "a caller that does not wait must not be made to")

    def test_a_shared_lock_holds_off_an_exclusive_holder(self):
        self.hold_here(exclusive=False)
        line, _elapsed, _process = self.answer()
        self.assertEqual(line, "refused")

    def test_an_exclusive_lock_holds_off_a_shared_holder(self):
        self.hold_here()
        line, _elapsed, _process = self.answer(exclusive=False)
        self.assertEqual(line, "refused")

    def test_shared_holders_stand_side_by_side(self):
        self.hold_here(exclusive=False)
        line, _elapsed, process = self.answer(exclusive=False, hold=0.5)
        self.assertEqual(line, "taken")
        helpers.wait_for_line(process, "released", timeout=30)

    def test_a_waiting_holder_gets_the_lock_when_it_is_let_go(self):
        self.hold_here()
        process = helpers.child(HOLDER, "exclusive", "wait", self.folder, 0.0)
        self.addCleanup(helpers.close_child, process)
        time.sleep(1.0)
        self.held.release()
        helpers.wait_for_line(process, "taken", timeout=30)

    def test_a_waiting_holder_outlasts_the_short_wait_of_the_system_call(self):
        self.hold_here()
        process = helpers.child(HOLDER, "exclusive", "wait", self.folder, 0.0)
        self.addCleanup(helpers.close_child, process)
        time.sleep(12.0)
        self.held.release()
        helpers.wait_for_line(process, "taken", timeout=30)

    def test_closing_the_handle_lets_another_process_in(self):
        self.hold_here()
        self.held.close()
        line, _elapsed, process = self.answer(hold=0.2)
        self.assertEqual(line, "taken")
        process.wait(timeout=30)

    def test_a_lock_ends_with_the_process_that_holds_it(self):
        process = helpers.child(HOLDER, "exclusive", "now", self.folder, 60.0)
        self.addCleanup(helpers.close_child, process)
        helpers.wait_for_line(process, "taken", timeout=30)
        line, _elapsed, other = self.answer()
        self.assertEqual(line, "refused")
        process.kill()
        process.wait(timeout=30)
        deadline = time.monotonic() + 10.0
        while True:
            line, _elapsed, _other = self.answer()
            if line == "taken" or time.monotonic() > deadline:
                break
            time.sleep(0.1)
        self.assertEqual(line, "taken", "the lock outlived the process whose handle held it")


@unittest.skipUnless(helpers.WINDOWS, "Windows locks a file in a way the Unix tests cannot show")
class LocksOnAnOpenedFile(unittest.TestCase):
    """The form the call sites use on a lock file they opened themselves."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="qorqut-locks-"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.path = self.folder / "lock"

    def test_a_lock_on_a_file_the_caller_opened_holds_off_a_second_process(self):
        with self.path.open("a") as stream:
            locks.acquire(stream)
            try:
                process = helpers.child(HOLDER, "exclusive", "now", self.folder, 0.0)
                self.addCleanup(helpers.close_child, process)
                self.assertEqual(process.stdout.readline().strip(), "refused")
            finally:
                locks.release(stream)

    def test_the_lock_ends_when_the_callers_block_ends(self):
        with self.path.open("a") as stream:
            with locks.held(stream):
                pass
            process = helpers.child(HOLDER, "exclusive", "now", self.folder, 0.2)
            self.addCleanup(helpers.close_child, process)
            self.assertEqual(process.stdout.readline().strip(), "taken")
            process.wait(timeout=30)


if __name__ == "__main__":
    unittest.main()