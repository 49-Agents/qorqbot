"""The On-call tools: what they need before a decision, what they refuse, what they record, and that Ordubashy cannot
tell their acts from the owner's.

Signoffs and operations run on a disposable installation, the Chat send on the real Chat facade with a fake managed
runtime, and the tool server over ASGI. The session gate is a small fake with the contract of ``oncall.ports.Gate``.
"""
import isolated_cli_environment  # before any Qorqbot import: tests never touch the real user's CLI files
import no_real_clients  # noqa: F401

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import itertools
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

import httpx

from qorqut_operations.contracts import DomainError, InvocationOptions, OperationResult, Principal, new_id, plain

from qorqut.oncall import conversation, operations, ordubashy, runtime as runtimes, signoffs
from qorqut.oncall.actions import ActionLog
from qorqut.oncall.mcp import OnCallMcp
from qorqut.oncall.ports import NOTE_REPLY, OwnerMessage, Session, Tool
from qorqut.domains import extension_tools
from qorqut.trace import records

from test_extension_tools import ToolsCase
from test_managed_chat_send import AGENT, ChatCase, OWNER
from test_trace_transcripts import FakeDatabase, Feed, one, user

REPOSITORY = Path(__file__).resolve().parents[3]
# Built-in connectors these tests do not use, kept out of the disposable installation.
UNUSED = ("openrouter", "slack", "whatsapp", "imessage", "google", "mail", "fastmail", "telegram")


class Gate:
    """One On-call session: its owner messages, and whether Stop has happened."""

    def __init__(self):
        self.session = Session(str(uuid.uuid4()), "2026-12-21T12:00:00Z", "sonnet", "low")
        self.messages, self.stopped = [], False

    def require(self, session_id):
        if self.stopped or session_id != self.session.id:
            raise DomainError("session_closed", "On-call is not active")
        return self.session

    @contextmanager
    def acting(self, session_id):
        yield self.require(session_id)

    def read_back(self, session_id, signoff_id, title, after):
        pass

    def stands(self, session_id, signoff_id):
        return True

    def forget_read_back(self, session_id, signoff_id):
        pass

    def last_owner_message(self, session_id):
        return self.messages[-1] if self.messages else None

    def say(self, text, *, during_turn=False):
        self.messages.append(OwnerMessage(len(self.messages) + 1, text, "2026-12-21T12:00:00Z", during_turn))


def toolset(parts, gate, *modules):
    """``call(name, **arguments)`` on the tools those modules give; a refusal comes back as its code."""
    tools = {tool.name: tool for module in modules for tool in module.tools(parts, gate)}

    def call(tool, **arguments):
        try:
            return tools[tool].handler(gate.session, arguments)
        except DomainError as error:
            return {"refused": error.code}

    return call


