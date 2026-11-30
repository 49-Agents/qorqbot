"""The activity hook's lock and the system layer's lock shut each other out on the same file.

The hook locks the file the server reads, so whichever side holds it the other must be kept out. On Linux and Mac the
hook takes the lock with ``fcntl.flock`` of its own, because its prepared copy runs without the installed package; on
Windows it takes the layer's own lock, which is the same lock the server takes. Both directions are checked here, on
every system.
"""
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from qorqut.bootstrap import activity_hook
from qorqut_system import locks


class ActivityHookLock(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.activity = self.root / "activity.json"

    def test_the_layer_holding_the_lock_keeps_the_hook_out_until_it_lets_go(self):
        entered = threading.Event()

        def hold():
            with activity_hook.activity_lock(self.activity):
                entered.set()

        with locks.lock(self.root, "activity.lock"):
            holder = threading.Thread(target=hold, daemon=True)
            holder.start()
            self.assertFalse(entered.wait(0.5), "the hook took a lock the layer holds")
        self.assertTrue(entered.wait(10), "the hook never took the lock the layer let go")

    def test_the_hook_holding_the_lock_keeps_the_layer_out(self):
        with activity_hook.activity_lock(self.activity):
            with self.assertRaises(BlockingIOError):
                with locks.lock(self.root, "activity.lock", wait=False):
                    pass


if __name__ == "__main__":
    unittest.main()