"""``watcher_report_send`` checks every item against the records before anything is written, as the seeded Watcher sends it.

The installation is the one of ``test_watcher_together``, with the real engine and policy resolver. The Tasks, messages,
sessions, receipts and Trace events are made-up rows written to the stores.
"""
import json
import unittest
from datetime import datetime, timedelta, timezone

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import InvocationOptions, OperationResult, Principal, new_id, plain
from qorqut_operations.records import public_ids
from qorqut_operations.storage.receipts import IdempotencyReceipts

from qorqut.trace import records, store
from qorqut.watcher.checks import ASK_FIRST, REFUSAL_MAX, REFUSED, refusal_message
from qorqut.watcher.schema import ITEMS
from qorqut.watcher.window import window_receipt

import test_watcher_asks as asks_fixture
from test_watcher_together import seeded_installation


def at(**offset) -> str:
    return (datetime.now(timezone.utc) + timedelta(**offset)).isoformat(timespec="microseconds").replace("+00:00", "Z")


def item(kind, record, **more):
    return {"kind": kind, "text": "Something waits.", "evidence": 'note: "Something waits."', "record": record, **more}


class WatcherChecks(unittest.TestCase):
    card = asks_fixture.WatcherAsks.card
    outcome = asks_fixture.WatcherAsks.outcome

    @classmethod
    def setUpClass(cls):
        cls.runtime, cls.database, created, close = seeded_installation()
        cls.addClassCleanup(close)
        agents = created["agents"]
        cls.watcher, cls.ordubashy, cls.other = agents["watcher"], agents["ordubashy"], agents["learning-applier"]
        with cls.database.read() as uow:
            cls.owner = uow.repository("installation").get("service")["owner_principal_id"]

    def setUp(self):
        """One running run over the last 8 hours."""
        self.run_row = {"id": new_id(), "state": "running", "slot": at(), "window_start": at(hours=-8),
                        "window_end": at(), "agent_id": self.watcher, "conversation_id": None, "attempts": 1,
                        "queued_at": at(), "started_at": at(), "seen_at": None, "finished_at": None, "result_json": None}
        with self.database.transaction() as uow:
            uow.connection.execute("UPDATE watcher_runs SET state='abandoned' WHERE state='running'")
            uow.repository("watcher_runs").insert(self.run_row)

    # ----- fixtures --------------------------------------------------------------------------------------------------

    def task(self, title, *, status="open", hours=30, workers=()):
        """A Task whose last change is ``hours`` old; 30 puts its 24th quiet hour inside the window."""
        identity = new_id()
        with self.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO tasks(project_id,id,title,status,worker_ids_json,created_by,created_at,updated_at) "
                "VALUES(NULL,?,?,?,?,?,?,?)", (identity, title, status, json.dumps(list(workers)), self.ordubashy,
                                                at(hours=-hours), at(hours=-hours)))
        return identity

    def request(self, text):
        """A message of the owner to Ordubashy in the Trace."""
        identity = f"db:telegram_messages#{new_id()}"
        row = records.make_event(identity, "telegram_in", "", at(hours=-4), "owner", "A request",
                                 target=f"agent:{self.ordubashy}", agent_id=self.ordubashy, body=text, searchable=True)
        connection = store.open_trace(self.runtime.paths.instance_root)
        try:
            store.upsert(connection, [row])
        finally:
            connection.close()
        return row["id"]

    def message(self, sender, recipient, *, minutes, body="Which one?"):
        """A direct message and its inbox event. Returns ``(message id, event id)``."""
        identity, sent = new_id(), at(minutes=-minutes)
        with self.database.transaction() as uow:
            event = uow.connection.execute(
                "INSERT INTO inbox_events(project_id,source_type,source_id,actor_id,event_type,summary,created_at) "
                "VALUES(NULL,'agent_messages',?,?,'direct_message',?,?)", (identity, sender, body, sent)).lastrowid
            uow.connection.execute(
                "INSERT INTO agent_messages(id,event_id,project_id,sender_id,recipient_id,reply_to,thread_id,body,"
                "created_at,current_sender_id,current_recipient_id) VALUES(?,?,NULL,?,?,NULL,?,?,?,?,?)",
                (identity, event, sender, recipient, identity, body, sent, sender, recipient))
        return identity, event

    def session(self, state="running"):
        """An agent that is a session of Ordubashy's."""
        identity = new_id()
        with self.database.transaction() as uow:
            uow.repository("principals").insert({"id": identity, "kind": "agent", "display_name": "Helper", "active": True})
            uow.repository("agent_profiles", project_id=None).insert({
                "agent_id": identity, "principal_id": identity, "name": "session-" + identity[:8],
                "workspace": "/sessions/" + identity, "status": "active", "profile_json": {}})
            uow.connection.execute(
                "INSERT INTO sessions(id,type,title,manager_id,state,task_ids_json,arguments_json,toolkits_json,client,"
                "model,folder,created_at,ended_at) VALUES(?,'general','Helper',?,?,'[]','{}','[]','claude','m','/s',?,?)",
                (identity, self.ordubashy, state, at(hours=-7), at(hours=-1) if state in ("ended", "crashed") else None))
        return identity

    def invoke(self, operation, arguments, *, write=False):
        context = self.runtime.agent_context(Principal(self.watcher, "agent"))
        options = InvocationOptions(idempotency_key=new_id() if write else None)
        arguments = {"scope": "global", **arguments}
        if not write:
            return self.runtime.application.invoke(context, operation, arguments, options)
        with self.runtime.owned_preparation():
            return self.runtime.application.invoke(context, operation, arguments, options)

    def ok(self, operation, arguments):
        result = self.invoke(operation, arguments)
        self.assertEqual(result.status, "ok", plain(result.error) if result.error else "")
        return plain(result.data)

    def report(self, *items):
        return self.invoke("watcher_report_send", {"items": list(items), "summary": "One watch.",
                                                   "window_receipt": window_receipt(self.run_row)}, write=True)

    def waiting(self, record):
        """An item for an agent's message, with what ``watcher_ask_check`` returns for it."""
        receipt = self.ok("watcher_ask_check", {"record": record})["check_receipt"]
        return item("someone_waiting", record, check_receipt=receipt)

    def refused(self, *items) -> str:
        result = self.report(*items)
        self.assertEqual((result.status, result.error and result.error["code"]), ("error", "validation_error"))
        return result.error["message"]

    def accepted(self, *items) -> dict:
        """Sends the report and returns what the finished run keeps of it."""
        result = self.report(*items)
        self.assertEqual(result.status, "ok", plain(result.error) if result.error else "")
        state, kept = self.state()
        self.assertEqual(state, "done")
        return kept

    def state(self):
        with self.database.read() as uow:
            row = uow.repository("watcher_runs").get(self.run_row["id"])
        return row["state"], row["result_json"]

    def written(self):
        with self.database.read() as uow:
            return [uow.connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in (ITEMS, "agent_messages", "inbox_events")]

    # ----- the tests -------------------------------------------------------------------------------------------------

    def test_one_item_that_does_not_hold_refuses_the_report_and_the_good_item_alone_is_accepted(self):
        own = self.task("Water the plants.", workers=[self.owner])
        unchecked = self.request("Send the figures to the supplier.")
        answered, _ = self.message(self.other, self.ordubashy, minutes=180)
        self.message(self.ordubashy, self.other, minutes=170)
        self.task("Renew the domain.")
        quiet, = [row["id"] for row in self.ok("watcher_stalled_list", {})["items"] if row["title"] == "Renew the domain."]
        before = self.written()

        said = self.refused(item("stalled_work", own), item("unrecorded_ask", unchecked),
                            item("someone_waiting", answered), item("stalled_work", quiet))

        self.assertTrue(said.startswith(REFUSED), said)
        self.assertIn(f"Item 1 (record {own}): It is the owner's own to-do.", said)
        self.assertIn(f"Item 2 (record {unchecked}): {ASK_FIRST}.", said)
        self.assertIn(f"Item 3 (record {answered}): Ordubashy sent that agent a message after it, at ", said)
        self.assertNotIn("Item 4", said)
        self.assertEqual((self.state(), self.written()), (("running", None), before))
        self.assertEqual(self.accepted(item("stalled_work", quiet))["records"], [quiet])

    def test_a_checked_request_an_open_question_and_a_listed_promise_are_accepted(self):
        asked = self.request("Book the room for the review.")
        receipt = self.ok("watcher_ask_check", {"record": asked})["check_receipt"]
        waiting, _ = self.message(self.other, self.ordubashy, minutes=150)
        closed = self.task("Ship the sample.", hours=1)
        with self.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO task_outcomes(id,task_id,outcome_key,description,source_ref,evidence_key,"
                "evidence_requirement,next_actor_id,next_check_at,created_by,created_at,updated_at) "
                "VALUES(?,?,'sample','The sample arrived.','note','proof','A receipt',?,?,?,?,?)",
                (new_id(), closed, self.ordubashy, at(hours=1), self.ordubashy, at(hours=-2), at(hours=-2)))
            # A state the guards refuse today: a Task closed while its outcome is unsettled.
            guard, = uow.connection.execute(
                "SELECT sql FROM sqlite_master WHERE name='tasks_required_outcomes_update'").fetchone()
            uow.connection.execute("DROP TRIGGER tasks_required_outcomes_update")
            uow.connection.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (closed,))
            uow.connection.execute(guard)
        row, = self.ok("watcher_promises_list", {})["items"]

        kept = self.accepted(item("unrecorded_ask", asked, check_receipt=receipt), self.waiting(waiting),
                             item("unrecorded_ask", row["task_id"]))

        self.assertEqual(kept["records"], [asked, waiting, row["task_id"]])

    def test_an_ask_that_names_a_task_closed_as_done_after_it_does_not_hold(self):
        asked = self.request("Send the deposit back to the tenant.")
        receipt = self.ok("watcher_ask_check", {"record": asked})["check_receipt"]
        done = self.task("Return the deposit.", status="done", hours=1)
        # None of these shows the request was done: still open, no result, closed before it, a result still open.
        still_open = self.task("Chase the deposit.")
        no_result = self.task("Note the deposit.", status="done", hours=1)
        earlier = self.task("Collect the deposit.", status="done", hours=6)
        unsettled = self.task("Confirm the deposit.", status="done", hours=1)
        for identity, state in ((done, "satisfied"), (still_open, "open"), (earlier, "satisfied"), (unsettled, "open")):
            self.outcome(identity, state)
        with self.database.transaction() as uow:
            shown = {identity: public_ids.public_id(uow.connection, "task", identity)
                     for identity in (done, still_open, no_result, earlier, unsettled)}

        def ask(*names):
            return {**item("unrecorded_ask", asked, check_receipt=receipt),
                    "evidence": f"tasks {', '.join(shown[name] for name in names)}"}

        others = ask(still_open, no_result, earlier, unsettled)
        said = self.refused(others, ask(still_open, done))

        self.assertIn(f"Item 2 (record {asked}): Task {shown[done]}, which it names, was closed as done after the "
                      "request, with its results settled.", said)
        self.assertNotIn("Item 1", said)
        self.accepted(others)

    def test_a_message_that_waits_for_no_one_is_refused(self):
        late, _ = self.message(self.other, self.ordubashy, minutes=30)
        finished = self.session()
        done, event = self.message(finished, self.ordubashy, minutes=200)
        with self.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO session_updates(id,session_id,kind,text,event_id,created_at) VALUES(?,?,'done','Done.',?,?)",
                (new_id(), finished, event, at(minutes=-200)))
        told = self.session()
        sent_to, _ = self.message(told, self.ordubashy, minutes=190)
        with self.database.transaction() as uow:
            IdempotencyReceipts(uow).save(self.ordubashy, "global", "sessions_send", new_id(), "0" * 64,
                                          OperationResult.ok({"session_id": told, "state": "running", "reopened": False}))
        ended, _ = self.message(self.session("ended"), self.ordubashy, minutes=180)
        crashed, _ = self.message(self.session("crashed"), self.ordubashy, minutes=170)

        still = self.waiting(crashed)

        said = self.refused(*(item("someone_waiting", record) for record in (late, done, sent_to, ended)), still)

        for position, record, reason in (
                (1, late, "less than 2 hours before the end of your window"),
                (2, done, "It is the done report of a session"),
                (3, sent_to, "Ordubashy sent to that session after it"),
                (4, ended, "That session ended at")):
            self.assertRegex(said, f"Item {position} \\(record {record}\\): [^(]*{reason}")
        self.assertNotIn(crashed, said)
        self.accepted(still)

    def test_what_was_done_without_a_word_back_is_checked_before_it_is_reported(self):
        words = "Send the signed quote to the supplier."
        asked, _ = self.message(self.other, self.ordubashy, minutes=180, body=words)
        with self.database.transaction() as uow:
            shown = public_ids.public_id(uow.connection, "record", asked)
        self.card("Send the signed quote", minutes=179)

        found = self.ok("watcher_ask_check", {"record": shown})

        self.assertEqual(found["message"]["text"], words)
        self.assertEqual([(card["title"], card["delivery"]) for card in found["cards"]],
                         [("Send the signed quote", "delivered")])
        self.assertEqual(self.ok("watcher_ask_check", {"record": asked})["check_receipt"], found["check_receipt"])
        self.assertIn(f"Item 1 (record {shown}): {ASK_FIRST}.", self.refused(item("someone_waiting", shown)))
        self.accepted(item("someone_waiting", shown, check_receipt=found["check_receipt"]))

    def test_an_empty_report_is_accepted(self):
        self.assertEqual(self.accepted()["records"], [])

    def test_a_long_refusal_keeps_the_instruction_and_says_how_many_are_left_out(self):
        message = refusal_message([(position, new_id(), ASK_FIRST * 2) for position in range(1, 13)])
        shown = message.count(" (record ")
        self.assertTrue(message.startswith(REFUSED))
        self.assertLessEqual(len(message), REFUSAL_MAX)
        self.assertTrue(message.endswith(f" and {12 - shown} more"), message)


if __name__ == "__main__":
    unittest.main()
