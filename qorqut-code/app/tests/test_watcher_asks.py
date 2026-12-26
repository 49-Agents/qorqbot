"""``watcher_ask_check``: what the records show about a request of the owner, as the seeded Watcher asks it.

The installation is the one of ``test_watcher_together``, with the real engine and policy resolver. The cards, Tasks,
reminders, messages and Trace events are made-up rows written to the stores.
"""
import json
import unittest
from datetime import datetime, timedelta, timezone

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import Principal, new_id, plain

from qorqut.trace import records, store
from qorqut.trace.tools import Trace
from qorqut.watcher.asks import Asks, about, check_receipt
from qorqut.watcher.window import Window

from test_watcher_together import seeded_installation


# Where the records producer reads the owner's events from; it keeps their words under a summary line.
RECORDS = {"telegram_in": "db:telegram_messages", "signoff_answered": "db:signoffs", "signoff_note": "db:signoff_notes"}


def at(**offset) -> str:
    return (datetime.now(timezone.utc) + timedelta(**offset)).isoformat(timespec="microseconds").replace("+00:00", "Z")


class WatcherAsks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime, cls.database, created, close = seeded_installation()
        cls.addClassCleanup(close)
        agents = created["agents"]
        cls.watcher, cls.ordubashy, cls.other = agents["watcher"], agents["ordubashy"], agents["learning-applier"]
        cls.run_row = {"id": new_id(), "state": "running", "slot": at(), "window_start": at(hours=-6), "window_end": at(),
                       "agent_id": cls.watcher, "conversation_id": None, "attempts": 1, "queued_at": at(),
                       "started_at": at(), "seen_at": None, "finished_at": None, "result_json": None}
        with cls.database.transaction() as uow:
            uow.repository("watcher_runs").insert(cls.run_row)
        cls.number = 0

    # ----- fixtures --------------------------------------------------------------------------------------------------

    def trace(self, rows):
        connection = store.open_trace(self.runtime.paths.instance_root)
        try:
            store.upsert(connection, rows)
        finally:
            connection.close()

    def row(self, kind, text, *, minutes, actor=None, refs=None):
        """One Trace event: the owner's to Ordubashy, or Ordubashy's own."""
        type(self).number += 1
        own = kind not in ("owner_message", *RECORDS)
        if kind in RECORDS:
            return records.make_event(f"{RECORDS[kind]}#{self.number}", kind, "", at(minutes=-minutes), "owner",
                                      f"Summary of {kind}", target=f"agent:{self.ordubashy}", agent_id=self.ordubashy,
                                      body=text, searchable=True, refs=refs)
        source = f"archive:claude/asks#{self.number}+1"
        return {"ts": at(minutes=-minutes), "actor": actor or (f"agent:{self.ordubashy}" if own else "owner"),
                "target": None if own else f"agent:{self.ordubashy}", "agent_id": self.ordubashy, "kind": kind,
                "summary": text, "text": text, "source": source, "producer": "transcript", "refs": refs or {},
                "id": store.event_id(source, kind)}

    def event(self, kind, text, **values):
        row = self.row(kind, text, **values)
        self.trace([row])
        return row["id"]

    def card(self, title, *, minutes, fields=None, execution="completed", operation="fastmail_send", state="applied",
             form=None, decision=None, identity=None):
        identity = identity or new_id()
        preview = {"title": title, "changes": [{"fields": [{"path": path, "after": value}
                                                             for path, value in (fields or {}).items()]}]}
        if form:
            preview["input"] = form
        with self.database.transaction() as uow:
            uow.repository("signoffs", project_id=None).insert({
                "id": identity, "category": "input_request" if form else "internal_change", "request_key": identity,
                "review_scope_kind": "global", "proposer_principal_id": self.ordubashy,
                "proposer_agent_id": self.ordubashy, "initiated_by_principal_id": None, "operation_name": operation,
                "operation_version": 1, "proposal_revision": 1, "payload_hash": "0" * 64, "change_set": b"x",
                "preview_json": preview, "expected_targets_json": [], "affected_scope_json": {"kind": "global"},
                "policy_binding_json": {"operations": {operation: {"binding": {"global_capability": "read_global_context"}}}},
                "state": state, "updated_sequence": uow.next_sequence("signoffs"), "created_at": at(minutes=-minutes),
                "decision_json": decision or ({"kind": "approve", "at": at(minutes=-minutes + 1)} if state != "pending" else None),
                "execution_json": {"state": execution, "job_id": "job-" + identity} if execution else {}})
        return identity

    def task(self, title, *, status="open", changed=0, next_step="", snoozed_until=None):
        identity = new_id()
        with self.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO tasks(project_id,id,title,status,fields_json,created_by,created_at,updated_at,snoozed_until) "
                "VALUES(NULL,?,?,?,?,?,?,?,?)", (identity, title, status, json.dumps({"$task": {"next_step": next_step}}),
                                                self.ordubashy, at(minutes=-changed), at(minutes=-changed), snoozed_until))
        return identity

    def outcome(self, task_id, state):
        """One outcome of a Task in ``state``, written past the guards that keep a live store from holding it so."""
        with self.database.transaction() as uow:
            guards = uow.connection.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND (name LIKE 'task_outcomes%' "
                "OR name LIKE 'tasks_required_outcomes%')").fetchall()
            for guard in guards:
                uow.connection.execute(f"DROP TRIGGER {guard['name']}")
            identity = new_id()
            uow.connection.execute(
                "INSERT INTO task_outcomes(id,task_id,outcome_key,description,source_ref,evidence_key,"
                "evidence_requirement,state,next_actor_id,next_check_at,created_by,created_at,updated_at) "
                "VALUES(?,?,?,'It arrived.','note','proof','A receipt',?,?,?,?,?,?)",
                (identity, task_id, identity, state, self.ordubashy, at(hours=1), self.ordubashy, at(), at()))
            for guard in guards:
                uow.connection.execute(guard["sql"])

    def reminder(self, text, *, open_occurrence=False):
        identity = new_id()
        with self.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO schedules(id,revision,scope,name,created_by,created_at,updated_by,updated_at,when_json,"
                "occurrence_count,next_at,action_kind,action_ref_json,status) "
                "VALUES(?,1,'global','x',?,?,?,?,?,0,?,'message',?,'active')",
                (identity, self.ordubashy, at(), self.ordubashy, at(), json.dumps({"kind": "once", "at": at(days=2)}),
                 None if open_occurrence else at(days=2), json.dumps({"reminder_id": identity})))
            uow.connection.execute(
                "INSERT INTO reminders(id,creator_id,authority_principal_id,recipient_id,text,current_occurrence_id,created_at) "
                "VALUES(?,?,?,?,?,?,?)", (identity, self.ordubashy, self.ordubashy, self.ordubashy, text,
                                          new_id() if open_occurrence else None, at()))
        return identity

    def call(self, tool, summary, *, minutes, agent=None, source=None, kind="tool_call", status="ok", task_id=None):
        """One tool call of Ordubashy's (or of ``agent``'s) in the Trace."""
        refs = {"tool": tool, "server": "qorqut", "status": status, **({"task_id": task_id} if task_id else {})}
        row = self.row(kind, summary, minutes=minutes, refs=refs)
        row.update({"agent_id": agent or self.ordubashy, "actor": f"agent:{agent or self.ordubashy}",
                    "source": source or row["source"]})
        self.trace([row])

    def message(self, body, *, minutes):
        identity = new_id()
        with self.database.transaction() as uow:
            event = uow.connection.execute(
                "INSERT INTO inbox_events(project_id,source_type,source_id,actor_id,event_type,summary,created_at) "
                "VALUES(NULL,'agent_messages',?,?,'direct_message',?,?)",
                (identity, self.ordubashy, body, at(minutes=-minutes))).lastrowid
            uow.connection.execute(
                "INSERT INTO agent_messages(id,event_id,project_id,sender_id,recipient_id,reply_to,thread_id,body,"
                "created_at,current_sender_id,current_recipient_id) VALUES(?,?,NULL,?,?,NULL,?,?,?,?,?)",
                (identity, event, self.ordubashy, self.other, identity, body, at(minutes=-minutes), self.ordubashy,
                 self.other))

    def invoke(self, event_id):
        context = self.runtime.agent_context(Principal(self.watcher, "agent"))
        return self.runtime.application.invoke(context, "watcher_ask_check", {"scope": "global", "record": event_id})

    def check(self, event_id):
        result = self.invoke(event_id)
        self.assertEqual(result.status, "ok", plain(result.error) if result.error else "")
        return plain(result.data)

    def named(self, identities):
        """The ids the answer shows for these records."""
        with self.database.read() as uow:
            found = dict(uow.connection.execute("SELECT target,id FROM public_ids").fetchall())
        return [found.get(identity, identity) for identity in identities]

    # ----- the tests -------------------------------------------------------------------------------------------------

    def test_sends_that_went_out_show_delivered_whatever_a_later_message_says(self):
        request = self.event("owner_message", "Send the quote to Marisela Quintero and both suppliers.", minutes=200)
        sent = [self.card("Send email", minutes=199.8, fields={"account_id": "account-77", "to": [address],
                                                               "subject": "Quote", "body": "The figures\nare attached."})
                for address in ("marisela@example.com", "first@example.org", "second@example.org")]
        bounced = self.card("Send email", minutes=190, execution="failed")
        # Later cards: one that names the person in a field, a newer one that shares more, and one about something else.
        weak = self.card("Send email", minutes=100, fields={"to": ["marisela@example.com"]}, execution=None,
                         state="pending")
        strong = self.card("Send email", minutes=80, fields={"body": "For Marisela Quintero: the quote"},
                           execution=None, state="pending")
        self.card("Send email", minutes=90, fields={"to": ["nobody@example.net"], "subject": "Parking"})
        # A card of an extension that is not installed is hidden from the Watcher.
        self.card("Send email", minutes=199, operation="slack_send")
        self.message("Please ring the two suppliers about it.", minutes=195)
        claim = self.event("assistant_text", "The message to Marisela was never sent.", minutes=60)

        found = self.check(request)

        self.assertEqual([card["id"] for card in found["cards"]], self.named([*sent, bounced, strong, weak]))
        self.assertEqual([card.get("delivery") for card in found["cards"]],
                         ["delivered", "delivered", "delivered", "failed", None, None])
        self.assertEqual([card["state"] for card in found["cards"]], ["applied"] * 4 + ["pending"] * 2)
        self.assertEqual(found["cards"][0]["about"], "marisela@example.com · Quote · The figures are attached.")
        self.assertEqual([entry["event_id"] for entry in found["mentions"]], [claim])
        line, = found["done"]
        self.assertIn("Please ring the two suppliers about it.", line)
        self.assertEqual(found["message"]["text"], "Send the quote to Marisela Quintero and both suppliers.")

        def shown(**fields):
            return {"changes": [{"fields": [{"path": path, "after": value} for path, value in fields.items()]}]}

        # A chat shows by its name, and by its id only when it has none; a card that sends nothing has no ``about``.
        self.assertEqual(about(shown(chat_id="123@g.us", chat_name="Depot crew", text="On my way")),
                         "Depot crew · On my way")
        self.assertEqual(about(shown(conversation_id="C042", conversation_name="(not available)", text="Hello")),
                         "C042 · Hello")
        self.assertIsNone(about(shown(title="Renew the lease")))

    def test_of_many_later_cards_the_best_matches_show_twenty_in_all(self):
        request = self.event("owner_message", "Find the Fitzgerald harbour survey.", minutes=260)
        at_once = self.card("Send email", minutes=259, fields={"to": ["someone@example.org"]})
        for number in range(20):
            self.card("Send email", minutes=80 - number, fields={"subject": "Harbour fees"})
        best = self.card("Send email", minutes=5, fields={"subject": "Fitzgerald harbour survey"})

        ids = [card["id"] for card in self.check(request)["cards"]]

        self.assertEqual((len(ids), ids[:2]), (20, self.named([at_once, best])))

    def test_a_task_or_a_reminder_holds_a_request_under_another_spelling(self):
        # A word in five or more of the open Titles says nothing about which record is meant.
        for number in range(5):
            self.task(f"Rooftop check {number}")
        gutter = self.task("Gutter repair at the depot")
        asked = "Did you hear from Katerina about the rooftop gutter?"
        request = self.event("telegram_in", asked, minutes=120)
        other_spelling = self.task("Invoice for Katerine", status="waiting")
        closed_since = self.task("Call Katerina", status="done", changed=10)
        self.task("Write to Katerina", status="done", changed=600)
        upcoming = self.reminder("Chase Katerina")
        self.reminder("Katerina again", open_occurrence=True)

        found = self.check(request)
        ids = [item["id"] for item in found["held_by"]]

        self.assertEqual(found["message"]["text"], asked)
        self.assertEqual(set(ids), set(self.named([other_spelling, closed_since, upcoming, gutter])))
        self.assertEqual(ids[-1], self.named([gutter])[0], "a capitalised name counts double")

    def test_a_task_ordubashy_made_or_changed_just_after_comes_first_and_says_what_it_does_next(self):
        bodies, watcher = {}, self.runtime.watcher
        self.addCleanup(setattr, watcher, "window", watcher.window)
        watcher.window = Window(self.runtime, trace=Trace(self.runtime, body=lambda root, source: bodies.get(source)))
        request = self.event("owner_message", "Post the Quillon lantern piece at nine and mention the Sorrel ferry.",
                             minutes=150)
        wake = at(hours=3)
        planned = self.task("Evening post", changed=600, next_step="Put the Quillon piece up. " + "x" * 300,
                            snoozed_until=wake)
        made = self.task("Harbour note", changed=145, next_step="Ask about Sorrel")
        titled = self.task("Quillon lantern ferry mention", changed=600)
        woken = self.task("Quillon stock", changed=600, snoozed_until=at(hours=-1))
        failed = self.task("Sorrel berths", changed=600)
        later = self.task("Sorrel timetable", changed=600)
        closed = self.task("Sorrel ferry tickets", status="done", changed=10, next_step="Nothing")
        # The call that names the planned Task comes after more calls than ``done`` shows.
        for number in range(31):
            self.call("tasks_create", f"tasks_create filler {number}", minutes=149)
        calls = [("a", "tasks_update", {"task_id": failed}), ("b", "timeline_file", {"item": {"type": "task", "id": planned}})]
        bodies["archive:claude/held#1+1"] = json.dumps({
            "input": {"operations": [{"id": key, "operation": name, "arguments": args} for key, name, args in calls]},
            "result": json.dumps({"operation_statuses": [{"id": "a", "status": "failed"},
                                                         {"id": "b", "status": "succeeded"}]})})
        self.call("operations_batch", "operations_batch of two calls", minutes=140, source="archive:claude/held#1+1")
        self.call("tasks_comment", "tasks_comment refused", minutes=139, status="error", task_id=failed)
        self.call("tasks_update", "tasks_update too late", minutes=100, task_id=later)

        held = self.check(request)["held_by"]
        ids = [item["id"] for item in held]
        by_id = dict(zip(ids, held))

        self.assertEqual(ids[:2], self.named([planned, made]))
        self.assertEqual(set(ids[2:]), set(self.named([titled, woken, failed, later, closed])))
        first = by_id[ids[0]]
        self.assertTrue(first["next_step"].startswith("Put the Quillon piece up."))
        self.assertEqual((len(first["next_step"]), first["snoozed_until"]), (200, Asks(self.runtime).when(wake)))
        for identity, absent in ((titled, ("next_step", "snoozed_until")), (woken, ("snoozed_until",)),
                                 (closed, ("next_step", "snoozed_until"))):
            item = by_id[self.named([identity])[0]]
            self.assertEqual([key for key in absent if key in item], [], item)

    def test_a_short_name_is_compared_and_the_task_titled_with_it_comes_first_with_its_results(self):
        request = self.event("owner_message", "Did we thank Ivo for the walnut crates?", minutes=110)
        # Newer Tasks that only mention the words in their text, one of them more of them than the titled one holds.
        mentioned = [self.task("Stock count", next_step="ask ivo about the walnut crates"),
                     self.task("Depot keys", next_step="walnut shelf")]
        titled = self.task("Thank-you note to IVO", status="done", changed=30)
        self.outcome(titled, "satisfied")
        part = self.task("Ivory samples for Ivo", status="done", changed=40)
        self.outcome(part, "satisfied")
        self.outcome(part, "open")

        held = self.check(request)["held_by"]

        self.assertEqual([item["id"] for item in held], self.named([titled, part, *mentioned]))
        self.assertEqual([item.get("results") for item in held], ["all settled", "1 of 2 not settled", None, None])

    def test_a_request_with_nothing_after_it_and_what_is_not_a_request(self):
        request = self.event("signoff_note", "Ask Bartholomew for the zeppelin figures.", minutes=1)
        found = self.check(request)
        self.assertEqual((found["cards"], found["done"], found["held_by"], found["mentions"]), ([], [], [], []))
        self.assertEqual(found["message"]["text"], "Ask Bartholomew for the zeppelin figures.")
        self.assertEqual(found["check_receipt"], check_receipt(self.run_row, request))
        self.assertNotEqual(found["check_receipt"], check_receipt({"id": new_id()}, request))
        for refused in (self.event("assistant_text", "Noted.", minutes=1),
                        self.event("owner_message", "An old request.", minutes=60 * 7),
                        "0" * 32):
            result = self.invoke(refused)
            self.assertEqual(result.status, "error")
            self.assertTrue(plain(result.error)["message"].startswith("Nothing was checked."))

    def test_an_answer_with_no_words_of_its_own_is_matched_by_the_cards_title(self):
        held = self.task("Granite samples from the quarry")
        labelled = self.task("Marble instead")
        form = {"title": "Which granite samples?", "choices": [{"id": "a", "label": "Take the marble"}]}
        for decision, shown, expected in (
                ({"kind": "approve"}, "Approved", held),
                ({"kind": "respond", "selected_choices": ["a"]}, "Answer: Take the marble", labelled)):
            card = self.card("Which granite samples?", minutes=50, execution=None, form=form, decision=decision)
            answer = self.event("signoff_answered", f"Which granite samples?\n\n— {decision['kind']} —\n{shown}",
                                minutes=40, refs={"signoff_id": card, "signoff_title": "Which granite samples?"})
            found = self.check(answer)
            self.assertEqual([item["id"] for item in found["held_by"]], self.named([expected]))
            self.assertEqual(found["message"]["text"], shown)
        for words, expected in (("yes, do that", held), ("Take the marble instead", labelled)):
            note = self.event("signoff_note", words, minutes=30, refs={"signoff_title": "Which granite samples?"})
            self.assertEqual([item["id"] for item in self.check(note)["held_by"]], self.named([expected]))

    def test_done_lists_what_ordubashy_changed_in_the_half_hour_after_the_request(self):
        bodies, watcher = {}, self.runtime.watcher
        self.addCleanup(setattr, watcher, "window", watcher.window)
        watcher.window = Window(self.runtime, trace=Trace(self.runtime, body=lambda root, source: bodies.get(source)))
        request = self.event("owner_message", "Renew the lease on the Pemberton unit.", minutes=340)
        self.call("tasks_create", 'tasks_create "UNSHOWN earlier"', minutes=341)
        self.call("tasks_create", 'tasks_create "Renew the lease"', minutes=339)
        self.call("tasks_list", "tasks_list UNSHOWN read", minutes=338)
        self.call("inbox_acknowledge", "inbox_acknowledge UNSHOWN", minutes=337)
        self.call("sessions_wait", "sessions_wait UNSHOWN wait", minutes=337)
        self.call("context_instruct", 'context_instruct "Lease terms"', minutes=338.5)
        self.call("signoffs_reject", "signoffs_reject the old draft", minutes=338.4)
        calls = [("a", "tasks_update", {"title": "Pemberton lease"}), ("b", "tasks_create", {"title": "Second copy"}),
                 ("c", "tasks_create", {"title": "UNSHOWN not run"}),
                 ("d", "signoffs_input_create", {"form": {"title": "UNSHOWN card"}}),
                 ("e", "agents_message_send", {"message": "UNSHOWN batch message"}), ("f", "tasks_list", {}),
                 ("g", "signoffs_input_cancel", {"title": "Old question"})]
        statuses = [{"id": key, "status": {"b": "failed", "c": "not_run"}.get(key, "succeeded")} for key, _, _ in calls]
        bodies["archive:claude/batch#1+1"] = json.dumps({
            "input": {"operations": [{"id": key, "operation": name, "arguments": args} for key, name, args in calls]},
            "result": json.dumps({"operation_statuses": statuses})})
        self.call("operations_batch", "operations_batch of several calls", minutes=336, source="archive:claude/batch#1+1")
        self.message("Ask them for the Pemberton papers.", minutes=335)
        self.call("tasks_create", 'tasks_create "UNSHOWN other agent"', minutes=334, agent=self.other)
        self.call("tasks_create", 'tasks_create "UNSHOWN later"', minutes=309)
        for minutes, agent in ((333, None), (332, None), (325, None), (331, self.other), (300, None)):
            self.call("browser_click", "browser_click UNSHOWN", minutes=minutes, agent=agent, kind="browser_action")

        done = self.check(request)["done"]

        self.assertEqual(len(done), 8, done)
        for line, words in zip(done, ('tasks_create "Renew the lease"', 'context_instruct "Lease terms"',
                                      "signoffs_reject the old draft", 'tasks_update "Pemberton lease"',
                                      'tasks_create → failed "Second copy"', 'signoffs_input_cancel "Old question"',
                                      "Ask them for the Pemberton papers.", "browser work: 3 actions until ")):
            self.assertIn(words, line)
        self.assertNotIn("UNSHOWN", " ".join(done))


if __name__ == "__main__":
    unittest.main()