class InstallationTests(unittest.TestCase):
    """Signoffs and operations of one disposable installation, shared by the class."""

    @classmethod
    def setUpClass(cls):
        from instance_template import seeded_instance
        from qorqut.service.runtime import build_runtime

        root = Path(tempfile.mkdtemp(prefix="oct-")).resolve()
        cls.addClassCleanup(shutil.rmtree, root, True)
        commit = subprocess.check_output(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"], text=True).strip()
        cls.paths, created = seeded_instance(root / "instance", root / "export", repository=REPOSITORY, commit=commit,
                                             removed=UNUSED)
        cls.runtime = build_runtime(root / "export", paths=cls.paths, make_tables=True)
        cls.runtime.own_instance()
        cls.addClassCleanup(cls.runtime.release_instance)
        cls.ordubashy = created["coordinator_id"]

    def setUp(self):
        self.gate = Gate()
        self.call = toolset(self.runtime, self.gate, operations, signoffs)

    def question(self):
        """A question Ordubashy put to the owner."""
        agent = self.runtime.agent_context(Principal(self.ordubashy, "agent", "Ordubashy"))
        result = self.runtime.application.invoke(agent, "signoffs_input_create", {
            "scope": "global", "request_key": new_id(), "form": {
                "title": "Pick a day", "explanation": "Which day?", "kind": "question", "selection_mode": "single",
                "choices": [{"id": "mon", "label": "Monday", "explanation": "The first day"},
                            {"id": "tue", "label": "Tuesday", "explanation": "The second day"}]}},
            InvocationOptions(idempotency_key=new_id()))
        self.assertIsNone(result.error)
        return result.data["signoff"]["id"]

    def test_a_draft_is_approved_or_rejected_by_voice_with_the_owners_edits(self):
        agent = self.runtime.agent_context(Principal(self.ordubashy, "agent", "Ordubashy"))
        draft = self.runtime.application.invoke(agent, "signoffs_input_create", {"scope": "global", "request_key": new_id(), "form": {
            "title": "Launch post", "explanation": "Edit it.", "kind": "draft_review", "selection_mode": "none",
            "draft_fields": [{"id": "body", "label": "Post", "value": "We are live."}]}}, InvocationOptions(idempotency_key=new_id()))
        self.assertIsNone(draft.error)
        named = {"signoff_id": draft.data["signoff"]["id"], "decision": "respond", "draft_values": {"body": "We are live today."}}
        self.assertEqual(self.call("signoff_prepare", **named), {"refused": "validation_error"})
        said = self.call("signoff_prepare", **named, draft_answer="reject", note="Shorter")
        self.assertRegex(json.dumps(said), "Reject the draft .*We are live today.*Shorter")

    def signoff(self, signoff_id):
        context, _ = operations.owner_context(self.runtime)
        return self.runtime.application.invoke(context, "signoffs_get", {"signoff_id": signoff_id}).to_dict()["data"]["signoff"]

    def prepared(self, signoff_id):
        return self.call("signoff_prepare", signoff_id=signoff_id, decision="respond", selected_choices=["mon"])

    def log(self):
        path = self.paths.runtime / "oncall" / "actions.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        return [row for row in map(json.loads, lines) if row["session"] == self.gate.session.id]

    def tasks(self):
        with self.runtime.database.read() as uow:
            return uow.connection.execute("SELECT count(*) FROM tasks").fetchone()[0]

    def test_only_a_later_plain_message_confirms_and_only_once(self):
        signoff_id = self.question()
        self.gate.say("answer Monday")
        prepared = self.prepared(signoff_id)
        self.assertIn("Monday", prepared["read_back"])
        self.assertEqual(self.signoff(signoff_id)["state"], "pending")  # preparing changes nothing

        def confirm():
            return self.call("signoff_confirm", token=prepared["token"])

        self.assertEqual(confirm(), {"refused": "confirmation_required"})  # no new message
        self.gate.say("yes", during_turn=True)  # said while the read-back was still being made
        self.assertEqual(confirm(), {"refused": "confirmation_required"})
        self.gate.say("yes")
        self.gate.say("wait", during_turn=True)  # said while the yes was being acted on
        self.assertEqual(confirm(), {"refused": "confirmation_required"})
        self.assertEqual(self.signoff(signoff_id)["state"], "pending")
        self.gate.say("yes, do it")
        self.assertEqual(confirm()["state"], "answered")
        self.assertEqual(confirm(), {"refused": "not_found"})
        intent, outcome = self.log()
        self.assertEqual((intent["stage"], intent["tool"], intent["owner"]["text"]),
                         ("intent", "signoff_confirm", "yes, do it"))
        self.assertEqual((outcome["status"], outcome["key"]), ("done", intent["key"]))

    def on_runtime(self, **options):
        """One Signoff with the real On-call runtime as the gate, on a fake client: ``(fixture, gate, signoff_id, send,
        prepare, confirm, answered)``."""
        from test_oncall_core import RuntimeFixture

        fixture = RuntimeFixture("setUp")  # not run as a test: only its setting up
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        patcher = mock.patch.object(runtimes, "PAGE_GONE_SECONDS", 3600.0)  # no page says it is there
        patcher.start()
        self.addCleanup(patcher.stop)
        fixture.start(**options)
        gate, session = fixture.runtime, fixture.runtime.require(fixture.session)
        tools = {tool.name: tool for tool in signoffs.tools(self.runtime, gate)}
        signoff_id = self.question()
        keys = (f"key-{number:06}" for number in itertools.count(1))

        def prepare():
            return tools["signoff_prepare"].handler(session, {"signoff_id": signoff_id, "decision": "respond",
                                                              "selected_choices": ["mon"]})

        def confirm(prepared):
            try:
                return tools["signoff_confirm"].handler(session, {"token": prepared["token"]})["state"]
            except DomainError as error:
                return error.code

        def answered(words):
            fixture.client.say(words)
            fixture.client.finish()
            gate.tick()
            gate.tick()

        def send(text, **said):
            gate.send(text, next(keys), **said)

        return fixture, gate, signoff_id, send, prepare, confirm, answered

    def test_a_note_waits_while_a_read_back_waits_for_its_answer(self):
        fixture, gate, signoff_id, send, prepare, confirm, answered = self.on_runtime()
        send("answer the day question with Monday")
        prepared = prepare()
        answered(prepared["read_back"])
        fixture.note("reply:1", NOTE_REPLY, "Ordubashy answered the owner: still working on it.")
        gate.tick()
        self.assertEqual(len(fixture.client.sent), 1)
        send("yes")
        self.assertEqual((fixture.client.sent[-1].text, confirm(prepared)), ("yes", "answered"))

    def test_a_read_back_spoken_over_or_followed_by_a_note_turn_is_read_again(self):
        patcher = mock.patch.object(runtimes, "ANSWER_SECONDS", 0.0)  # the owner's time to answer has passed
        patcher.start()
        self.addCleanup(patcher.stop)
        fixture, gate, signoff_id, send, prepare, confirm, answered = self.on_runtime(call=True)

        send("answer the day question with Monday")
        prepared = prepare()
        answered(prepared["read_back"])
        fixture.note("reply:1", NOTE_REPLY, "Ordubashy asks: shall I send the report to Bob?")
        gate.tick()
        self.assertIn("Bob", fixture.client.sent[-1].text)
        answered("Ordubashy asks whether to send the report to Bob.")
        self.assertIn("no longer counts. Only if you still need the owner's answer", fixture.client.sent[-1].text)
        send("yes")  # to which of the two questions
        self.assertEqual(confirm(prepared), "confirmation_required")
        answered("I read it again.")

        prepared = prepare()
        answered(prepared["read_back"])
        send("wait, what is the other day?", heard="Answer")  # over the read-back
        answered("The other day is Tuesday.")
        send("yes")
        self.assertEqual(confirm(prepared), "confirmation_required")
        self.assertEqual(self.signoff(signoff_id)["state"], "pending")
        answered("I read it again.")

        prepared = prepare()
        answered(prepared["read_back"])
        send("what is the other day?")  # heard to its end, asked, answered
        answered("Tuesday.")
        send("yes")
        self.assertEqual(confirm(prepared), "answered")

    def test_a_signoff_that_changed_since_the_read_back_is_not_decided(self):
        signoff_id = self.question()
        self.gate.say("answer Monday")
        prepared = self.prepared(signoff_id)
        read = self.signoff(signoff_id)
        context, _ = operations.owner_context(self.runtime)
        self.runtime.signoffs.respond(context, signoff_id, proposal_revision=read["proposal_revision"],
                                      payload_hash=read["payload_hash"], expected_status_revision=read["status_revision"],
                                      idempotency_key=new_id(), notes="", selected_choices=["tue"])  # on the dashboard
        self.gate.say("yes")
        self.assertEqual(self.call("signoff_confirm", token=prepared["token"]), {"refused": "stale_signoff"})
        self.assertEqual(self.log(), [])

    def test_run_operation_neither_decides_nor_withdraws_a_signoff(self):
        signoff_id = self.question()
        for name in ("signoffs_reject", "signoffs_input_answer_delegated", "signoffs_input_cancel"):
            self.assertEqual(self.call("run_operation", name=name, arguments={"signoff_id": signoff_id}),
                             {"refused": "forbidden"}, name)
        self.assertEqual(self.call("run_operation", name="tasks_create",
                                   arguments={"title": "x", "scope": "global", "supersedes_signoff_id": signoff_id}),
                         {"refused": "forbidden"})
        self.assertNotIn("signoffs_reject",
                         [item["name"] for item in self.call("find_operation", words="reject signoff")["operations"]])
        self.assertEqual(self.signoff(signoff_id)["state"], "pending")

    def test_an_act_is_logged_first_and_not_done_when_it_cannot_be_logged(self):
        self.gate.say("add a task")
        before = self.tasks()
        made = self.call("run_operation", name="tasks_create", arguments={"title": "From On-call", "scope": "global"})
        self.assertEqual((made["status"], self.tasks()), ("ok", before + 1))
        intent, outcome = self.log()
        self.assertEqual((intent["stage"], intent["target"], intent["owner"]["text"]),
                         ("intent", {"operation": "tasks_create"}, "add a task"))
        self.assertTrue(intent["key"].startswith(f"oncall-{self.gate.session.id}-"))
        self.assertEqual((outcome["status"], outcome["ids"]["data.task.id"]), ("done", made["data"]["task"]["id"]))
        with mock.patch.object(ActionLog, "_append", side_effect=OSError("disk full")):
            self.assertEqual(self.call("run_operation", name="tasks_create",
                                       arguments={"title": "Unlogged", "scope": "global"}),
                             {"refused": "operation_unavailable"})
        self.assertEqual(self.tasks(), before + 1)

    def test_run_operation_writes_what_the_dashboards_own_routes_write_and_no_more(self):
        self.gate.say("note this")
        made = self.call("run_operation", name="notes_create", arguments={"body": "first"})
        note = made["data"]["document"]["id"]
        # Like the dashboard's route, the current revision is filled in when the caller states none.
        saved = self.call("run_operation", name="notes_update", arguments={"document_id": note, "body": "second"})
        self.assertEqual((made["status"], saved["status"]), ("ok", "ok"), saved)
        read = self.call("run_operation", name="notes_get", arguments={"document_id": note})
        self.assertIn("second", json.dumps(read["data"]))
        for name in ("agents_update", "permissions_set", "schedules_script_set"):
            self.assertEqual(self.call("run_operation", name=name, arguments={}), {"refused": "forbidden"}, name)
        guard = SimpleNamespace(names=lambda name: name == "notes_update")
        with mock.patch.object(self.runtime, "selection", SimpleNamespace(operation_guards=lambda: (guard,))):
            self.assertEqual(self.call("run_operation", name="notes_update", arguments={"document_id": note}),
                             {"refused": "forbidden"})

    def test_an_archived_project_is_restored_as_the_dashboard_restores_it(self):
        agent = self.runtime.agent_context(Principal(self.ordubashy, "agent", "Ordubashy"))

        def run(context, name, arguments, **options):
            return self.runtime.application.invoke(context, name, arguments,
                                                   InvocationOptions(idempotency_key=new_id(), **options))

        self.assertIsNone(run(agent, "project_create", {"name": "Archived", "slug": "archived"}).error)
        with self.runtime.database.read() as uow:
            project = dict(uow.connection.execute("SELECT * FROM projects WHERE slug='archived'").fetchone())
        asked = run(agent, "project_archive", {"project_id": project["id"], "rationale": "done"},
                    expected_revision=project["revision"])
        context, _ = operations.owner_context(self.runtime)
        card = self.signoff(asked.signoff["id"])
        self.runtime.signoffs.review(context, card["id"], decision="approve", proposal_revision=card["proposal_revision"],
                                     payload_hash=card["payload_hash"], expected_status_revision=card["status_revision"],
                                     idempotency_key=new_id())
        self.runtime.signoffs.run_one(card["id"])
        row, = self.call("run_operation", name="project_archived_list")["data"]["items"]
        restored = self.call("run_operation", name="project_restore",
                             arguments={"project_id": row["project_id"], "expected_revision": row["revision"]})
        self.assertEqual(restored["data"]["restored"], True, restored)

    def test_in_a_project_only_the_writes_the_dashboard_makes_run(self):
        agent = self.runtime.agent_context(Principal(self.ordubashy, "agent", "Ordubashy"))
        self.assertIsNone(self.runtime.application.invoke(agent, "project_create", {"name": "Work", "slug": "work"},
                                                          InvocationOptions(idempotency_key=new_id())).error)
        context, _ = operations.owner_context(self.runtime, "work")
        topic = self.runtime.application.invoke(context, "context_topics_create",
                                                {"title": "Prices", "slug": "prices"},
                                                InvocationOptions(idempotency_key=new_id()))
        self.assertIsNone(topic.error)
        # A write the dashboard's editor makes; the revision its route states is filled in.
        saved = self.call("run_operation", name="context_document_update", project="work",
                          arguments={"document_id": topic.data["document"]["id"], "body": "second"})
        self.assertEqual(saved["status"], "ok", saved)
        for name in ("schedules_script_set", "permissions_set"):
            for where in ({}, {"project": "work"}):
                self.assertEqual(self.call("run_operation", name=name, arguments={}, **where),
                                 {"refused": "forbidden"}, (name, where))
        # The generic project route would run this one; no page of the dashboard does.
        self.assertEqual(self.call("run_operation", name="context_topics_create", project="work",
                                   arguments={"title": "More", "slug": "more"}), {"refused": "forbidden"})
        offered = {item["name"] for words in ("set script schedule", "set agent permissions", "create context topic")
                   for item in self.call("find_operation", words=words, limit=10)["operations"]}
        self.assertFalse(offered & {"schedules_script_set", "permissions_set", "context_topics_create"}, offered)

    def test_a_snooze_needs_no_read_back_and_is_logged(self):
        signoff_id = self.question()
        self.gate.say("not before tomorrow")
        until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.assertEqual(self.call("signoff_snooze", signoff_id=signoff_id, until=until)["snoozed"], "Pick a day")
        with self.runtime.database.read() as uow:
            self.assertTrue(uow.connection.execute("SELECT snoozed_until FROM signoff_attention WHERE signoff_id=?",
                                                   (signoff_id,)).fetchone()[0])
        self.assertEqual(self.signoff(signoff_id)["state"], "pending")
        intent, outcome = self.log()
        self.assertEqual((intent["tool"], intent["owner"]["text"], outcome["status"]),
                         ("signoff_snooze", "not before tomorrow", "done"))
        self.assertEqual(self.call("signoff_snooze", signoff_id=signoff_id, until="tomorrow"),
                         {"refused": "validation_error"})

    def test_nothing_is_done_after_stop(self):
        signoff_id = self.question()
        self.gate.say("answer Monday")
        prepared = self.prepared(signoff_id)
        self.gate.say("yes")
        self.gate.stopped = True
        before = self.tasks()
        self.assertEqual(self.call("signoff_confirm", token=prepared["token"]), {"refused": "session_closed"})
        self.assertEqual(self.call("run_operation", name="tasks_create", arguments={"title": "late", "scope": "global"}),
                         {"refused": "session_closed"})
        self.assertEqual((self.signoff(signoff_id)["state"], self.tasks(), self.log()), ("pending", before, []))

    def test_the_trace_of_an_act_does_not_carry_the_key(self):
        self.gate.say("add a task")
        self.call("run_operation", name="tasks_create", arguments={"title": "Traced", "scope": "global"})
        key = self.log()[0]["key"]
        with self.runtime.database.read() as uow:
            self.assertTrue(uow.connection.execute("SELECT 1 FROM idempotency_receipts WHERE idempotency_key=?",
                                                   (key,)).fetchone())
        trace = sqlite3.connect(":memory:")
        trace.row_factory = sqlite3.Row
        self.addCleanup(trace.close)
        records.ensure_schema(trace)
        records.index_records(self.runtime.database, trace)
        events = [dict(row) for row in trace.execute("SELECT * FROM events WHERE kind='owner_action'")]
        self.assertTrue(any("tasks_create" in row["refs_json"] for row in events))
        self.assertNotIn("oncall-", json.dumps(events, default=str))


class EditTests(ToolsCase):
    """An edit of a proposed action, on the one proposal of the core with an editable field: removing an extension."""

    def setUp(self):
        super().setUp()
        self.place()
        self.registry()
        self.gate = Gate()
        owner = SimpleNamespace(context_for=lambda principal_id, **kwargs: self.rt.owner)  # the dashboard's context
        self.parts = SimpleNamespace(database=self.rt.database, application=self.rt.application, signoffs=self.rt.signoffs,
                                     policy=owner, registry=self.rt.application.registry, owner_inputs=SimpleNamespace(),
                                     paths=SimpleNamespace(runtime=self.root / "oncall-runtime"))
        self.call = toolset(self.parts, self.gate, signoffs)
        self.proposed = self.held(extension_tools.REMOVE_TOOL)["id"]

    def prepared(self, decision):
        self.gate.say("remove it and delete its data")
        prepared = self.call("signoff_prepare", signoff_id=self.proposed, decision=decision, changes={"delete_data": True})
        self.gate.say("yes")
        return prepared

    def replacement(self):
        with self.rt.database.read() as uow:
            identity = uow.connection.execute("SELECT id FROM signoffs WHERE supersedes_id=?", (self.proposed,)).fetchone()[0]
        return self.signoff(identity)

    def acts(self):
        lines = (self.parts.paths.runtime / "oncall" / "actions.jsonl").read_text().splitlines()
        return [(row["target"]["decision"], row["status"]) for row in map(json.loads, lines) if row["stage"] == "outcome"]

    def test_approve_with_changes_approves_the_edited_revision(self):
        self.assertEqual(self.call("signoff_prepare", signoff_id=self.proposed, decision="approve",
                                   changes={"extension": "other"}), {"refused": "validation_error"})
        prepared = self.prepared("approve")
        self.assertIn("delete data changed to yes", prepared["read_back"])
        self.assertEqual(self.signoff(self.proposed)["state"], "pending")
        done = self.call("signoff_confirm", token=prepared["token"])
        edited = self.replacement()
        self.assertEqual((done["state"], edited["state"], edited["decision_json"]["kind"]),
                         ("approved", "approved", "approve"), done)
        self.assertEqual((done["execution_state"], done["message"]), ("not_started", signoffs.NOT_YET))
        self.assertIn("delete its data", json.dumps(plain(edited["preview_json"])))
        self.assertEqual(self.acts(), [("amend", "done"), ("approve", "done")])

    def test_a_failed_approval_says_the_edit_is_saved_and_the_signoff_open(self):
        prepared = self.prepared("approve")
        with mock.patch.object(self.rt.signoffs, "review", side_effect=DomainError("maintenance", "Writes are closed")):
            done = self.call("signoff_confirm", token=prepared["token"])
        self.assertEqual((done["status"], done["state"], self.replacement()["state"]), ("error", "pending", "pending"))
        self.assertIn("The change is saved, but the approval failed: Writes are closed.", done["error"]["message"])
        self.assertEqual(self.call("signoff_get", signoff_id=done["signoff_id"])["data"]["signoff"]["state"], "pending")
        self.assertEqual(self.acts(), [("amend", "done"), ("approve", "refused")])

    def announced(self):
        """What the feed would pass on of everything in the store."""
        with self.rt.database.read() as uow:
            start = dict.fromkeys(("turn", "reply", "note", "thread", "signoff"), 0)
            items, _ = conversation.Conversation(self.parts, uow).since(
                {**start, "since": "2000-01-01T00:00:00+00:00", "heard": []})
        return items

    def test_a_replacement_is_announced_only_when_ordubashy_made_it(self):
        self.call("signoff_confirm", token=self.prepared("amend")["token"])
        edited = self.replacement()
        own = self.rt.application.invoke(self.rt.coordinator, extension_tools.REMOVE_TOOL, {"extension": "network"},
                                         InvocationOptions(idempotency_key=new_id(), supersedes_signoff_id=edited["id"],
                                                           expected_superseded_status_revision=edited["status_revision"]))
        self.assertEqual(own.status, "signoff_required", own.error)
        with self.rt.database.transaction() as uow:
            self.rt.signoffs.notes.append(self.rt.owner, edited, "Keep the data.", uow)  # the owner's, written later
        items = self.announced()
        self.assertEqual([item.key for item in items if item.kind == conversation.SIGNOFF],
                         ["signoff:" + self.proposed, "signoff:" + own.signoff["id"]])
        # The note the edit wrote itself is not the owner's words; one written on the edit afterwards is.
        self.assertEqual([item.text for item in items if item.kind == conversation.OWNER], ["Keep the data."])
        with self.rt.database.read() as uow:
            latest = conversation.Conversation(self.parts, uow).latest_owner(20, conversation.Heard())
        self.assertEqual([item.text for item in latest], ["Keep the data."])

    def confirmed(self, decision):
        self.gate.say(f"{decision} it")
        prepared = self.call("signoff_prepare", signoff_id=self.proposed, decision=decision)
        self.gate.say("yes")
        return self.call("signoff_confirm", token=prepared["token"])

    @staticmethod
    def decided(state, execution_state):
        return OperationResult(new_id(), "accepted", data={"signoff": {"state": state, "execution_state": execution_state}})

    def test_a_yes_says_the_action_runs_right_after_and_not_that_it_is_done(self):
        done = self.confirmed("approve")
        self.assertEqual((done["state"], done["execution_state"], done["message"]),
                         ("approved", "not_started", signoffs.NOT_YET), done)

    def test_a_yes_to_a_retry_says_the_same(self):
        failed = {"id": self.proposed, "title": "Remove the extension Network", "category": "internal_change",
                  "state": "failed", "error": {"message": "No connection"}, "preview": {}, "proposal_revision": 1,
                  "payload_hash": "h", "status_revision": 2}
        with mock.patch.object(signoffs.Signoffs, "find", return_value=(self.rt.owner, failed)), \
                mock.patch.object(self.rt.signoffs, "retry", return_value=self.decided("approved", "not_started")):
            done = self.confirmed("retry")
        self.assertEqual((done["decision"], done["message"]), ("retry", signoffs.NOT_YET), done)

    def test_an_action_that_already_ran_or_failed_is_said_so(self):
        for execution_state, said in (("applied", "Approved, and it has been done."),
                                      ("failed", "Approved, but it failed. signoff_get says why.")):
            with self.subTest(execution_state), mock.patch.object(
                    self.rt.signoffs, "review", return_value=self.decided(execution_state, execution_state)):
                self.assertEqual(self.confirmed("approve")["message"], said)

    def test_amend_alone_leaves_the_signoff_open(self):
        prepared = self.prepared("amend")
        done = self.call("signoff_confirm", token=prepared["token"])
        edited = self.replacement()
        self.assertEqual((done["status"], edited["state"], edited["decision_json"]), ("ok", "pending", None), done)


class SendTests(ChatCase):
    """``ordubashy_send`` and ``ordubashy_control`` on the owner's real Chat calls."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(ordubashy, "private_participants", return_value=(OWNER, AGENT))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gate = Gate()
        parts = SimpleNamespace(native_chat=self.chat, database=self.db, paths=self.paths)
        self.call = toolset(parts, self.gate, ordubashy)

    def test_a_message_arrives_as_written_and_shows_ordubashy_no_mark(self):
        self.open()
        self.gate.say("tell Ordubashy to check the mail")
        sent = self.call("ordubashy_send", text="Please check the mail.")
        self.assertTrue(sent.get("sent"), sent)
        row = self.db.connection.execute("SELECT * FROM native_inputs ORDER BY rowid DESC LIMIT 1").fetchone()
        self.assertEqual(row["body"], "Please check the mail.")
        mark = f"oncall-{self.gate.session.id}-"
        self.assertTrue(row["source_key"].startswith(f"chat:{OWNER}:{mark}"))
        joined = FakeDatabase().input("in-1", "chat", message_uuid="u5", source_key=row["source_key"])
        event = one(Feed(joins=joined.joins()).feed(user("Please check the mail.", 5)).rows(), "owner_message")
        self.assertNotIn("oncall", json.dumps(event, default=str))
        self.assertTrue(event["refs"]["source_key"].startswith(f"chat:{OWNER}:"))

    def test_controls_are_the_owners_chat_controls_and_stop_after_stop(self):
        self.open()
        self.assertEqual(self.call("ordubashy_control", action="interrupt")["action"], "interrupt")
        self.assertIn(("interrupt", AGENT), self.managed.calls)
        self.gate.stopped = True
        inputs = self.inputs()
        self.assertEqual(self.call("ordubashy_send", text="too late"), {"refused": "session_closed"})
        self.assertEqual(self.call("ordubashy_control", action="close"), {"refused": "session_closed"})
        self.assertEqual((self.inputs(), [call for call in self.managed.calls if call[0] == "close"]), (inputs, []))


class ServerTests(unittest.IsolatedAsyncioTestCase):
    """``/mcp/oncall``: only the session credential opens it, and every tool call needs the running session."""

    def setUp(self):
        self.gate, self.ran = Gate(), []
        actor = SimpleNamespace(credential_id="c1", principal=SimpleNamespace(id="owner"),
                                oncall_session_id=self.gate.session.id)

        def oncall_session(authorization):
            if authorization != "Bearer session-token":
                raise DomainError("unauthenticated", "Unknown credential")
            return actor

        tool = Tool("probe", "Probe.", {"type": "object"}, lambda session, arguments: self.ran.append(arguments) or "ran")
        self.server = OnCallMcp(SimpleNamespace(require_authority=lambda: None),
                                SimpleNamespace(oncall_session=oncall_session),
                                SimpleNamespace(validate=lambda request: None), self.gate, [tool])

    async def test_the_credential_opens_the_list_and_only_a_running_session_runs_a_tool(self):
        headers = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
        async with self.server.manager.run(), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.server), base_url="http://test") as client:
            def message(method, params=None, ident=1):
                return {"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}}

            start = message("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                           "clientInfo": {"name": "t", "version": "1"}})
            refused = await client.post("/mcp/oncall", headers={**headers, "authorization": "Bearer other"}, json=start)
            self.assertEqual(refused.status_code, 401)
            headers["authorization"] = "Bearer session-token"
            self.gate.stopped = True  # the list is read before the session is active
            started = await client.post("/mcp/oncall", headers=headers, json=start)
            headers["mcp-session-id"] = started.headers["mcp-session-id"]
            self.assertEqual(set(started.json()["result"]["capabilities"]) - {"experimental"}, {"tools"})
            await client.post("/mcp/oncall", headers=headers,
                              json={"jsonrpc": "2.0", "method": "notifications/initialized"})
            listed = await client.post("/mcp/oncall", headers=headers, json=message("tools/list", ident=2))
            self.assertEqual([tool["name"] for tool in listed.json()["result"]["tools"]], ["probe"])
            call = message("tools/call", {"name": "probe", "arguments": {}}, ident=3)
            stopped = (await client.post("/mcp/oncall", headers=headers, json=call)).json()["result"]
            self.assertTrue(stopped["isError"])
            self.assertIn("session_closed", stopped["content"][0]["text"])
            self.assertEqual(self.ran, [])
            self.gate.stopped = False
            done = (await client.post("/mcp/oncall", headers=headers, json=call)).json()["result"]
            self.assertEqual((done["isError"], done["content"][0]["text"], self.ran), (False, "ran", [{}]))


if __name__ == "__main__":
    unittest.main()
