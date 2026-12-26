"""Offline executable specification, not tests of deployed Qorqbot.

Run directly with Python 3.12. No application imports or network I/O.
Replace the in-memory transitions with application entry points when they exist.
"""

import unittest
from dataclasses import dataclass


class Hold(Exception):
    pass


@dataclass(frozen=True)
class Grant:
    scope: str
    revision: int
    manifest: tuple
    effect: str


class ReferenceContract:
    """Atomic transitions here model required transactional production boundaries."""

    def __init__(self):
        self.submissions = {}
        self.inbox = set()
        self.clauses = {}
        self.fences = {}
        self.work = {}
        self.authority = {}
        self.effects = {}
        self.required = {}

    def submit(self, key, payload, deliver):
        if key in self.submissions and self.submissions[key] != payload:
            raise Hold("idempotency conflict")
        self.submissions.setdefault(key, payload)
        if deliver:
            self.inbox.add(key)
        return key

    def claim(self, submission):
        generation = self.fences.get(submission, 0) + 1
        self.fences[submission] = generation
        return generation

    def resolve(self, submission, generation, clauses, action_held):
        if self.fences.get(submission) != generation:
            raise Hold("stale claim")
        resolution = (tuple(clauses), action_held)
        if self.clauses.setdefault(submission, resolution) != resolution:
            raise Hold("resolution changed on replay")

    def follow_up(self, submission, generation, clause):
        if self.fences.get(submission) != generation:
            raise Hold("stale claim")
        if clause not in self.clauses[submission][0]:
            raise Hold("unresolved clause")
        return self.work.setdefault((submission, clause), f"task:{submission}:{clause}")

    def stop(self, scope):
        self.authority[scope] = self.authority.get(scope, 0) + 1

    def admit(self, grant, manifest, effect, *, submission, generation, compatible=True):
        if (not compatible or self.fences.get(submission) != generation
                or submission not in self.clauses or self.clauses[submission][1]
                or self.authority.get(grant.scope, 0) != grant.revision
                or grant.manifest != manifest or grant.effect != effect):
            raise Hold("no matching current authority")
        if effect in self.effects:
            return False
        self.effects[effect] = "in_flight"
        return True

    def missing_receipt(self, effect):
        self.effects[effect] = "unknown"

    def readback(self, effect, verified):
        if verified:
            self.effects[effect] = "succeeded"

    def terminal(self, required, waive=(), *, owner=False):
        if waive and not owner:
            raise Hold("waiver requires owner")
        if any(not self.required.get(item) and item not in waive for item in required):
            raise Hold("required outcome unresolved")


class ContractScenarios(unittest.TestCase):
    def setUp(self):
        self.c = ReferenceContract()
        self.manifest = ("mail", "recipient@example.invalid", "artifact-v1")
        self.grant = Grant("task/send", 0, self.manifest, "effect-1")

    def prepare(self, *, held=False):
        self.c.submit("submission", ("selection", "owner note"), True)
        gen = self.c.claim("submission")
        self.c.resolve("submission", gen, ("screenshots",), held)
        return gen

    def admit(self, gen, manifest=None, effect="effect-1", compatible=True):
        return self.c.admit(self.grant, manifest or self.manifest, effect,
                            submission="submission", generation=gen,
                            compatible=compatible)

    def test_no_recipient_then_replay_same_input(self):
        self.c.submit("s", ("one owner submission",), False)
        self.assertEqual(self.c.inbox, set())
        self.c.submit("s", ("one owner submission",), True)
        self.c.submit("s", ("one owner submission",), True)
        self.assertEqual(self.c.inbox, {"s"})
        with self.assertRaises(Hold):
            self.c.submit("s", ("changed under same key",), True)

    def test_retry_after_followup_commit_and_stale_worker(self):
        gen = self.prepare()
        task = self.c.follow_up("submission", gen, "screenshots")
        new = self.c.claim("submission")
        self.assertEqual(self.c.follow_up("submission", new, "screenshots"), task)
        self.assertEqual(len(self.c.work), 1)
        with self.assertRaises(Hold):
            self.c.follow_up("submission", gen, "screenshots")

    def test_conflicting_card_holds_only_its_action(self):
        gen = self.prepare(held=True)
        with self.assertRaises(Hold):
            self.admit(gen)
        self.assertTrue(self.c.follow_up("submission", gen, "screenshots"))
        self.assertEqual(self.c.effects, {})

    def test_stop_before_admission_even_if_grant_delivered_late(self):
        gen = self.prepare()
        self.c.stop("task/send")
        with self.assertRaises(Hold):
            self.admit(gen)
        self.assertEqual(self.c.effects, {})

    def test_stop_after_admission_does_not_claim_cancellation(self):
        gen = self.prepare()
        self.assertTrue(self.admit(gen))
        self.c.stop("task/send")
        self.assertEqual(self.c.effects["effect-1"], "in_flight")
        with self.assertRaises(Hold):
            self.admit(gen)

    def test_unknown_receipt_is_not_new_authority(self):
        gen = self.prepare()
        self.assertTrue(self.admit(gen))
        self.c.missing_receipt("effect-1")
        self.c.readback("effect-1", False)
        self.assertFalse(self.admit(gen))
        self.assertEqual(self.c.effects["effect-1"], "unknown")
        with self.assertRaises(Hold):
            self.admit(gen, effect="effect-2")
        self.c.readback("effect-1", True)
        self.assertEqual(self.c.effects["effect-1"], "succeeded")

    def test_changed_artifact_and_incompatible_worker_hold(self):
        gen = self.prepare()
        with self.assertRaises(Hold):
            self.admit(gen, manifest=("mail", "recipient@example.invalid", "artifact-v2"))
        with self.assertRaises(Hold):
            self.admit(gen, compatible=False)
        self.assertTrue(self.admit(gen))

    def test_paid_does_not_finish_billing_switch(self):
        self.c.required["payment"] = True
        with self.assertRaises(Hold):
            self.c.terminal(("payment", "billing"))
        with self.assertRaises(Hold):
            self.c.terminal(("payment", "billing"), ("billing",))
        self.c.terminal(("payment", "billing"), ("billing",), owner=True)


if __name__ == "__main__":
    unittest.main()
