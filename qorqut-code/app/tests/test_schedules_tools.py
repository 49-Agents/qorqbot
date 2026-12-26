"""Tests for the unified ``schedules_*`` tools and session schedules."""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import no_real_clients  # noqa: F401 - before every product import
from qorqut_agentic.authoring import package_revision
from qorqut_operations.contracts import InvocationOptions, PolicyDecision, new_id, plain
from qorqut_operations.storage.repositories import decode_row

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_workflow_runs import FRESH_REF, PLAIN_REF, TOPIC_REF, RunCase  # noqa: E402

from qorqut.composition.policy import resolve_operation_policy  # noqa: E402


class HostPolicyBridge:
    """Resolve agent calls with ``HOST_POLICY_RULES`` while keeping direct owner access."""

    def __init__(self, runtime, contexts):
        self.runtime = runtime
        self.roles = {}
        self.overrides = {}
        self.contexts = contexts
        # Ordubashy saves a session schedule with no card; a test of a card made before that adds its name here.
        self.held = set()

    def add(self, ctx, role, overrides=None):
        self.roles[ctx.principal_id] = role
        self.overrides[ctx.principal_id] = dict(overrides or {})
        self.contexts[ctx.principal_id] = ctx

    def resolve(self, ctx, descriptor, targets, uow):
        if ctx.principal_kind == "human":
            return PolicyDecision("allow", "owner", {"global_capability": descriptor.global_capability})
        role = self.roles.get(ctx.principal_id, "session")
        overrides = self.overrides.get(ctx.principal_id, {})
        decision = resolve_operation_policy(
            descriptor.name, {}, overrides, self.runtime.registry, role_id=role, scope="global",
        )
        held = decision.mode == "allow" and descriptor.name in self.held
        return PolicyDecision("signoff" if held else decision.mode, decision.provenance, {
            **descriptor.global_capability_evidence(ctx.global_capabilities),
            "role": role,
        })

    def context_for(self, principal_id, *, project_id=None, review_project_id=None, uow=None,
                    initiated_by_principal_id=None, job_id=None):
        return self.contexts[principal_id]


