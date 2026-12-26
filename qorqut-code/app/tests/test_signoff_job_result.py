"""Focused tests for Signoff recording and notification of background job outcomes."""
from __future__ import annotations

from collections import Counter
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import no_real_clients  # noqa: E402,F401 - before every product import
from private_thread_runtime import Policy, build_runtime  # noqa: E402
from qorqut.background.approved_send import approved_at, approved_send_plan  # noqa: E402
from qorqut.signoffs.execution import execution_sql, execution_state  # noqa: E402
from qorqut.transport.mcp_presentation import present  # noqa: E402
from qorqut_operations.application.plans import PlanBuilder, apply_records  # noqa: E402
from qorqut_operations.application.registry import OperationDescriptor  # noqa: E402
from qorqut_operations.background import BackgroundAuthority, BackgroundService, Program, ProgramPending, ProgramRegistry, ProgramResult  # noqa: E402
from qorqut_operations.contracts import DomainError, InvocationOptions, PolicyDecision, new_id, plain, utc_now  # noqa: E402
from qorqut_operations.storage.locks import LockPaths  # noqa: E402
from qorqut_operations.storage.repositories import decode_row  # noqa: E402

OPERATION = "letters_send"
PROGRAM = "letters.call"
TITLE = "Letter send"
SEND_ERROR = "letters_reminder_set is not available to agent identities"


class _HeldPolicy(Policy):
    def __init__(self, rt):
        self.rt = rt

    def resolve(self, ctx, descriptor, targets, uow):
        if descriptor.name == OPERATION:
            return PolicyDecision("signoff", "test", {"global_capability": descriptor.global_capability})
        return super().resolve(ctx, descriptor, targets, uow)

    def context_for(self, principal_id, **kwargs):
        for ctx in (self.rt.worker, self.rt.coordinator, self.rt.owner):
            if principal_id == ctx.principal_id:
                return ctx
        return super().context_for(principal_id, **kwargs)


