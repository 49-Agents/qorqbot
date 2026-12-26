"""The agentic inbox pass reports a busy authoring lock as a run, not as one line per pass.

The pass asks for the authoring lock without waiting, so every instant another authoring write holds it is one skipped
pass and the pass runs every few seconds. ``SkipLog`` keeps the first line of a run, counts the repeats, summarises
every ten minutes and names a run that never gets the lock as a stall; a scan that runs ends the run. Any other failure
of the reconcile is still reported once per failure.
"""

from types import SimpleNamespace
import unittest

from qorqut import agentic
from qorqut.agentic import inbox as inbox_module
from qorqut.agentic.inbox import AgenticInboxBridge, SkipLog, _reported


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class SkipLogTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.log = SkipLog(clock=self.clock)

    def skip(self, times=1):
        for _ in range(times):
            self.log.skipped("lock_timeout", "AgenticError")

    def test_the_first_skip_of_a_run_is_logged(self):
        with self.assertLogs(inbox_module.LOG, level="WARNING") as logs:
            self.skip()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("Agentic inbox reconcile failed: lock_timeout (AgenticError)", logs.output[0])

    def test_repeats_are_counted_and_not_logged(self):
        with self.assertLogs(inbox_module.LOG, level="WARNING"):
            self.skip()
        with self.assertNoLogs(inbox_module.LOG, level="WARNING"):
            self.skip(6)
            self.clock.now += 30.0
            self.skip(6)

    def test_a_summary_every_ten_minutes_states_the_count_and_the_longest_run(self):
        with self.assertLogs(inbox_module.LOG, level="WARNING"):
            self.skip()                  # the first skip of the run
        with self.assertNoLogs(inbox_module.LOG, level="WARNING"):
            self.clock.now += 1.0
            self.skip(5)                 # counted, not logged
        self.clock.now += 600.0          # ten minutes after the first skip, the run still going
        with self.assertLogs(inbox_module.LOG, level="WARNING") as logs:
            self.skip()
        summary = [line for line in logs.output if "Agentic inbox reconcile skipped:" in line]
        self.assertEqual(len(summary), 1, logs.output)
        self.assertIn("7 passes", summary[0])
        self.assertIn("longest run 7 passes", summary[0])
        self.assertIn("10 min", summary[0])

    def test_a_summary_after_a_run_ended_counts_only_the_new_skips(self):
        with self.assertLogs(inbox_module.LOG, level="WARNING"):
            self.skip(4)
        self.log.passed()
        self.clock.now += 601.0
        with self.assertLogs(inbox_module.LOG, level="WARNING") as logs:
            self.skip()                  # a new run: its first line and the overdue summary
        summary = [line for line in logs.output if "Agentic inbox reconcile skipped:" in line]
        self.assertEqual(len(summary), 1, logs.output)
        self.assertIn("5 passes", summary[0])
        self.assertIn("longest run 4 passes", summary[0])

    def test_a_run_past_the_stall_bound_is_named_once(self):
        with self.assertLogs(inbox_module.LOG, level="WARNING"):
            self.skip()
        self.clock.now += 30.0
        with self.assertNoLogs(inbox_module.LOG, level="WARNING"):
            self.skip()
        self.clock.now += 31.0     # 61 s of consecutive skips
        with self.assertLogs(inbox_module.LOG, level="WARNING") as logs:
            self.skip()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("stalled", logs.output[0])
        self.assertIn("authoring lock stayed busy", logs.output[0])
        self.clock.now += 120.0
        with self.assertNoLogs(inbox_module.LOG, level="WARNING"):
            self.skip()            # the stall of this run is already named

    def test_a_scan_that_ran_ends_the_run(self):
        with self.assertLogs(inbox_module.LOG, level="WARNING"):
            self.skip(3)
        self.log.passed()
        with self.assertLogs(inbox_module.LOG, level="WARNING") as logs:
            self.skip()            # a new run: its first skip is a line again
        self.assertEqual(len(logs.output), 1)
        self.assertIn("lock_timeout", logs.output[0])


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.bridge = AgenticInboxBridge(SimpleNamespace())

    def test_a_busy_lock_is_throttled_and_a_other_failure_is_not(self):
        busy = type("AgenticError", (Exception,), {"code": "lock_timeout"})("busy")
        other = type("StoreError", (Exception,), {"code": "state_mismatch"})("mismatch")
        with self.assertLogs(inbox_module.LOG, level="WARNING") as logs:
            _reported(self.bridge, busy)
            _reported(self.bridge, busy)
        self.assertEqual(len(logs.output), 1)
        with self.assertLogs(inbox_module.LOG, level="WARNING") as logs:
            _reported(self.bridge, other)
            _reported(self.bridge, other)
        self.assertEqual(len(logs.output), 2)
        self.assertIn("state_mismatch", logs.output[0])
        self.assertEqual(self.bridge.last_callback_failure["code"], "state_mismatch")


if __name__ == "__main__":
    unittest.main()