class SchedulesToolsTests(RunCase):
    def setUp(self):
        super().setUp()
        contexts = {
            self.owner: self.owner_ctx,
            self.lead: self.lead_ctx,
            self.worker: self.worker_ctx,
            self.other.principal_id: self.other,
            self.applier.principal_id: self.applier,
        }
        self.policy_bridge = HostPolicyBridge(self.runtime, contexts)
        self.policy_bridge.add(self.lead_ctx, "ordubashy")
        self.policy_bridge.add(self.worker_ctx, "session")
        self.policy_bridge.add(self.other, "session")
        self.policy_bridge.add(self.applier, "learning-applier")
        self.runtime.application.policy = self.policy_bridge
        self.policy_bridge.held.add("schedules_session_set")

    def _signoffs(self, category=None):
        with self.runtime.database.read() as uow:
            if category:
                rows = uow.connection.execute(
                    "SELECT * FROM signoffs WHERE category=? ORDER BY created_at, id", (category,),
                ).fetchall()
            else:
                rows = uow.connection.execute("SELECT * FROM signoffs ORDER BY created_at, id").fetchall()
            return [decode_row(row) for row in rows]

    def _approve(self, signoff_id):
        with self.runtime.database.read() as uow:
            row = decode_row(uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (signoff_id,)).fetchone())
        result = self.runtime.signoffs.review(
            self.owner_ctx,
            signoff_id,
            decision="approve",
            proposal_revision=row["proposal_revision"],
            payload_hash=row["payload_hash"],
            expected_status_revision=row["status_revision"],
            idempotency_key=new_id(),
        )
        if result.status == "accepted":
            self.runtime.signoffs.run_one(signoff_id)
        with self.runtime.database.read() as uow:
            updated = decode_row(uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (signoff_id,)).fetchone())
        return result, updated

    def _all_schedules(self):
        with self.runtime.database.read() as uow:
            return [decode_row(row) for row in uow.connection.execute("SELECT * FROM schedules ORDER BY created_at, id")]

    def test_ordubashy_set_creates_card_and_writes_nothing_until_approved(self):
        args = {
            "name": "Topic hourly",
            "title": "Topic hourly",
            "workflow": TOPIC_REF,
            "arguments": {"topic": "bees"},
            "when": {"kind": "cron", "cron": "0 8-18 * * *", "timezone": "America/Manaus"},
        }
        staged = self.call("schedules_session_set", args, ctx=self.lead_ctx)
        self.assertEqual(staged.status, "signoff_required")
        self.assertEqual(self._all_schedules(), [])

        cards = self._signoffs("internal_change")
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card["state"], "pending")
        self.assertEqual(card["operation_name"], "schedules_session_set")
        change, = card["preview_json"]["changes"]
        self.assertEqual(change["kind"], "structured")
        self.assertEqual(change["resource"], {"resource_type": "session_schedule", "resource_id": "new", "label": "Session schedule"})
        self.assertTrue(all(field["before"] is None for field in change["fields"]))
        fields = {field["path"]: field["after"] for field in change["fields"]}
        self.assertEqual(set(fields), {"workflow", "type", "client", "model", "arguments", "when"})
        self.assertEqual(fields["workflow"], TOPIC_REF)
        self.assertEqual(fields["arguments"], args["arguments"])
        self.assertEqual(fields["when"], "cron '0 8-18 * * *' (America/Manaus)")
        preview_effects = "\n".join(card["preview_json"]["effects"])
        self.assertIn(TOPIC_REF, preview_effects)
        self.assertIn("A workflow that asks for a topic first.", preview_effects)
        self.assertIn("Agent type: general", preview_effects)
        self.assertIn("America/Manaus", preview_effects)
        self.assertIn("bees", preview_effects)

        result, applied_card = self._approve(card["id"])
        self.assertEqual(result.status, "accepted")
        self.assertEqual(applied_card["state"], "applied")

        rows = self._all_schedules()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["revision"], 1)
        self.assertIsNone(row["next_at"])
        self.assertIsNone(row["last_slot"])
        self.assertEqual(row["action_kind"], "session")
        self.assertEqual({key: row["action_ref_json"].get(key) for key in ("workflow", "arguments", "title")},
                         {"workflow": TOPIC_REF, "arguments": {"topic": "bees"}, "title": "Topic hourly"})
        self.assertEqual(row["approval_json"]["signoff_id"], card["id"])
        self.assertEqual(row["approval_json"]["approved_by"], self.owner)
        self.assertTrue(row["approval_json"]["approved_at"])

    def _task(self, identity, title, status='open'):
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) "
                "VALUES(NULL,?,?,?,?,'2026-11-01T09:00:00.000000Z','2026-11-01T09:00:00.000000Z')",
                (identity, title, status, self.owner))
        return identity

    def test_a_schedule_shows_its_tasks_on_the_card_and_an_edit_that_names_none_keeps_them(self):
        self._task('ab12cd', 'Weekly report')
        args = {"name": "Report", "title": "Report", "brief": "Write the report.", "when": {"kind": "cron", "cron": "0 9 * * 1"}}
        self.refused("schedules_session_set", {**args, "task_ids": ["zz99zz"]}, ctx=self.lead_ctx, says="No Task zz99zz")

        staged = self.call("schedules_session_set", {**args, "task_ids": ["ab12cd"]}, ctx=self.lead_ctx)
        self.assertEqual(staged.status, "signoff_required", staged.error and plain(staged.error))
        card = self._signoffs("internal_change")[-1]
        self.assertIn("Tasks: ab12cd · Weekly report", card["preview_json"]["effects"])
        fields = {field["path"]: field["after"] for field in card["preview_json"]["changes"][0]["fields"]}
        self.assertEqual(fields["tasks"], ["ab12cd · Weekly report"])
        result, applied = self._approve(card["id"])
        self.assertEqual(applied["state"], "applied", result.error and plain(result.error))
        row, = self._all_schedules()
        self.assertEqual(row["action_ref_json"]["task_ids"], ["ab12cd"])
        shown = self.ok("schedules_get", {"schedule_id": row["id"]}, ctx=self.lead_ctx)["schedule"]
        self.assertEqual(shown["tasks"], [{"id": "ab12cd", "title": "Weekly report", "status": "open"}])

        edit = {**args, "schedule_id": row["id"], "expected_revision": row["revision"], "brief": "Write it shorter."}
        edited = self.ok("schedules_session_set", edit, ctx=self.owner_ctx)["schedule"]
        self.assertEqual((edited["action"]["task_ids"], edited["tasks"][0]["id"]), (["ab12cd"], "ab12cd"))
        cleared = self.ok("schedules_session_set", {**edit, "expected_revision": edited["revision"], "task_ids": []},
                          ctx=self.owner_ctx)["schedule"]
        self.assertNotIn("task_ids", cleared["action"])
        self.assertNotIn("tasks", cleared)

    def test_the_links_of_a_session_schedule_are_set_without_a_card_and_nothing_else_changes(self):
        self._task('ab12cd', 'Weekly report')
        self._task('ef34gh', 'Old launch', 'done')
        staged = self.call("schedules_session_set", {"title": "Report", "brief": "Write the report.",
                                                     "when": {"kind": "cron", "cron": "0 9 * * 1"}}, ctx=self.lead_ctx)
        self._approve(staged.signoff["id"])
        row, = self._all_schedules()
        self.ok("schedules_pause", {"schedule_id": row["id"], "paused": True}, ctx=self.lead_ctx)
        row, = self._all_schedules()
        cards = len(self._signoffs())

        args = {"schedule_id": row["id"], "task_ids": ["ab12cd", "ef34gh"], "expected_revision": row["revision"]}
        self.refused("schedules_tasks_set", {**args, "task_ids": ["ab12cd", "zz99zz"]}, ctx=self.lead_ctx, says="No Task zz99zz")
        self.refused("schedules_tasks_set", {**args, "expected_revision": row["revision"] - 1}, ctx=self.lead_ctx,
                     code="revision_conflict")
        self.refused("schedules_tasks_set", {**args, "brief": "Something else."}, ctx=self.lead_ctx)
        denied = self.call("schedules_tasks_set", args, ctx=self.worker_ctx)
        self.assertEqual(denied.status, "error")
        shown = self.ok("schedules_tasks_set", args, ctx=self.lead_ctx)["schedule"]
        self.assertEqual([(item["id"], item["status"]) for item in shown["tasks"]], [("ab12cd", "open"), ("ef34gh", "done")])
        self.assertEqual(len(self._signoffs()), cards)
        changed, = self._all_schedules()
        self.assertEqual(changed["action_ref_json"], {**row["action_ref_json"], "task_ids": ["ab12cd", "ef34gh"]})
        kept = ("status", "paused_reason", "paused_by", "when_json", "approval_json", "name", "next_at", "last_slot", "created_by")
        self.assertEqual({key: changed[key] for key in kept}, {key: row[key] for key in kept})

        self.ok("schedules_tasks_set", {**args, "task_ids": [], "expected_revision": changed["revision"]}, ctx=self.lead_ctx)
        emptied, = self._all_schedules()
        self.assertEqual(emptied["action_ref_json"], row["action_ref_json"])

    def test_session_schedule_preview_does_not_include_composition_id(self):
        schedule = self.ok("schedules_session_set", {
            "name": "Daily", "title": "Plain", "workflow": PLAIN_REF,
            "when": {"kind": "cron", "cron": "0 9 * * *"},
        }, ctx=self.owner_ctx)["schedule"]
        args = {"schedule_id": schedule["id"], "expected_revision": schedule["revision"],
                "name": "Updated", "title": "Plain", "workflow": PLAIN_REF,
                "when": {"kind": "cron", "cron": "0 10 * * *"}}
        preview_ids = [new_id(), new_id()]
        previews = []
        for preview_id in preview_ids:
            with patch('qorqut.schedules.operations.new_id', return_value=preview_id):
                staged = self.call("schedules_session_set", args, ctx=self.lead_ctx)
            self.assertEqual(staged.status, "signoff_required", staged.error and plain(staged.error))
            with self.runtime.database.read() as uow:
                card = uow.repository('signoffs', project_id=None).get(staged.signoff['id'])
            previews.append(card['preview_json'])
        self.assertEqual(previews[0], previews[1])
        self.assertEqual(previews[0]['changes'][0]['kind'], 'structured')
        for preview_id in preview_ids:
            self.assertNotIn(preview_id, json.dumps(previews[0]))

    def test_session_schedule_creation_preview_shows_full_brief_and_is_deterministic(self):
        long_brief = "Review every book fair and summarize the stands so far. " * 8
        args = {
            "name": "Brief schedule",
            "title": "Brief schedule",
            "brief": long_brief,
            "when": {"kind": "interval", "every": 2, "unit": "hours"},
        }
        preview_ids = [new_id(), new_id()]
        cards = []
        for preview_id in preview_ids:
            with patch("qorqut.schedules.operations.new_id", return_value=preview_id):
                staged = self.call("schedules_session_set", args, ctx=self.lead_ctx)
            self.assertEqual(staged.status, "signoff_required", staged.error and plain(staged.error))
            with self.runtime.database.read() as uow:
                cards.append(uow.repository("signoffs", project_id=None).get(staged.signoff["id"]))

        self.assertEqual(cards[0]["preview_json"], cards[1]["preview_json"])
        for preview_id in preview_ids:
            self.assertNotIn(preview_id, json.dumps(cards[0]["preview_json"]))
        change, = cards[0]["preview_json"]["changes"]
        self.assertEqual(change["resource"], {"resource_type": "session_schedule", "resource_id": "new", "label": "Session schedule"})
        self.assertTrue(all(field["before"] is None for field in change["fields"]))
        fields = {field["path"]: field["after"] for field in change["fields"]}
        self.assertEqual(set(fields), {"type", "client", "model", "when", "brief"})
        self.assertEqual(fields["brief"], long_brief)
        self.assertGreater(len(fields["brief"]), 300)
        self.assertEqual(fields["when"], "every 2 hours (UTC)")

        result, applied_card = self._approve(cards[0]["id"])
        self.assertEqual(result.status, "accepted", result.error and plain(result.error))
        self.assertEqual(applied_card["state"], "applied")

    def test_an_unknown_type_is_refused_and_a_once_that_passes_before_approval_conflicts_and_workflow_removed_applies(self):
        # 1. A type that does not exist is refused at prepare; nothing is staged.
        self.refused("schedules_session_set", {
            "title": "Plain", "workflow": PLAIN_REF, "type": "no-such-type", "when": {"kind": "cron", "cron": "0 9 * * *"},
        }, ctx=self.lead_ctx, says="no-such-type")
        self.assertEqual(self._all_schedules(), [])

        # 2. Past `once` refused at prepare; future `once` that passes before approval -> conflicted ("time has passed").
        past_at = (self.now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
        self.refused("schedules_session_set", {
            "title": "Plain",
            "workflow": PLAIN_REF,
            "when": {"kind": "once", "at": past_at},
        }, ctx=self.lead_ctx, code="validation_error", says="time has passed")

        future_at = (self.now + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
        staged_once = self.call("schedules_session_set", {
            "title": "Plain",
            "workflow": PLAIN_REF,
            "when": {"kind": "once", "at": future_at},
        }, ctx=self.lead_ctx)
        self.assertEqual(staged_once.status, "signoff_required")
        once_card = self._signoffs("internal_change")[-1]
        self.now += timedelta(minutes=10)
        res, after = self._approve(once_card["id"])
        self.assertEqual((res.status, res.error["code"], after["state"]), ("error", "stale_signoff", "conflicted"))
        self.assertIn("time has passed", res.error["message"])
        self.assertEqual(self._all_schedules(), [])

        # 3. Workflow removed after card created -> approval still applies (engine catches at first firing).
        staged_wf = self.call("schedules_session_set", {
            "title": "Fresh",
            "workflow": FRESH_REF,
            "when": {"kind": "cron", "cron": "0 9 * * *"},
        }, ctx=self.lead_ctx)
        self.assertEqual(staged_wf.status, "signoff_required")
        wf_card = self._signoffs("internal_change")[-1]
        cat = self.layer.catalog._reading(lambda catalog: catalog)
        pkg_rev = package_revision(cat.source.files, cat.packages["run-flows"].dir)
        self.layer.authoring.remove_package(
            {"actor_id": "tests", "actor_kind": "host", "reason": "remove workflow"}, "run-flows", pkg_rev,
        )
        res, after = self._approve(wf_card["id"])
        self.assertEqual((res.status, after["state"]), ("accepted", "applied"))
        self.assertEqual(len(self._all_schedules()), 1)

    def test_edit_creates_before_after_card_keeps_old_active_and_rejects_stale_revision(self):
        created = self.ok("schedules_session_set", {
            "name": "Original",
            "title": "Plain",
            "workflow": PLAIN_REF,
            "when": {"kind": "interval", "every": 2, "unit": "hours"},
        }, ctx=self.owner_ctx)["schedule"]
        self.assertEqual((created["revision"], created["next_at"], created["last_slot"]), (1, None, None))
        self.assertIsNone(created["approval"])

        # Missing or wrong expected_revision is refused with revision_conflict.
        self.refused("schedules_session_set", {
            "schedule_id": created["id"],
            "title": "Fresh",
            "workflow": FRESH_REF,
            "when": {"kind": "cron", "cron": "0 4 * * *"},
        }, ctx=self.lead_ctx, code="revision_conflict")

        staged = self.call("schedules_session_set", {
            "schedule_id": created["id"],
            "expected_revision": 1,
            "name": "Updated",
            "title": "Fresh",
            "workflow": FRESH_REF,
            "when": {"kind": "cron", "cron": "0 4 * * *"},
        }, ctx=self.lead_ctx)
        self.assertEqual(staged.status, "signoff_required")
        edit_card = self._signoffs("internal_change")[-1]
        effects = "\n".join(edit_card["preview_json"]["effects"])
        self.assertIn("Change:", effects)
        self.assertIn(PLAIN_REF, effects)
        self.assertIn(FRESH_REF, effects)

        # Old definition remains intact until approval.
        current = self.schedule(created["id"])
        self.assertEqual((current["revision"], current["action_ref_json"]["workflow"]), (1, PLAIN_REF))

        # Engine cursor updates (without bumping revision) do not invalidate the pending edit card.
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                "UPDATE schedules SET next_at=?, last_slot=? WHERE id=?",
                ("2026-11-22T05:00:00Z", "2026-11-22T03:00:00Z", created["id"]),
            )

        # Stage a second edit card bound to revision 1, approve the first, then approve the second -> stale_signoff.
        staged_second = self.call("schedules_session_set", {
            "schedule_id": created["id"],
            "expected_revision": 1,
            "title": "Plain",
            "workflow": PLAIN_REF,
            "when": {"kind": "cron", "cron": "15 5 * * *"},
        }, ctx=self.lead_ctx)
        self.assertEqual(staged_second.status, "signoff_required")
        second_card = self._signoffs("internal_change")[-1]

        res1, after1 = self._approve(edit_card["id"])
        self.assertEqual((res1.status, after1["state"]), ("accepted", "applied"))
        updated = self.schedule(created["id"])
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(updated["action_ref_json"]["workflow"], FRESH_REF)
        self.assertIsNone(updated["next_at"])
        self.assertIsNone(updated["last_slot"])
        self.assertEqual(updated["approval_json"]["signoff_id"], edit_card["id"])

        res2, after2 = self._approve(second_card["id"])
        self.assertEqual((res2.status, res2.error["code"]), ("error", "stale_signoff"))
        self.assertEqual(self.schedule(created["id"])["revision"], 2)

    def test_pause_resume_remove_and_reads_with_to_read_cards(self):
        sched = self.ok("schedules_session_set", {
            "name": "Daily digest flow",
            "title": "Plain",
            "workflow": PLAIN_REF,
            "when": {"kind": "cron", "cron": "0 9 * * *"},
        }, ctx=self.owner_ctx)["schedule"]

        # Ordubashy pause -> immediate + 1 to-read card.
        paused = self.ok("schedules_pause", {
            "schedule_id": sched["id"],
            "paused": True,
            "reason": "Hold for site check",
        }, ctx=self.lead_ctx)["schedule"]
        self.assertEqual((paused["status"], paused["paused_reason"], paused["next_at"]), ("paused", "Hold for site check", None))
        input_cards = self._signoffs("input_request")
        self.assertEqual(len(input_cards), 1)
        self.assertEqual(input_cards[0]["state"], "pending")
        self.assertEqual(input_cards[0]["preview_json"]["title"], "Paused: Daily digest flow")

        # Ordubashy resume -> immediate, next_at NULL, replaces unread card.
        resumed = self.ok("schedules_pause", {
            "schedule_id": sched["id"],
            "paused": False,
            "reason": "Site check finished",
        }, ctx=self.lead_ctx)["schedule"]
        self.assertEqual((resumed["status"], resumed["paused_reason"], resumed["next_at"], resumed["last_slot"]),
                         ("active", None, None, None))
        input_cards = self._signoffs("input_request")
        self.assertEqual([(c["state"], c["preview_json"]["title"]) for c in input_cards],
                         [("cancelled", "Paused: Daily digest flow"), ("pending", "Resumed: Daily digest flow")])
        self.assertIn("Next run: 2026-11-22 09:00 UTC", input_cards[-1]["preview_json"]["explanation"])

        # Ordubashy remove -> ended + replaces unread card.
        removed = self.ok("schedules_remove", {
            "schedule_id": sched["id"],
            "reason": "No longer needed",
        }, ctx=self.lead_ctx)
        self.assertEqual((removed["removed"], removed["schedule"]["status"], removed["schedule"]["next_at"]),
                         (sched["id"], "ended", None))
        input_cards = self._signoffs("input_request")
        self.assertEqual([c["state"] for c in input_cards], ["cancelled", "cancelled", "pending"])
        self.assertEqual(input_cards[-1]["preview_json"]["title"], "Removed: Daily digest flow")

        # Owner pause/resume/remove -> no to-read card created.
        sched2 = self.ok("schedules_session_set", {
            "name": "Owner flow",
            "title": "Fresh",
            "workflow": FRESH_REF,
            "when": {"kind": "once", "at": (self.now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")},
        }, ctx=self.owner_ctx)["schedule"]
        before_count = len(self._signoffs("input_request"))
        self.ok("schedules_pause", {"schedule_id": sched2["id"], "paused": True}, ctx=self.owner_ctx)
        self.ok("schedules_pause", {"schedule_id": sched2["id"], "paused": False}, ctx=self.owner_ctx)
        self.ok("schedules_remove", {"schedule_id": sched2["id"]}, ctx=self.owner_ctx)
        self.assertEqual(len(self._signoffs("input_request")), before_count)

        # Reads: schedules_list filters, schedules_get with recent firings, schedules_history with run state.
        run_id = self.other.principal_id
        firing_id = new_id()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                "UPDATE sessions SET schedule_id=? WHERE id=?", (sched["id"], run_id))
            uow.connection.execute(
                "INSERT INTO schedule_firings(id,schedule_id,schedule_revision,slot,wall_slot,fired_at,claim_outcome,"
                "skipped_count,produced_ref_json,detail) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (firing_id, sched["id"], 1, "2026-11-22T09:00:00Z", "2026-11-22T09:00:00Z", "2026-11-22T09:00:01Z",
                 "claimed", 0, json.dumps({"session_id": run_id}), None),
            )
        listed_ended = self.ok("schedules_list", {"kind": "session", "status": "ended", "type": "general"},
                               ctx=self.lead_ctx)["schedules"]
        self.assertEqual({item["id"] for item in listed_ended}, {sched["id"], sched2["id"]})
        got = self.ok("schedules_get", {"schedule_id": sched["id"]}, ctx=self.lead_ctx)
        self.assertEqual(got["schedule"]["status"], "ended")
        self.assertEqual(got["recent_firings"][0]["session"]["state"], "running")
        hist = self.ok("schedules_history", {"schedule_id": sched["id"]}, ctx=self.lead_ctx)["firings"]
        self.assertEqual([(f["id"], f["session"]["id"], f["session"]["state"]) for f in hist], [(firing_id, run_id, "running")])

    def test_ordubashy_creates_and_edits_a_session_schedule_without_a_card(self):
        self.policy_bridge.held.clear()
        args = {"title": "Plain", "brief": "Write the report.", "when": {"kind": "cron", "cron": "0 3 * * *"}}
        made = self.ok("schedules_session_set", args, ctx=self.lead_ctx)["schedule"]
        self.ok("schedules_session_set", {**args, "brief": "Write it shorter.", "schedule_id": made["id"],
                                          "expected_revision": made["revision"]}, ctx=self.lead_ctx)
        row, = self._all_schedules()
        self.assertEqual((row["status"], row["action_ref_json"]["brief"], row["approval_json"]),
                         ("active", "Write it shorter.", None))
        self.assertEqual(self._signoffs(), [])
        # Saving it is no yes to anything public: that names an approval of its own.
        self.refused("schedules_session_set", {**args, "public_act": {"what": "Publish the report."}}, ctx=self.lead_ctx)

    def test_a_card_made_before_schedules_went_without_one_still_applies(self):
        staged = self.call("schedules_session_set", {"title": "Plain", "brief": "Write the report.",
                                                     "when": {"kind": "cron", "cron": "0 3 * * *"}}, ctx=self.lead_ctx)
        self.policy_bridge.held.clear()
        _, applied = self._approve(staged.signoff["id"])
        self.assertEqual(applied["state"], "applied")
        self.assertEqual(self._all_schedules()[0]["approval_json"]["signoff_id"], staged.signoff["id"])

    def test_profile_override_deny_refuses(self):
        self.policy_bridge.add(self.lead_ctx, "ordubashy", overrides={"schedules_session_set": "deny"})
        self.refused("schedules_session_set", {
            "title": "Plain",
            "workflow": PLAIN_REF,
            "when": {"kind": "cron", "cron": "0 3 * * *"},
        }, ctx=self.lead_ctx, code="policy_denied")

        # Worker is denied too.
        self.refused("schedules_session_set", {
            "title": "Plain",
            "workflow": PLAIN_REF,
            "when": {"kind": "cron", "cron": "0 3 * * *"},
        }, ctx=self.worker_ctx, code="policy_denied")

    def test_card_previews_align_with_engine_first_slot_and_grace(self):
        # Interval without `at` fires right after approval, followed by period steps.
        staged_interval = self.call("schedules_session_set", {
            "name": "Interval flow",
            "title": "Plain",
            "workflow": PLAIN_REF,
            "when": {"kind": "interval", "every": 2, "unit": "hours"},
        }, ctx=self.lead_ctx)
        self.assertEqual(staged_interval.status, "signoff_required")
        interval_effects = "\n".join(self._signoffs("internal_change")[-1]["preview_json"]["effects"])
        self.assertIn("right after approval, 2026-11-22 05:00 UTC, 2026-11-22 07:00 UTC", interval_effects)

        # Cron slot under 1 h old (03:00 at 03:20 UTC) fires right after approval / right away on resume;
        # over 1 h old (01:00 at 03:20 UTC) previews the next future slots.
        self.now = self.now.replace(minute=20)
        self.assertEqual(self.call("schedules_session_set", {
            "name": "Grace cron",
            "title": "Plain",
            "workflow": PLAIN_REF,
            "when": {"kind": "cron", "cron": "0 3 * * *"},
        }, ctx=self.lead_ctx).status, "signoff_required")
        grace_effects = "\n".join(self._signoffs("internal_change")[-1]["preview_json"]["effects"])
        self.assertIn("right after approval, 2026-11-23 03:00 UTC, 2026-11-24 03:00 UTC", grace_effects)

        grace_sched = self.ok("schedules_session_set", {
            "name": "Grace resume",
            "title": "Plain",
            "workflow": PLAIN_REF,
            "when": {"kind": "cron", "cron": "0 3 * * *"},
        }, ctx=self.owner_ctx)["schedule"]
        self.ok("schedules_pause", {"schedule_id": grace_sched["id"], "paused": True}, ctx=self.lead_ctx)
        self.ok("schedules_pause", {"schedule_id": grace_sched["id"], "paused": False}, ctx=self.lead_ctx)
        self.assertIn("Next run: right away", self._signoffs("input_request")[-1]["preview_json"]["explanation"])

        later = self.ok("schedules_session_set", {
            "name": "Future cron",
            "title": "Plain",
            "workflow": PLAIN_REF,
            "when": {"kind": "cron", "cron": "0 1 * * *"},
        }, ctx=self.owner_ctx)["schedule"]
        staged_edit = self.call("schedules_session_set", {
            "schedule_id": later["id"],
            "expected_revision": later["revision"],
            "title": "Plain",
            "workflow": PLAIN_REF,
            "when": {"kind": "cron", "cron": "0 1 * * *"},
        }, ctx=self.lead_ctx)
        self.assertEqual(staged_edit.status, "signoff_required")
        future_effects = "\n".join(self._signoffs("internal_change")[-1]["preview_json"]["effects"])
        self.assertNotIn("right after approval", future_effects)
        self.assertIn("2026-11-23 01:00 UTC, 2026-11-24 01:00 UTC, 2026-11-25 01:00 UTC", future_effects)

        # To-read resume card outside grace previews the future slot rather than "right away".
        self.ok("schedules_pause", {"schedule_id": later["id"], "paused": True}, ctx=self.lead_ctx)
        self.ok("schedules_pause", {"schedule_id": later["id"], "paused": False}, ctx=self.lead_ctx)
        resume_card = self._signoffs("input_request")[-1]
        self.assertIn("Next run: 2026-11-23 01:00 UTC", resume_card["preview_json"]["explanation"])

    def test_ordubashy_set_and_resume_with_resolver_use_valid_preview_uuid_and_persist_nothing(self):
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO artifacts(kind, artifact_id, version, digest, stored_path, created_at) VALUES(?,?,?,?,?,?)",
                ("role", "session", "1.0.0", "sha256:" + "a" * 64, "/roles/session", "2026-11-22T00:00:00Z"),
            )
            counts_before = tuple(
                uow.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("principals", "agent_profiles", "sessions")
            )
        self.runtime.resolver = SimpleNamespace(registry=self.runtime.registry)

        staged = self.call("schedules_session_set", {
            "name": "Resolver preview",
            "title": "Plain",
            "workflow": PLAIN_REF,
            "when": {"kind": "cron", "cron": "0 9 * * *"},
        }, ctx=self.lead_ctx)
        self.assertEqual(staged.status, "signoff_required", staged.error and plain(staged.error))

        card = self._signoffs("internal_change")[-1]
        result, applied_card = self._approve(card["id"])
        self.assertEqual(result.status, "accepted", result.error and plain(result.error))
        self.assertEqual(applied_card["state"], "applied")

        schedule = self._all_schedules()[-1]
        paused = self.ok("schedules_pause", {"schedule_id": schedule["id"], "paused": True}, ctx=self.lead_ctx)["schedule"]
        self.assertEqual(paused["status"], "paused")
        resumed = self.ok("schedules_pause", {"schedule_id": schedule["id"], "paused": False}, ctx=self.lead_ctx)["schedule"]
        self.assertEqual(resumed["status"], "active")

        with self.runtime.database.read() as uow:
            counts_after = tuple(
                uow.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("principals", "agent_profiles", "sessions")
            )
        self.assertEqual(counts_after, counts_before)


if __name__ == "__main__":
    unittest.main()
