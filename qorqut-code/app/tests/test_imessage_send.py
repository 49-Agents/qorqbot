"""Sending through the real Signoff path with a stand-in for Messages: nothing leaves without the owner's approval, exactly the
approved conversation and text are handed over as arguments, and nothing is ever sent twice."""
from dataclasses import replace
import subprocess
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from imessage_runtime import DANA, GROUP, LEE, TEXT, Env, on

from qorqut.extensions import ExtensionSet
from qorqut.signoffs.chat_sends import NONE
from qorqut.signoffs.ports import PrivateSignoffVisibility
from qorqut_imessage import SEND, sender, store
from qorqut_imessage.extension import IMessage, read_policy, send_policy
from qorqut_imessage.program import ATTEMPTS
from qorqut_operations.background.programs import ProgramPending, ProgramResult
from qorqut_operations.contracts import DomainError, plain

GUID = f"iMessage;-;{DANA}"


class ApprovalTest(unittest.TestCase):
    def setUp(self):
        self.env = Env(self)

    def test_a_proposal_sends_nothing_and_shows_exactly_what_would_be_sent(self):
        row = self.env.propose()
        self.assertEqual((row["state"], self.env.jobs(), self.env.sent), ("pending", [], []))
        change, = row["preview_json"]["changes"]
        self.assertEqual({field["path"]: field["after"] for field in change["fields"]},
                         {"chat_id": DANA, "chat_name": DANA, "text": TEXT})
        facts = [(fact["label"], fact["text"]) for fact in row["preview_json"]["facts"]]
        self.assertEqual(facts, [("Sent as", "iMessage"), ("You wrote here", "Never, as far as known"),
                                 ("They wrote", "Are we still on?")])
        group = self.env.propose(GROUP)["preview_json"]["facts"]
        self.assertIn(("Members", f"{DANA}, {LEE}"), [(fact["label"], fact["text"]) for fact in group])

    def test_only_the_owner_approves_and_a_rejected_message_is_never_sent(self):
        row = self.env.propose()
        for ctx in (self.env.coordinator, self.env.worker):
            self.assertNotEqual(self.env.review(row, "approve", ctx).status, "accepted")
        self.assertEqual(self.env.signoff(row["id"])["state"], "pending")
        self.env.review(row, "reject")
        self.env.rt.signoffs.run_one(row["id"])
        self.assertEqual((self.env.jobs(), self.env.sent), ([], []))

    def test_after_approval_exactly_that_is_sent_once(self):
        for chat_id, guid in ((DANA, GUID), (LEE, f"iMessage;-;{LEE}"), (GROUP, f"iMessage;+;{GROUP}")):
            self.env.sent.clear()
            job = self.env.approve(self.env.propose(chat_id))
            self.assertEqual(self.env.sent, [])
            result = self.env.run(job)
            self.assertIsInstance(result, ProgramResult)
            self.assertEqual((result.data["receipt"]["state"], result.data["receipt"]["chat_id"]), ("accepted", chat_id))
            self.assertEqual(self.env.run(job, attempts=2).data, result.data)
            self.assertEqual(self.env.sent, [(guid, TEXT)])

    def test_a_search_says_what_was_sent_to_a_chat(self):
        extension = IMessage()      # its own rule decides who reads a send card, as on an installation
        extension.operations = self.env.operations
        self.env.rt.signoffs.ports = replace(self.env.rt.signoffs.ports, narrowing=PrivateSignoffVisibility(
            ExtensionSet((extension,)).private_signoffs))
        search = {"action": "chats", "query": DANA}
        self.assertEqual(self.env.ok("imessage_read", search)["chats"][0]["qorqbot_sent"], NONE)
        job = self.env.approve(self.env.propose())
        self.env.run(job)
        with self.env.rt.database.transaction() as uow:
            uow.connection.execute("UPDATE jobs SET state='succeeded' WHERE id=?", (job["id"],))
        self.assertEqual(self.env.ok("imessage_read", search)["chats"][0]["qorqbot_sent"]["count"], 1)
        refused = self.env.refused("imessage_read", {"action": "chats", "about_tasks": ["t"]})
        self.assertIn("about_tasks goes with a chats search", refused["message"])

    def test_the_owners_edit_of_the_text_is_what_is_sent(self):
        row = self.env.propose()
        result = self.env.rt.signoffs.amend(self.env.owner, row["id"], changes={"text": "See you at 8"}, **self.env.binding(row))
        self.assertEqual(result.status, "ok", plain(result.error) if result.error else None)
        row = self.env.signoff(plain(result.data)["signoff"]["id"])
        self.assertEqual((row["state"], self.env.jobs()), ("pending", []))
        self.env.run(self.env.approve(row))
        self.assertEqual(self.env.sent, [(GUID, "See you at 8")])

    def test_what_cannot_be_proposed(self):
        for args, code in (({"chat_id": "+15555559999", "text": "x"}, "not_found"), ({"chat_id": DANA, "text": " "}, "validation_error"),
                           ({"chat_id": DANA, "text": "a\0b"}, "validation_error"), ({"chat_id": DANA, "text": "é" * 8193}, "validation_error"),
                           ({"chat_id": DANA}, "validation_error"), ({"chat_id": DANA, "text": "x", "file": "y"}, "validation_error")):
            self.assertEqual(self.env.refused(SEND, args)["code"], code, args)
        self.env.rule(DANA, "hidden")
        self.assertEqual(self.env.refused(SEND, {"chat_id": DANA, "text": "x"})["code"], "not_found")
        self.env.rule(DANA, "send_only")
        self.assertNotIn("still on", str(self.env.propose()["preview_json"]))
        self.assertEqual(self.env.refused(SEND, {"chat_id": LEE, "text": "x"}, self.env.worker)["code"], "policy_denied")
        self.env.policy.granted = False
        self.assertEqual(self.env.refused(SEND, {"chat_id": LEE, "text": "x"})["code"], "policy_denied")

    def test_the_policy_never_lets_a_message_out_without_a_signoff(self):
        for mode, expected in ((None, "deny"), ("deny", "deny"), ("signoff", "signoff"), ("allow", "signoff")):
            overrides = {} if mode is None else {SEND: mode}
            self.assertEqual(send_policy(SEND, {}, overrides, None, role_id="ordubashy", scope="global", resolve=None).mode, expected)
            self.assertEqual(send_policy(SEND, {}, overrides, None, role_id="session", scope="global", resolve=None).mode, "deny")
            self.assertEqual(send_policy(SEND, {}, overrides, None, role_id="ordubashy", scope="project", resolve=None).mode, "deny")
        self.assertEqual(read_policy("imessage_read", {}, {}, None, role_id="session", scope="global", resolve=None).mode, "deny")


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        self.env = Env(self)
        self.job = self.env.approve(self.env.propose())

    def failure(self, attempts=1):
        with self.assertRaises(DomainError) as raised:
            self.env.run(self.job, attempts)
        return raised.exception

    def test_a_message_still_going_out_is_only_looked_for(self):
        self.env.outcome = {"is_sent": 0}
        self.assertIsInstance(self.env.run(self.job), ProgramPending)
        self.assertIsInstance(self.env.run(self.job, 2), ProgramPending)
        self.env.db.run("UPDATE message SET is_sent = 1 WHERE is_from_me = 1")
        self.assertIsInstance(self.env.run(self.job, 3), ProgramResult)
        self.assertEqual(len(self.env.sent), 1)

    def test_an_unknown_outcome_ends_unconfirmed_and_the_next_proposal_says_so(self):
        self.env.outcome = None
        for attempt in range(1, ATTEMPTS):
            self.assertIsInstance(self.env.run(self.job, attempt), ProgramPending)
        self.assertEqual(self.failure(ATTEMPTS).code, "external_unconfirmed")
        self.assertEqual(len(self.env.sent), 1)

    def test_a_crash_after_the_intent_never_sends_again(self):
        self.env.outcome = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.env.run(self.job)
        self.env.outcome = {}
        self.assertIsInstance(self.env.run(self.job, 1), ProgramPending)
        self.assertEqual(self.env.sent, [])

    def test_a_message_messages_marks_not_delivered_fails(self):
        self.env.outcome = {"is_sent": 0, "error": 22}
        self.assertIsInstance(self.env.run(self.job), ProgramPending)
        self.assertEqual(self.failure(ATTEMPTS).code, "external_failed")

    def test_the_same_text_sent_before_or_elsewhere_is_no_proof(self):
        self.env.db.message(self.env.dana, TEXT)
        self.env.outcome = None
        self.env.run(self.job)
        self.env.db.message(self.env.lee, TEXT)
        self.env.db.message(self.env.dana, "another")
        self.assertIsInstance(self.env.run(self.job, 2), ProgramPending)

    def test_a_missing_permission_is_said_and_nothing_was_sent(self):
        self.env.outcome = DomainError("operation_unavailable", sender.NEEDS_AUTOMATION + " Nothing was sent.")
        problem = self.failure()
        self.assertEqual(problem.code, "operation_unavailable")
        self.assertIn("Automation", problem.message)

    def test_what_changed_since_the_approval_stops_the_send(self):
        self.env.rule(DANA, "hidden")
        self.assertEqual(self.failure().code, "not_found")
        store.forget(self.env.root)
        self.assertEqual(self.failure().code, "operation_unavailable")
        self.assertEqual(self.env.sent, [])

    def test_a_job_that_is_not_the_approved_one_is_refused(self):
        for changed in ({"text": "something else"}, {"chat_id": LEE}):
            with self.assertRaises(DomainError) as raised:
                self.env.run(self.job, **changed)
            self.assertIn(raised.exception.code, ("forbidden", "invalid_plan"))
        self.assertEqual(self.env.sent, [])