class TestSignoffJobResult(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name).resolve()
        self.rt = build_runtime(self.root)
        self.addCleanup(self.rt.database.close)
        self.rt.application.policy = _HeldPolicy(self.rt)
        self.behavior = {"mode": "succeed"}
        self.sent = []

        self.programs = ProgramRegistry()
        self.programs.register(Program(
            PROGRAM,
            1,
            {"type": "object", "properties": {"batch": {"type": "string"}}, "required": ["batch"], "additionalProperties": False},
            self._run_program,
            scope_kinds=("global",),
            global_capabilities=("read_global_context",),
        ))
        self.authority = BackgroundAuthority(self.rt.database, self.programs)
        self.programs.bind_authority(self.authority)
        self.rt.application.registry.register(OperationDescriptor(
            OPERATION,
            {"type": "object", "properties": {"batch": {"type": "string"}}, "required": ["batch"], "additionalProperties": False},
            effect_kind="compound",
            supports_signoff=True,
            scope_kinds={"global"},
            resolve_namespace=lambda ctx, args: "global",
            global_capability="read_global_context",
            signoff_category="internal_change",
            description="Send scheduled letters.",
            prepare=self._prepare_send,
            apply=self._apply_send,
            sends=True,
            editable_fields=("batch",),
            revise=lambda ctx, original, changes, uow: self._prepare_send(ctx, changes, None, uow),
        ))
        with self.rt.database.transaction() as uow:
            self.authority.register_workers(uow)
        locks = LockPaths(self.root / "app.lock", self.root / "apply.lock", self.root / "recovery.lock")
        self.bg = BackgroundService(self.rt.application, self.programs, self.authority, locks=locks)

    def _run_program(self, control, args):
        with self.rt.database.read() as uow:
            approved_send_plan(control.job, args, OPERATION, uow)
            self.approved_at = approved_at(control.job, uow)
        control.check()
        mode = self.behavior["mode"]
        if mode == "defer":
            self.behavior["mode"] = "fail"
            return ProgramPending(retry_after=0)
        if mode == "fail":
            raise DomainError("letters_error", SEND_ERROR)
        if mode == "unconfirmed":
            raise DomainError("external_unconfirmed", "The send result is unknown")
        if mode == "cancel_on_check":
            with self.rt.database.transaction() as uow:
                row = uow.repository("jobs", project_id=None).get(control.job["id"], required=True)
                uow.repository("jobs", project_id=None).update(row["id"], {"state": "cancel_requested"}, expected_revision=row["revision"])
            control.check()
        self.sent.append(args["batch"])
        return ProgramResult(data={"scheduled": args["batch"]})

    def _prepare_send(self, ctx, args, options, uow):
        builder = PlanBuilder(ctx, OPERATION, plain(args), TITLE, namespace="global", affected_scope={"kind": "global"})
        self.programs.prepare_job(builder, uow, PROGRAM, plain(args))
        return builder.build()

    def _apply_send(self, ctx, plan, uow):
        apply_records(ctx, plan, uow)
        return {"job_id": plan.changes[0].resource.resource_id}

    def _propose_and_apply(self, proposer_ctx=None):
        ctx = proposer_ctx or self.rt.worker
        proposed = self.rt.application.invoke(ctx, OPERATION, {"batch": "b1"}, InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(proposed.status, "signoff_required")
        signoff_id = proposed.signoff["id"]
        row = self._signoff_row(signoff_id)
        review = self.rt.signoffs.review(
            self.rt.owner,
            signoff_id,
            decision="approve",
            proposal_revision=row["proposal_revision"],
            payload_hash=row["payload_hash"],
            expected_status_revision=row["status_revision"],
            idempotency_key=new_id(),
        )
        self.assertEqual(review.status, "accepted", plain(review.error) if review.error else None)
        self.rt.signoffs.run_one(signoff_id)
        row = self._signoff_row(signoff_id)
        self.assertEqual(row["state"], "applied", row["error_json"])
        return row, row["apply_result_json"]["data"]["job_id"]

    def _signoff_row(self, signoff_id):
        with self.rt.database.read() as uow:
            return decode_row(uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (signoff_id,)).fetchone())

    def _sql_execution_state(self, signoff_id):
        with self.rt.database.read() as uow:
            return uow.connection.execute(
                f"SELECT {execution_sql('s')} FROM signoffs s WHERE s.id=?",
                (signoff_id,),
            ).fetchone()[0]

    def _signoff_deliveries(self, signoff_id):
        with self.rt.database.read() as uow:
            events = uow.connection.execute(
                """SELECT d.agent_id, e.event_type, e.summary, e.visibility_json
                   FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id
                   WHERE e.source_type='signoffs' AND e.source_id=?
                   ORDER BY e.created_at, d.agent_id""",
                (signoff_id,),
            ).fetchall()
            notes = uow.connection.execute(
                "SELECT id, body, created_by FROM signoff_notes WHERE signoff_id=? ORDER BY sequence",
                (signoff_id,),
            ).fetchall()
        return [decode_row(r) for r in events], [decode_row(r) for r in notes]

    def test_failed_job_after_retryable_defer_records_error_and_notifies_proposer_and_coordinator(self):
        self.behavior["mode"] = "defer"
        row, job_id = self._propose_and_apply()

        # Queued initially
        self.assertEqual(execution_state(row), "queued")
        self.assertEqual(self._sql_execution_state(row["id"]), "queued")
        events_at_apply, notes_at_apply = self._signoff_deliveries(row["id"])
        self.assertEqual(notes_at_apply, [])

        # Retryable deferral (ProgramPending) is not final: stays queued with no failure note or new event.
        result = self.bg.run_one(job_id=job_id)
        self.assertEqual(result["state"], "queued")
        mid = self._signoff_row(row["id"])
        self.assertEqual(execution_state(mid), "queued")
        self.assertEqual(self._sql_execution_state(row["id"]), "queued")
        events, notes = self._signoff_deliveries(row["id"])
        self.assertEqual(notes, [])
        self.assertEqual(len(events), len(events_at_apply))

        # Terminal failure records execution_json, feeds DTO, and notifies proposer + coordinator.
        with self.rt.database.transaction() as uow:
            j = uow.repository("jobs", project_id=None).get(job_id, required=True)
            uow.repository("jobs", project_id=None).update(job_id, {"next_retry_at": None}, expected_revision=j["revision"])
        self.bg.run_one(job_id=job_id)

        updated = self._signoff_row(row["id"])
        self.assertEqual(updated["state"], "applied")
        self.assertEqual(execution_state(updated), "failed")
        self.assertEqual(self._sql_execution_state(row["id"]), "failed")
        self.assertEqual(updated["execution_json"]["state"], "failed")
        self.assertEqual(updated["execution_json"]["job_id"], job_id)
        self.assertEqual(updated["execution_json"]["error"]["code"], "letters_error")
        self.assertEqual(updated["execution_json"]["error"]["message"], SEND_ERROR)

        got = self.rt.application.invoke(
            self.rt.owner, "signoffs_get", {"signoff_id": row["id"], "scope": "global"},
            InvocationOptions(idempotency_key=new_id()),
        )
        self.assertEqual(got.status, "ok")
        dto = got.data["signoff"]
        self.assertEqual(dto["execution_state"], "failed")
        self.assertEqual(dto["execution"]["error"]["message"], SEND_ERROR)
        listed = self.rt.application.invoke(
            self.rt.owner, "signoffs_list", {"scope": "global"},
            InvocationOptions(idempotency_key=new_id()),
        ).data["items"]
        self.assertEqual(next(s for s in listed if s["id"] == row["id"])["execution"]["error"]["message"], SEND_ERROR)

        events, notes = self._signoff_deliveries(row["id"])
        self.assertEqual(len(notes), 1)
        self.assertIn(SEND_ERROR, notes[0]["body"])
        with self.rt.database.read() as uow:
            job_row = decode_row(uow.connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
        self.assertEqual(notes[0]["created_by"], job_row["principal_id"])
        notified = {
            e["agent_id"]
            for e in events
            if notes[0]["id"] in (e["visibility_json"] or {}).get("note_ids", [])
        }
        self.assertEqual(notified, {self.rt.worker.principal_id, self.rt.coordinator.principal_id})

    def test_completed_updates_state_without_note_and_canceled_notifies(self):
        self.behavior["mode"] = "succeed"
        row_ok, job_ok = self._propose_and_apply()
        self.bg.run_one(job_id=job_ok)

        updated_ok = self._signoff_row(row_ok["id"])
        self.assertEqual(updated_ok["state"], "applied")
        self.assertEqual(execution_state(updated_ok), "completed")
        self.assertEqual(self._sql_execution_state(row_ok["id"]), "completed")
        events_ok, notes_ok = self._signoff_deliveries(row_ok["id"])
        self.assertEqual(notes_ok, [])
        self.assertFalse(any("note_added" in e["event_type"] for e in events_ok))

        self.behavior["mode"] = "cancel_on_check"
        row_can, job_can = self._propose_and_apply()
        self.bg.run_one(job_id=job_can)

        updated_can = self._signoff_row(row_can["id"])
        self.assertEqual(updated_can["state"], "applied")
        self.assertEqual(execution_state(updated_can), "canceled")
        self.assertEqual(self._sql_execution_state(row_can["id"]), "canceled")
        self.assertEqual(updated_can["execution_json"]["error"]["code"], "cancelled")
        events_can, notes_can = self._signoff_deliveries(row_can["id"])
        self.assertEqual(len(notes_can), 1)
        self.assertIn("cancelled", notes_can[0]["body"])
        with self.rt.database.read() as uow:
            job_can_row = decode_row(uow.connection.execute("SELECT * FROM jobs WHERE id=?", (job_can,)).fetchone())
        self.assertEqual(notes_can[0]["created_by"], job_can_row["principal_id"])
        self.assertEqual(
            {e["agent_id"] for e in events_can if notes_can[0]["id"] in (e["visibility_json"] or {}).get("note_ids", [])},
            {self.rt.worker.principal_id, self.rt.coordinator.principal_id},
        )

    def _shown(self, signoff_id):
        """What the proposer's own tools say about the card: its read, its list row, and the notices he was sent."""
        ctx, options = self.rt.worker, InvocationOptions(idempotency_key=new_id())
        got = present("signoffs_get", self.rt.application.invoke(ctx, "signoffs_get", {"signoff_id": signoff_id, "scope": "global"},
                                                                  options).to_dict())["data"]["signoff"]["state"]
        listed = present("signoffs_list", self.rt.application.invoke(ctx, "signoffs_list", {"scope": "global"}, options).to_dict())
        self.assertEqual(got, next(item["state"] for item in listed["data"]["items"] if item["id"] == signoff_id))
        self.assertEqual({state: count for state, count in listed["data"]["counts"].items() if count},
                         dict(Counter(item["state"] for item in listed["data"]["items"])))
        return got, [event["summary"] for event in self._signoff_deliveries(signoff_id)[0]
                     if event["agent_id"] == self.rt.worker.principal_id and "action_outcome" in event["event_type"]]

    def test_what_became_of_an_approved_action_is_told_apart_and_never_called_applied_before_it_is(self):
        for mode, state, told in (("succeed", "applied", "Letter send: carried out"),
                                  ("fail", "failed", f"Letter send: failed: {SEND_ERROR}"),
                                  ("unconfirmed", "not_confirmed", "Letter send: not confirmed, it may or may not have been carried "
                                   "out and is not repeated: The send result is unknown"),
                                  ("cancel_on_check", "cancelled", "Letter send: cancelled, nothing was carried out: ")):
            with self.subTest(mode=mode):
                self.behavior["mode"] = mode
                row, job_id = self._propose_and_apply()
                self.assertEqual(self._shown(row["id"]), ("approved", []))
                self.bg.run_one(job_id=job_id)
                shown, (summary,) = self._shown(row["id"])
                self.assertEqual((shown, self.approved_at), (state, row["decision_json"]["at"]))
                self.assertTrue(summary.startswith(told), summary)
                self.assertIsNone(self.bg.run_one(job_id=job_id))     # nothing runs again by itself

    def test_platform_action_ignored_by_finish_job_and_uses_is_for_global_sql(self):
        sid_sync = new_id()
        sid_plat = new_id()
        job_plat = new_id()
        now = utc_now()
        with self.rt.database.transaction() as uow:
            uow.connection.execute(
                """INSERT INTO signoffs(id,category,review_scope_kind,review_project_id,proposer_principal_id,proposer_agent_id,
                   operation_name,operation_version,proposal_revision,payload_hash,change_set,preview_json,expected_targets_json,
                   policy_binding_json,affected_scope_json,state,updated_sequence,apply_result_json,created_at,updated_at)
                   VALUES(?,'internal_change','global',NULL,?,?,'tasks_create',1,1,?,'{}','{"title":"Sync task"}','[]',
                          '{}','{"kind":"global"}','applied',?,'{"data":{"task":{"id":"t1"}}}',?,?)""",
                (sid_sync, self.rt.worker.principal_id, self.rt.worker.principal_id, "0" * 64,
                 uow.next_sequence("signoffs"), now, now),
            )
            worker_id = self.authority.worker_id(PROGRAM, uow)
            uow.connection.execute(
                """INSERT INTO jobs(id,project_id,target_namespace,kind,principal_id,initiated_by_principal_id,arguments_json,
                   definition_ref_json,dedupe_key,state,error_json,created_at,updated_at)
                   VALUES(?,NULL,'global',?,?,?, '{}', '{}', ?, 'failed', '{"code":"boom","message":"Global failure"}', ?, ?)""",
                (job_plat, PROGRAM, worker_id, self.rt.worker.principal_id, job_plat, now, now),
            )
            uow.connection.execute(
                """INSERT INTO signoffs(id,category,execution_job_id,review_scope_kind,review_project_id,proposer_principal_id,proposer_agent_id,
                   operation_name,operation_version,proposal_revision,payload_hash,change_set,preview_json,expected_targets_json,
                   policy_binding_json,affected_scope_json,state,updated_sequence,created_at,updated_at)
                   VALUES(?,'platform_action',?,'global',NULL,?,?,'platform_op',1,1,?,'{}','{"title":"Global platform"}','[]',
                          '{}','{"kind":"global"}','applied',?,?,?)""",
                (sid_plat, job_plat, self.rt.worker.principal_id, self.rt.worker.principal_id, "1" * 64,
                 uow.next_sequence("signoffs"), now, now),
            )

        sync_row = self._signoff_row(sid_sync)
        self.assertEqual(execution_state(sync_row), "applied")
        self.assertEqual(self._sql_execution_state(sid_sync), "applied")
        # Global platform_action matches its global job via IS when execution_json has no state.
        self.assertEqual(self._sql_execution_state(sid_plat), "failed")

        # finish_job leaves platform_action Signoffs untouched (no execution_json overwrite, no note, no platform call).
        with self.rt.database.transaction() as uow:
            job = decode_row(uow.connection.execute("SELECT * FROM jobs WHERE id=?", (job_plat,)).fetchone())
            self.rt.signoffs.finish_job({**job, "state": "succeeded", "error_json": None}, uow)
        plat_after = self._signoff_row(sid_plat)
        self.assertEqual(plat_after["execution_json"], {})
        _, plat_notes = self._signoff_deliveries(sid_plat)
        self.assertEqual(plat_notes, [])

    def test_atomicity_with_job_final_write(self):
        row2, job_id2 = self._propose_and_apply()
        original = self.rt.signoffs.finish_job

        def boom(job_arg, uow):
            raise RuntimeError("simulated signoff write error")

        self.rt.signoffs.finish_job = boom
        try:
            with self.assertRaises(RuntimeError):
                self.bg.run_one(job_id=job_id2)
        finally:
            self.rt.signoffs.finish_job = original

        with self.rt.database.read() as uow:
            j2 = uow.repository("jobs", project_id=None).get(job_id2, required=True)
        self.assertNotIn(j2["state"], {"succeeded", "failed", "cancelled"})
        self.assertEqual(self._signoff_row(row2["id"])["execution_json"], {})


if __name__ == "__main__":
    unittest.main()
