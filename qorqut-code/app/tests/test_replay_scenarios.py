"""The replay scenarios in the normal app suite: each scenario in the catalogue, run through the real driver.

Each test starts its own seeded installation and runs one scenario through the same driver the harness command uses,
one at a time. A checkout that cannot host a seeded installation skips rather than fails, as the command does. What an
invariant check does with a bad run is proven by the check unit tests in ``test_replay_checks.py``, not here.
"""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from replay import checks, driver, scenarios as catalogue  # noqa: E402


class ReplayCase(unittest.TestCase):
    def run_scenario(self, key):
        """Run one scenario against its own seeded installation, so no earlier scenario's state is in the way."""
        try:
            installation = driver.start()
        except driver.DriverUnavailable as missing:
            raise unittest.SkipTest(str(missing)) from None
        try:
            scenario = next(item for item in catalogue.scenarios(installation.created) if item.key == key)
            return scenario, checks.outcome_for(scenario, driver.run(scenario, installation))
        finally:
            installation.close()

    def test_smoke_lists_the_inbox_and_reads_one_item(self):
        scenario, outcome = self.run_scenario("smoke_inbox")
        self.assertFalse(outcome.failures, outcome.label())
        self.assertTrue(outcome.passed, outcome.label())
        self.assertEqual(len(scenario.steps), 2)

    def test_acknowledge_keeps_the_delivery(self):
        scenario, outcome = self.run_scenario("acknowledge_keeps_open_item")
        self.assertTrue(outcome.passed, outcome.label())


# The replays. Each test asserts the run tripped exactly the reasons its scenario declares; none does today.
REPLAYS = {
    "ten_clause": set(),
    "ten_clause_thread": set(),
    "omitted_followup": set(),
    "wrong_note": set(),
    "two_handlers": set(),
    "lost_provider_receipt": set(),
    "interrupted_first_task_write": set(),
    "global_ask_project_task": set(),
    "stale_assignment": set(),
    "failed_watcher": set(),       # its report step sends no run_id
    "permission_revocation": set(),
    "approved_calendar_overlap": set(),
}


def _replay_test(key, reasons):
    def test(self):
        scenario, outcome = self.run_scenario(key)
        self.assertTrue(outcome.passed, outcome.label())
        self.assertEqual({failure.name for failure in outcome.failures}, reasons, outcome.label())
    test.__name__ = f"test_{key}"
    test.__doc__ = f"{key}: {'fails with ' + ', '.join(sorted(reasons)) if reasons else 'holds'}"
    return test


for _key, _reasons in REPLAYS.items():
    setattr(ReplayCase, f"test_{_key}", _replay_test(_key, _reasons))


if __name__ == "__main__":
    unittest.main()
