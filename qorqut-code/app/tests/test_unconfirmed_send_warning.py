"""A message whose identical earlier send was never confirmed is proposed with a warning on its Signoff.

The real Signoff path with a fake Slack; the other channels' stored jobs are given to the shared check directly."""
import sys
from pathlib import Path
import unittest

from qorqut_operations.background.programs import ProgramPending, ProgramResult
from qorqut_operations.contracts import DomainError, new_id

sys.path.insert(0, str(Path(__file__).resolve().parent))
from slack_runtime import TEXT, Env  # noqa: E402

from qorqut.background.unconfirmed_send import unconfirmed_send_fields  # noqa: E402
from qorqut.composition import public_ids  # noqa: E402


def fields(row):
    return {f["path"]: f["after"] for f in row["preview_json"]["changes"][0]["fields"]}


class SlackSignoffTest(unittest.TestCase):
    def test_a_lost_send_is_warned_about_and_can_be_approved_again(self):
        env = Env(self)
        first = env.propose()
        self.assertNotIn("send_warning", fields(first))
        job = env.approve(first)
        self.assertNotIn("send_warning", fields(env.propose()))          # approved, not dispatched yet
        env.world["failures"]["post"] = DomainError("operation_unavailable", "lost", retryable=True)
        self.assertIsInstance(env.run(job), ProgramPending)
        env.world["failures"].clear()

        again = env.propose()
        with env.rt.database.read() as uow:
            name = public_ids.names(uow, [("record", first["id"])])[first["id"]]
        approved = env.job(job["id"])["created_at"][:16].replace("T", " ")
        self.assertEqual(fields(again)["send_warning"],
                         f"An identical message may already have been sent: the result of Signoff {name}, approved at "
                         f"{approved} UTC, was never confirmed, and when this was proposed it was not confirmed yet and "
                         "still being checked.")
        self.assertNotIn("send_warning", fields(env.propose(text="Another message")))
        second = env.approve(again)
        self.assertIsInstance(env.run(second), ProgramResult)
        self.assertEqual(env.world["posted"], [("C100", TEXT, None)])


class StoredJobTest(unittest.TestCase):
    def setUp(self):
        self.env = env = Env(self)
        self.signoff = env.propose()
        self.job = env.approve(self.signoff)

    def store(self, program, arguments, *, result=None, **changes):
        """One dispatched job of ``program`` with its applied Signoff, copied from the approved Slack pair."""
        identity = new_id()
        with self.env.rt.database.transaction() as uow:
            job = {**self.env.job(self.job["id"]), "id": identity, "dedupe_key": identity, "kind": program,
                   "arguments_json": arguments, "result_json": result or {"dispatch_intent": {}}, **changes}
            uow.repository("jobs", project_id=None).insert(job)
            signoff = {**self.env.signoff(self.signoff["id"]), "id": new_id(), "apply_result_json": {"data": {"job_id": identity}},
                       "updated_sequence": uow.next_sequence("signoffs")}
            uow.repository("signoffs", project_id=signoff["review_project_id"]).insert(signoff)

    def warning(self, program, job):
        with self.env.rt.database.transaction() as uow:
            found = unconfirmed_send_fields(uow, program, job)
        return found[0].after if found else None

    def test_each_channel_matches_its_stored_job(self):
        whatsapp = {"scope": "global", "account_ref": "a", "chat_id": "c", "text": "hello"}
        media = {"scope": "global", "account_ref": "a", "chat_id": "c", "caption": "",
                 "file": {"sha256": "0" * 64, "name": "a.pdf", "kind": "document", "mime": "application/pdf", "size": 1}}
        mail = {"identity_id": "i", "from_address": "me@example.com", "to": ["a@example.com", "b@example.com"],
                "subject": "Hello", "body": "Text"}
        for program, stored, proposed, other in (
                ("whatsapp.send", whatsapp, whatsapp, {**whatsapp, "chat_id": "d"}),
                ("whatsapp.send", media, media, {**media, "caption": "new"}),
                *((program, {"scope": "global", "account_id": "m", "operation": operation, "arguments": mail},
                   {"scope": "global", "account_id": "m", "operation": operation,
                    "arguments": {**mail, "account_id": "m", "to": mail["to"][::-1], "cc": []}},
                   {"scope": "global", "account_id": "m", "operation": operation, "arguments": {**mail, "body": "New"}})
                  for program, operation in (("google.mutation", "google_send"), ("fastmail.mutation", "fastmail_send")))):
            with self.subTest(program=program, job=stored):
                self.assertIsNone(self.warning(program, proposed))
                self.store(program, stored)
                self.assertIn("still being checked", self.warning(program, proposed))
                self.assertIsNone(self.warning(program, other))

    def test_only_a_proven_refusal_or_no_dispatch_is_silent(self):
        def case(text, **job):
            args = {"scope": "global", "account_ref": "a", "chat_id": "c", "text": text}
            self.store("whatsapp.send", args, **job)
            return self.warning("whatsapp.send", args)

        def failed(code, attempts=1, message="x"):
            return {"state": "failed", "attempts": attempts, "error_json": {"code": code, "message": message}}

        self.assertIsNone(case("never dispatched", result={"note": 1}))
        self.assertIsNone(case("succeeded", state="succeeded"))
        self.assertIsNone(case("rejected", **failed("external_failed", attempts=3)))
        self.assertIsNone(case("refused", **failed("forbidden")))
        self.assertIsNone(case("slack", **failed("slack_error", message="Slack refused the request (is_archived)")))
        for text, job in (("unconfirmed", failed("external_unconfirmed", attempts=8)),
                          ("lookup", failed("forbidden", attempts=2)),
                          ("unreadable", failed("slack_error", message="Slack answered HTTP 200 with an unreadable reply")),
                          ("unsure", failed("slack_error", message="Slack refused the request (fatal_error)"))):
            with self.subTest(text):
                self.assertIn("not confirmed after checking", case(text, **job))


if __name__ == "__main__":
    unittest.main()
