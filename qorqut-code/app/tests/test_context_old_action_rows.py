"""Action rows an older version left in the Context queue: what the driver files of them and what it refuses.

The rows are frozen data in the shapes older versions wrote, not the output of today's writer. New Actions reach Context
through the daily digest."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace as NS
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from qorqut_context import Context
from qorqut_context.integration.action_digest import ActionDigests, newer_revision_filed
from qorqut_context.integration.driver import ContextQueueDriver
from qorqut_context.runner import RunResult, RunnerConfig
from qorqut_operations.contracts import new_id
from qorqut_operations.roles import ORDUBASHY_ROLE
import test_context_action_digest as digest
import test_context_action_evidence as evidence

OLD, NEW = "Sent the draft with three plans.", "Sent the draft with four plans."
SECRET = "synthetic private excerpt"
AT = "2026-11-10T12:00:00.000000Z"


class Runner(digest.FilingRunner):
    fail_once = False

    def run(self, *, stage, **arguments):
        if stage != "bootstrap" and self.fail_once:
            self.fail_once = False
            return RunResult("failed", "", "thread", "turn", self.config.model)
        return super().run(stage=stage, **arguments)


class OldActionRows(unittest.TestCase):
    invoke, control, state = (getattr(evidence.ActionEvidenceTests, name) for name in ("invoke", "control", "state"))

    def setUp(self):
        with mock.patch.object(evidence, "FilingRunner", Runner):
            evidence.ActionEvidenceTests.setUp(self)
        self.driver_id, coordinator = new_id(), new_id()
        profile = {"status": "active", "role": {"id": ORDUBASHY_ROLE},
                   "scope": {"kind": "ecosystem", "global_capabilities": ["read_global_context"]}}
        with self.db.transaction() as uow:
            uow.repository("principals").insert({"id": self.driver_id, "kind": "system", "display_name": "Context queue driver"})
            uow.repository("principals").insert({"id": coordinator, "kind": "agent", "display_name": "Coordinator"})
            uow.connection.execute(
                "INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?)", (coordinator, coordinator, "Coordinator", "coordinator", json.dumps(profile), AT, AT))
        self.context = Context.initialize(self.composed.locations.repository, self.composed.locations.runtime)
        self.driver = ContextQueueDriver(self.db, self.composed.context, self.composed.pipeline, driver_id=self.driver_id,
            outcomes=self.composed.outcomes, programs=NS(get=lambda _: None), coordinator=lambda uow: coordinator,
            graph_authority=self.composed.graph_edits.authority, retry_delays=())

    def old_row(self, *, inside=False, top=False):
        """Record an Action and queue its first revision as an older version did: without metadata, with the private
        metadata inside ``provenance``, or with it at the top level. Returns the Action and the input."""
        self.actions.on_revision = lambda ctx, revision, uow: None
        action = self.invoke("actions_record", {"text": OLD, "category": "project-operational",
                                                "project_ids": [self.project]})["action"]["action_id"]
        metadata = {"version": 1, "occurred": {"at": AT, "precision": "instant"}, "refs": {"task": "evidence-task"},
                    "project_ids": [self.project], "recorded_at": AT, "withdrawn": False,
                    "evidence": [{"kind": "task", "id": "evidence-task", "status": "available", "excerpt": SECRET}]}
        payload = {"action_ref": action, "revision_ref": f"{action}:1", "operation": "add", "submitted_by": self.owner,
                   "tags": [], "related_objects": [], "scope": {"kind": "global"},
                   "provenance": {"performed_by": self.owner, "recorded_by": self.owner, "origin": None,
                                  "category": "project-operational", **({"action_metadata": metadata} if inside else {})},
                   **({"action_metadata": metadata} if top else {}), "text": OLD}
        input_id = new_id()
        with self.db.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO context_inputs(id,project_id,input_kind,item_id,revision,operation,payload_json,submitted_by,"
                "created_at) VALUES (?,NULL,'action',?,1,'add',?,?,?)", (input_id, action, json.dumps(payload), self.owner, AT))
        return action, input_id

    def published(self):
        snapshot = self.composed.context.snapshot()
        return (b"\n".join(value for value in snapshot.files.values() if value is not None).decode()
                + json.dumps(list(snapshot.events.values())))

    def shown(self, input_id):
        with self.db.read() as uow:
            return self.composed.queue.get_input(self.ctx, {"input_id": input_id}, None, uow)["input"]

    def test_rows_without_evidence_and_with_evidence_at_the_top_level_are_published_without_it(self):
        for top in (False, True):
            with self.subTest(top=top):
                action, input_id = self.old_row(top=top)
                self.assertEqual("published", self.driver.process_next()["status"])
                self.assertEqual("published", self.state(input_id))
                self.assertEqual(OLD, self.composed.context.snapshot().action(action)["text"])
                self.assertNotIn(SECRET, self.published())
                self.assertNotIn(SECRET, json.dumps(self.shown(input_id)))

    def test_a_row_with_private_evidence_in_its_provenance_is_blocked_hidden_and_can_be_discarded(self):
        action, input_id = self.old_row(inside=True)
        self.assertNotIn(SECRET, json.dumps(self.shown(input_id)))
        for _ in range(2):      # the first attempt, and a person's retry
            result = self.driver.process_next()
            self.assertEqual(("input_blocked", False), (result["status"], result["error"]["retryable"]))
            self.assertIn("private evidence", result["error"]["message"])
            self.assertEqual("pending", self.control("context_queue_retry", input_id)["status"])
        self.driver.process_next()
        self.assertEqual("blocked", self.state(input_id))
        self.assertEqual([], self.runner.calls)
        self.assertNotIn(action, self.composed.context.snapshot().actions)
        self.assertNotIn(SECRET, self.published())
        self.assertNotIn(SECRET, json.dumps(self.shown(input_id)))
        self.assertEqual("discard_requested", self.control("context_queue_discard", input_id)["state"])
        self.assertEqual("discarded", self.driver.process_next()["status"])

    def file_old_row_after(self, operation, arguments):
        """The old row fails and steps aside, the Action changes, the digest files the change, then the old row is retried."""
        action, input_id = self.old_row(top=True)
        self.runner.fail_once = True
        self.assertEqual("input_blocked", self.driver.process_next()["status"])
        self.actions.on_revision = self.composed.on_revision
        self.invoke(operation, {"action_id": action, **arguments}, expected_revision=1)
        [filed] = self.digest()
        self.assertFalse(self.newer_filed(action, 1))       # the digest is queued, not published
        self.assertEqual("published", self.driver.process_next()["status"])
        self.assertEqual(("blocked", "published"), (self.state(input_id), self.state(filed)))
        self.assertEqual([True, False], [self.newer_filed(action, revision) for revision in (1, 2)])
        self.control("context_queue_retry", input_id)
        result = self.driver.process_next()
        self.assert_not_current(action)
        self.assertEqual(("input_blocked", input_id, False),
                         (result["status"], result["input_id"], result["error"]["retryable"]))
        self.assertIn("A newer version of this Action is already filed", result["error"]["message"])
        self.control("context_queue_discard", input_id)
        self.assertEqual("discarded", self.driver.process_next()["status"])

    def digest(self, **options):
        job = ActionDigests(source_bytes=RunnerConfig().source_bytes, zone=lambda: ZoneInfo("UTC"), submitter=lambda uow: self.driver_id,
                            clock=lambda: datetime(2026, 11, 11, 12, tzinfo=timezone.utc), **options)
        with self.db.transaction() as uow:
            return job.run(uow)

    def newer_filed(self, action, revision):
        with self.db.read() as uow:
            return newer_revision_filed(uow, action, revision)

    def assert_not_current(self, action):
        snapshot = self.composed.context.snapshot()
        if action in snapshot.actions:
            self.assertNotEqual(OLD, snapshot.action(action)["text"])

    def test_an_old_row_filed_after_a_digest_corrected_its_action_does_not_make_the_old_text_current(self):
        self.file_old_row_after("actions_correct", {"text": NEW})
        self.assertIn(NEW, self.published())

    def test_an_old_row_filed_after_a_digest_withdrew_its_action_does_not_make_the_old_text_current(self):
        self.file_old_row_after("actions_withdraw", {})
        self.assertIn("did not happen as recorded", self.published())

    def test_of_a_digest_in_parts_only_the_published_part_that_names_the_action_counts(self):
        self.actions.on_revision = lambda ctx, revision, uow: None
        actions = [self.invoke("actions_record", {"text": OLD, "category": "global-operational"})["action"]["action_id"]
                   for _ in range(2)]
        self.actions.on_revision = self.composed.on_revision
        for action in actions:
            self.invoke("actions_correct", {"action_id": action, "text": NEW}, expected_revision=1)
        self.assertEqual(2, len(self.digest(part_entries=1)))
        seen = [[self.newer_filed(action, 1) for action in actions]]
        for _ in range(2):
            self.assertEqual("published", self.driver.process_next()["status"])
            seen.append([self.newer_filed(action, 1) for action in actions])
        self.assertEqual([[False, False], [True, False], [True, True]], seen)


if __name__ == "__main__":
    unittest.main()