class OsascriptTest(unittest.TestCase):
    """The one place that starts a program; the program itself is a stand-in here."""

    def setUp(self):
        on(self)

    def call(self, function, *args, code=0, stderr=b"", raises=None):
        with mock.patch.object(sender.subprocess, "run", side_effect=raises,
                               return_value=NS(returncode=code, stderr=stderr)) as run:
            try:
                return function(*args), run
            except DomainError as problem:
                return problem, run

    def test_the_recipient_and_the_text_are_arguments_and_never_script(self):
        text = "-e \"\nend tell\ndo shell script \"id\" `x` $HOME \\"
        done, run = self.call(sender.send, GUID, text)
        self.assertTrue(done)
        (argv,), options = run.call_args
        self.assertEqual(argv, ["/usr/bin/osascript", "-e", sender.SEND, GUID, text])
        self.assertNotIn("shell", options)
        self.assertEqual(run.call_count, 1)

    def test_a_refusal_says_nothing_was_sent_and_anything_else_is_unknown(self):
        for number, code, word in ((-1743, "operation_unavailable", "Automation"), (-1728, "not_found", "conversation"),
                                   (-600, "operation_unavailable", "opened")):
            problem, _ = self.call(sender.send, GUID, "x", code=1, stderr=b"61:80: execution error: words (%d)\n" % number)
            self.assertEqual((problem.code, problem.message.endswith("Nothing was sent.")), (code, True))
            self.assertIn(word, problem.message)
        problem, _ = self.call(sender.send, GUID, "x", raises=FileNotFoundError())
        self.assertEqual(problem.code, "operation_unavailable")
        for unknown in (dict(code=1, stderr=b"execution error: AppleEvent timed out. (-1712)"), dict(code=-9),
                        dict(raises=subprocess.TimeoutExpired("osascript", 45))):
            self.assertIs(self.call(sender.send, GUID, "x", **unknown)[0], False)

    def test_the_permission_check_sends_nothing(self):
        done, run = self.call(sender.check)
        self.assertIsNone(done)
        self.assertEqual(run.call_args[0][0], ["/usr/bin/osascript", "-e", sender.CHECK])
        self.assertNotIn("send", sender.CHECK)
        problem, _ = self.call(sender.check, code=1, stderr=b"error: Not authorized to send Apple events to Messages. (-1743)")
        self.assertEqual(problem.message, sender.NEEDS_AUTOMATION)
        self.assertEqual(self.call(sender.check, raises=subprocess.TimeoutExpired("osascript", 45))[0].message, sender.NOT_ANSWERED)

    def test_no_program_is_started_on_another_system(self):
        on(self, "linux")
        problem, run = self.call(sender.send, GUID, "x")
        self.assertEqual((problem.code, run.call_count), ("operation_unavailable", 0))


if __name__ == "__main__":
    unittest.main()
