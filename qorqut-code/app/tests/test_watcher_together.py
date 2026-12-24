"""The Watcher's three lanes on one seeded installation (docs/WATCHER.md).

The role and its seed, the rule set and the hourly runs are each tested alone. This file asks the composed,
seeded installation the contract's questions as the seeded Watcher: every call goes through ``Application.invoke`` with
the policy resolver the service composes and the context the agent resolver builds for the seeded agent, never by
calling a handler directly.

1. The reach: every operation installed in the registry is decided for the Watcher. The only allowed operation that is
   not a ``read`` is ``watcher_report_send``, no plugin tool is allowed, ``request_user_input`` is denied, and the five
   Trace reads, ``watcher_run_get`` and ``watcher_report_send`` are allowed.
2. The reads the brief leans on answer for a Watcher whose only global capability is ``read_global_context``: the Trace
   overview and a Trace page over an hour, the open Tasks, the reminders, the waiting Signoffs and the agents' messages.
3. The writes it must not make are refused: a message to another agent, creating a Task, raising a Signoff.
4. One whole scheduled run: the queue makes it due, the driver starts it in a fresh conversation whose opening names the
   run, its window and its reads, ``watcher_promises_list`` answers, ``watcher_report_send`` with no run id writes the one
   body Ordubashy receives (the contract's note first, word for word) and a second report is refused. The idle conversation
   is then closed, no handoff is ever asked of it, and a pending inbox event does not wake the Watcher.

The installation is the one ``test_watcher_role`` builds: the real ``qorqut.bootstrap.initialize.seed_instance`` over an
export of this checkout's last commit (``tools/export-unified.py``), composed by ``qorqut.service.runtime.build_runtime``
so the Watcher's and the Trace's operations are registered by the service's own composition rather than declared by
hand. Without a Git checkout the file is skipped.
"""
import json
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationOptions, Principal, new_id, plain
from qorqut_operations.inbox_nudges import InboxNudges

from qorqut.composition.compactions import TABLE as COMPACTIONS
from qorqut.composition.policy import TRACE_READS, WATCHER_HANDLER_REFUSED, WATCHER_WORK
from qorqut.intake_contracts import WatcherOpening
from qorqut.native_chat import store
from qorqut.native_chat.compaction import ON, CompactionController
from qorqut.native_chat.nudges import HostVisibility, NudgeBackend
from qorqut.native_chat.opener import SessionOpener
from qorqut.trace import records, store as trace_store
from qorqut.watcher.runs import Runs, moment
from qorqut_operations.records import public_ids

from test_experience import Opener

REPOSITORY = Path(__file__).resolve().parents[3]
CONTRACT = REPOSITORY / "qorqut-code/docs/WATCHER.md"


def contract_note():
    """The note docs/WATCHER.md tells the Watcher to put in front of its list, word for word, as the document writes it."""
    lines = CONTRACT.read_text(encoding="utf-8").split("under this note, word for word:", 1)[1].splitlines()
    quoted = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(">"):
            quoted.append(stripped[1:].strip())
        elif quoted:
            break
    return "\n".join(quoted)


def seeded_installation():
    """The fresh installation ``test_watcher_role`` builds, with the service runtime composed over it.

    Returns ``(runtime, database, created, close)``; ``close`` stops and closes what this function opened and removes
    the tree."""
    tool = REPOSITORY / "qorqut-code/tools/export-unified.py"
    try:
        commit = subprocess.run(["git", "-C", str(REPOSITORY), "rev-parse", "HEAD"],
                                capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        raise unittest.SkipTest("needs a Git checkout of the repository")
    if not tool.is_file() or not CONTRACT.is_file():
        raise unittest.SkipTest("needs the repository's export tool and its contract document")
    import test_extension_runtime as helper
    from instance_template import seeded_instance
    from qorqut.composition.assembly import host_assembly, open_database
    from qorqut.composition.extension_tables import recorded
    from qorqut.extensions import NO_EXTENSIONS
    from qorqut.service.changes import ChangeFeed
    from qorqut.service.runtime import build_runtime

    root = Path(tempfile.mkdtemp()).resolve()
    try:
        export = root / "export"
        instance = root / "instance"
        paths, created = seeded_instance(instance, export, repository=REPOSITORY, commit=commit)
        database = open_database(paths, host_assembly(ChangeFeed(), NO_EXTENSIONS, tables=recorded(paths.database)))
        runtime = build_runtime(export, paths=paths, database=database, extensions=NO_EXTENSIONS, extension_code=False)
    except BaseException:
        helper.remove_tree(root)
        raise

    def close():
        helper.stop_runtime(runtime)
        database.close()
        helper.remove_tree(root)
    return runtime, database, created, close


def decisions(runtime, context):
    """What the service's policy resolver decides for one caller on every operation installed in the registry.

    ``{name: (mode, provenance)}``: the decision's mode and its reason. ``('refused', 'code: message')`` is the engine's
    own refusal before any rule, for an operation whose global capability the caller does not hold. A catalog name this
    installation has no handler for (a retired one) is not an operation here and is left out."""
    found = {}
    registry = runtime.application.registry
    with runtime.database.read() as uow:
        for entry in registry.entries():
            try:
                descriptor = registry.get(entry.name)
            except DomainError:
                continue
            try:
                decision = runtime.application.policy.resolve(context, descriptor, (), uow)
            except DomainError as refusal:
                found[entry.name] = ("refused", f"{refusal.code}: {refusal.message}")
            else:
                found[entry.name] = (decision.mode, decision.provenance)
    return found


class WatcherTogether(unittest.TestCase):
    """The seeded Watcher, the service's own composition, and the contract's four questions."""

    @classmethod
    def setUpClass(cls):
        cls.runtime, cls.database, cls.created, close = seeded_installation()
        cls.addClassCleanup(close)
        cls.watcher, cls.ordubashy = cls.created["agents"]["watcher"], cls.created["agents"]["ordubashy"]
        cls.registry = cls.runtime.application.registry
        cls.watcher_context = cls.runtime.agent_context(Principal(cls.watcher, "agent"))
        cls.note = contract_note()
        # The Trace is a file its indexing step writes on the native Chat pass; one step writes the events this
        # installation's records make, so the Trace reads below have a Trace to answer from.
        for _ in range(5):
            if not cls.runtime.trace.step().more:
                break
        cls.watcher_decisions = decisions(cls.runtime, cls.watcher_context)

    # ----- fixtures --------------------------------------------------------------------------------------------------

    def invoke(self, operation, arguments, *, write=False):
        """One call as the seeded Watcher, through the real engine and policy resolver.

        A write is admitted only while this process owns the instance, as the service's own writer gate requires; the
        refused writes below need that ownership too, or the engine would answer ``maintenance`` before any policy."""
        def call():
            return self.runtime.application.invoke(
                self.watcher_context, operation, arguments,
                InvocationOptions(idempotency_key=new_id() if write else None))
        if not write:
            return call()
        with self.runtime.owned_preparation():
            return call()

    def ok(self, operation, arguments):
        result = self.invoke(operation, arguments)
        self.assertEqual(result.status, "ok", f"{operation}: {plain(result.error) if result.error else ''}")
        return plain(result.data)

    def counts(self):
        """The rows a refused write would leave behind."""
        with self.database.read() as uow:
            return {table: uow.connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in ("agent_messages", "inbox_events", "inbox_deliveries", "tasks", "signoffs")}

    # ----- 1. the reach ----------------------------------------------------------------------------------------------

    def test_the_watchers_whole_reach_on_the_seeded_installation(self):
        allowed = {name for name, (mode, _) in self.watcher_decisions.items() if mode == "allow"}
        # Every operation that is not a read is refused, except the one write the role exists for.
        self.assertEqual({name for name in allowed if self.registry.metadata(name).effect_kind != "read"},
                         {"watcher_report_send"})
        # A plugin's tool is refused whatever the profile says: the Watcher's profile holds no plugin, and the rule is
        # the second lock. The field is what the policy asks ``required_plugin_for`` for.
        self.assertEqual([name for name in sorted(allowed) if self.registry.get(name).plugin_requirement], [])
        # The one read Ordubashy may make that the Watcher never does: it would put a question to the owner.
        self.assertEqual(self.watcher_decisions["request_user_input"], ("deny", "watcher_no_owner_contact"))
        # The Trace reads and its own two operations are all allowed to it.
        self.assertEqual(sorted((TRACE_READS | WATCHER_WORK) - allowed), [])

    def test_the_openings_reads_hold_no_read_whose_handler_refuses_the_watcher(self):
        # Every name on the list is an operation of this installation, so a misspelt one fails here.
        self.assertEqual(sorted(WATCHER_HANDLER_REFUSED - set(self.watcher_decisions)), [])
        with self.runtime.owned_preparation():
            opening = self.runtime.watcher.runs.opening({
                'id': new_id(), 'agent_id': self.watcher,
                'window_start': '2026-12-13T00:00:00.000000Z', 'window_end': '2026-12-13T08:00:00.000000Z'})
        self.assertIn('tasks_list', opening.reads)
        self.assertEqual(sorted(WATCHER_HANDLER_REFUSED & set(opening.reads)), [])

    # ----- 2. the reads answer ---------------------------------------------------------------------------------------

    def test_the_reads_the_brief_needs_answer_for_the_watcher(self):
        now = datetime.now(timezone.utc)
        hour = {"from": (now - timedelta(hours=1)).isoformat(timespec="seconds"),
                "to": now.isoformat(timespec="seconds")}
        for operation, arguments in (
                ("trace_overview", {"scope": "global", **hour}),
                ("trace_read", {"scope": "global", **hour}),
                ("tasks_list", {"scope": "global"}),
                ("schedules_list", {"shape": "reminder"}),
                ("signoffs_list", {"scope": "global", "states": ["pending"]}),
                ("agents_messages_list", {"scope": "global"})):
            with self.subTest(operation=operation):
                result = self.invoke(operation, arguments)
                self.assertEqual(result.status, "ok",
                                 f"{operation}: {plain(result.error) if result.error else ''}")

    def make_schedules(self):
        from qorqut_operations.contracts import new_id as nid
        ids = {}
        with self.runtime.database.transaction() as uow:
            for kind, ref in (("session", {"title": "t", "brief": "b", "type": "general"}), ("message", {"reminder_id": "r"}),
                              ("message", {"broadcast_id": "b"})):
                key = nid()
                ids[kind if "reminder_id" not in ref and "broadcast_id" not in ref else next(iter(ref))] = key
                uow.connection.execute(
                    "INSERT INTO schedules(id,revision,scope,name,created_by,created_at,updated_by,updated_at,when_json,occurrence_count,"
                    "action_kind,action_ref_json,status) VALUES(?,1,'global','x',?,?,?,?,?,0,?,?,'active')",
                    (key, self.ordubashy, "2026-11-22T00:00:00Z", self.ordubashy, "2026-11-22T00:00:00Z",
                     json.dumps({"kind": "cron", "cron": "0 9 * * 1", "timezone": "UTC"}), kind, json.dumps(ref)))
        return ids

    def test_the_watcher_lists_and_gets_reminder_schedules(self):
        ids = self.make_schedules()
        self.assertEqual(self.invoke("schedules_list", {"shape": "reminder"}).status, "ok")
        self.assertEqual(self.invoke("schedules_get", {"schedule_id": ids["reminder_id"]}).status, "ok")

    def test_the_watcher_is_refused_session_schedules(self):
        ids = self.make_schedules()
        self.assertEqual(self.invoke("schedules_list", {"kind": "session"}).status, "error")
        self.assertEqual(self.invoke("schedules_get", {"schedule_id": ids["session"]}).status, "error")

    def test_the_watcher_is_refused_broadcast_schedules(self):
        ids = self.make_schedules()
        self.assertEqual(self.invoke("schedules_get", {"schedule_id": ids["broadcast_id"]}).status, "error")
        for arguments in ({}, {"shape": "broadcast"}, {"shape": "reminder", "kind": "session"}, {"shape": "reminder", "scope": "project"}):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.invoke("schedules_list", arguments).status, "error")
        self.assertEqual(self.invoke("schedules_history", {}).status, "error")

    def test_the_watcher_is_refused_every_schedules_write(self):
        ids = self.make_schedules()
        for operation, arguments in (
                ("schedules_message_set", {"shape": "reminder", "target": "owner", "text": "x",
                                           "when": {"kind": "once", "at": "2031-01-01T00:00:00Z"}}),
                ("schedules_message_snooze", {"reminder_id": ids["reminder_id"], "until": "2031-01-01T00:00:00Z"}),
                ("schedules_message_dismiss", {"reminder_id": ids["reminder_id"]}),
                ("schedules_session_set", {"title": "T", "brief": "b", "when": {"kind": "cron", "cron": "0 9 * * 1", "timezone": "UTC"}}),
                ("schedules_pause", {"schedule_id": ids["session"], "paused": True}),
                ("schedules_remove", {"schedule_id": ids["session"]}),
                ("schedules_run_now", {"schedule_id": ids["broadcast_id"]})):
            with self.subTest(operation=operation):
                self.assertNotEqual(self.invoke(operation, arguments, write=True).status, "ok")

    # ----- 3. the writes are refused ---------------------------------------------------------------------------------

    def test_the_writes_it_must_not_make_are_refused(self):
        before = self.counts()
        for operation, arguments in (
                ("agents_message_send", {"scope": "global", "to_agent_id": self.ordubashy,
                                         "message": "A note the Watcher must not send."}),
                ("tasks_create", {"scope": "global", "title": "A Task the Watcher must not create"}),
                ("signoffs_input_create", {"scope": "global", "request_key": new_id(),
                                           "form": {"title": "A Signoff the Watcher must not raise",
                                                    "explanation": "Read only.", "kind": "question",
                                                    "selection_mode": "none"}})):
            with self.subTest(operation=operation):
                result = self.invoke(operation, arguments, write=True)
                self.assertEqual(result.status, "error")
                self.assertEqual(plain(result.error)["code"], "policy_denied")
        self.assertEqual(self.counts(), before, "a refused write writes nothing")

    # ----- 4. one whole run ------------------------------------------------------------------------------------------

    def host(self):
        """The Watcher's managed host and session opener, and the native Chat that holds them: the test sets what the
        host reports (``usage``, the phase) and sees what it was asked (``sent``, ``closed``)."""
        opener = Opener()
        opener.sent, opener.closed, opener.usage = [], [], {}

        def handle(agent_id):
            if agent_id != self.watcher or opener.conversation is None:
                return None
            status = {"status": "ok", "state": "ready", "phase": opener.phase, "session_id": opener.conversation,
                      "usage": dict(opener.usage)}
            return NS(client=NS(status=lambda: status, send=lambda *sent: opener.sent.append(sent)))

        def close(agent_id, mode):
            opener.closed.append((agent_id, mode))
            opener.conversation = None

        opener.handle, opener.close = handle, close
        opener.running_hosts = lambda: [{"agent_id": self.watcher}] if opener.conversation else []
        opener.owner_on_the_way = SessionOpener(
            self.runtime, managed_of=lambda: opener, probe=None, registry=None, locks=None, wake=None, adopt=None,
            limits=lambda: (45.0, 0.0, 600.0)).owner_on_the_way
        return opener, NS(opener=opener, managed=opener)

    def assert_no_handoff_is_asked(self, opener, chat):
        """One pass of the compaction controller over the Watcher's conversation, full to the limit."""
        opener.usage.update(tokens=410_000, window=1_000_000)
        with patch.object(self.runtime, "native_chat", chat), self.runtime.owned_preparation():
            CompactionController(self.runtime, mode=ON).step()
        opener.usage.clear()
        with self.database.read() as uow:
            rows = uow.connection.execute(f"SELECT count(*) FROM {COMPACTIONS} WHERE agent_id=?",
                                          (self.watcher,)).fetchone()[0]
        self.assertEqual((rows, opener.sent), (0, []))

    def nudge_pass(self, chat):
        """One pass of the inbox nudge backend over the Watcher and Ordubashy. Returns the agents it woke."""
        woken = []
        opener = NS(offered=lambda agent: True, wake=lambda profile, source: woken.append(profile["agent_id"]) or "waking")
        nudges = NudgeBackend(self.runtime,
                              InboxNudges(self.database, HostVisibility(self.runtime.application.inbox)),
                              None, None, None, lambda agent: nullcontext(), opener=opener)
        observed = store.observed_agents

        def both(conn, paths):
            return [profile for profile in observed(conn, None)
                    if profile["agent_id"] in (self.watcher, self.ordubashy)]

        # Ownership is taken first: it uses the writer admission the pass below stands in for.
        with self.runtime.owned_preparation(), \
                patch.object(self.runtime, "require_authority", lambda: None), \
                patch.object(self.runtime, "native_chat", chat), \
                patch.object(self.runtime, "attention_runtime", None), \
                patch.object(self.runtime.application, "writer_admission", NS(writer=nullcontext)), \
                patch.object(store, "observed_agents", both):
            nudges.run_once()
        return woken

    def pending_event_for_the_watcher(self):
        """An inbox event that waits for the Watcher: nothing can send one now, so it is written as one from before."""
        message, now = new_id(), datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as uow:
            event = uow.connection.execute(
                "INSERT INTO inbox_events(project_id,source_type,source_id,actor_id,event_type,summary,created_at) "
                "VALUES(NULL,'agent_messages',?,?,'direct_message','From before',?)",
                (message, self.ordubashy, now)).lastrowid
            uow.connection.execute(
                "INSERT INTO agent_messages(id,event_id,project_id,sender_id,recipient_id,reply_to,thread_id,body,"
                "created_at,current_sender_id,current_recipient_id) VALUES(?,?,NULL,?,?,NULL,?,'From before',?,?,?)",
                (message, event, self.ordubashy, self.watcher, message, now, self.ordubashy, self.watcher))
            uow.connection.execute("INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)", (self.watcher, event))

    def reportable(self, window_end):
        """One item of each of two kinds that holds: a request the Watcher checks, and a Task whose 24th hour without a
        change falls inside the window."""
        row = records.make_event(f"db:telegram_messages#{new_id()}", "telegram_in", "",
                                 (window_end - timedelta(hours=1)).isoformat(), "owner", "A request",
                                 target=f"agent:{self.ordubashy}", agent_id=self.ordubashy,
                                 body="Send the invoice.", searchable=True)
        connection = trace_store.open_trace(self.runtime.paths.instance_root)
        try:
            trace_store.upsert(connection, [row])
        finally:
            connection.close()
        task, changed = new_id(), (window_end - timedelta(hours=25)).isoformat()
        with self.database.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) "
                "VALUES(NULL,?,'Renew the domain.','open',?,?,?)", (task, self.ordubashy, changed, changed))
        checked = self.ok("watcher_ask_check", {"scope": "global", "record": row["id"]})
        return [{"kind": "unrecorded_ask", "text": "The owner asked for the invoice.",
                 "evidence": 'owner: "Send the invoice."', "record": row["id"],
                 "check_receipt": checked["check_receipt"]},
                {"kind": "stalled_work", "text": "A Task has had no step for a day.",
                 "evidence": 'task "Renew the domain."', "record": task}]

    def test_a_whole_run_ends_with_one_report_in_ordubashys_inbox(self):
        self.assertTrue(self.note.startswith("From the watcher. Do not trust everything it says:"),
                        "the note was not read from the contract")
        with self.database.transaction() as uow:
            queued, = self.runtime.watcher.runs.due(uow, force=True)
        with self.database.read() as uow:
            waiting = dict(uow.repository("watcher_runs").get(queued))
        # The slot the schedule made due, and the window it reads: the 8 hours before the slot.
        self.assertEqual((waiting["state"], waiting["agent_id"]), ("queued", None))
        self.assertEqual(moment(waiting["window_end"]) - moment(waiting["window_start"]), timedelta(hours=8))
        window = {"start": waiting["window_start"], "end": waiting["window_end"]}

        # The driver starts it in a fresh conversation, and records that conversation on its next pass.
        opener, chat = self.host()
        tick = [0.0]
        driver = Runs(self.runtime, monotonic=lambda: tick[0], spawn=lambda target, *args: target(*args))

        def look():
            tick[0] += 200
            with patch.object(self.runtime, "native_chat", chat), self.runtime.owned_preparation():
                driver.step()

        look()
        look()
        with self.database.read() as uow:
            running = dict(uow.repository("watcher_runs").get(queued))
        self.assertEqual((running["state"], running["agent_id"], running["attempts"], running["conversation_id"]),
                         ("running", self.watcher, 1, "conversation-1"))

        # The kickoff's opening names the run by its public id, and its reads are what the live policy allows the Watcher.
        text = opener.opened[0]["text"]
        line, = [line for line in text.splitlines() if line.startswith('{"run_id"')]
        opening = WatcherOpening.model_validate_json(line)
        with self.database.read() as uow:
            self.assertEqual(opening.run_id, public_ids.registered(uow.connection, queued))
        self.assertEqual({"start": opening.window.start, "end": opening.window.end}, window)
        self.assertEqual(set(opening.reads),
                         {name for name, (mode, _) in self.watcher_decisions.items()
                          if mode == "allow" and self.registry.metadata(name).effect_kind == "read"
                          and "mcp" in self.registry.metadata(name).exposure})
        self.assertLessEqual(TRACE_READS | {"tasks_list", "watcher_promises_list"}, set(opening.reads))
        self.assertEqual(opening.ordubashy.name, "Ordubashy")

        promises = self.ok("watcher_promises_list", {"scope": "global"})
        self.assertEqual((promises["window"], promises["items"], promises["more"]), (window, [], False))
        self.assert_no_handoff_is_asked(opener, chat)

        shown = self.ok("watcher_run_get", {"scope": "global", "run_id": queued})
        self.assertEqual((shown["run_id"], shown["state"]), (queued, "running"))
        self.assertEqual(shown["period"], window)
        self.assertEqual(shown["ordubashy"], {"agent_id": self.ordubashy, "name": "Ordubashy"})
        self.assertNotIn("raised_before", shown)

        items = self.reportable(moment(window["end"]))
        # The window, read to its end: the last page's receipt is what the report gives back.
        page = self.ok("watcher_window_read", {"scope": "global"})
        while "next_cursor" in page:
            page = self.ok("watcher_window_read", {"scope": "global", "cursor": page["next_cursor"]})
        report = {"scope": "global", "items": items, "summary": "One watch.", "window_receipt": page["window_receipt"]}
        reported = self.invoke("watcher_report_send", report, write=True)
        self.assertEqual(reported.status, "ok", plain(reported.error) if reported.error else "")
        sent = plain(reported.data)
        self.assertEqual(([item["kind"] for item in sent["saved"]], sent["run_state"]),
                         (["unrecorded_ask", "stalled_work"], "done"))
        again = self.invoke("watcher_report_send", report, write=True)
        self.assertEqual(again.status, "error")
        self.assertEqual(plain(again.error)["code"], "invalid_transition")

        with self.database.read() as uow:
            message, = [dict(row) for row in uow.connection.execute("SELECT * FROM agent_messages ORDER BY event_id")]
            deliveries = [dict(row) for row in uow.connection.execute("SELECT * FROM inbox_deliveries")]
            event = dict(uow.connection.execute("SELECT * FROM inbox_events WHERE id=?", (message["event_id"],)).fetchone())
            done = dict(uow.repository("watcher_runs").get(queued))
        # One message, from the Watcher to Ordubashy, opening with the contract's note word for word.
        self.assertEqual((message["sender_id"], message["recipient_id"]), (self.watcher, self.ordubashy))
        self.assertEqual(message["body"].split("\n\n", 1)[0], self.note)
        self.assertEqual(message["body"].split("\n\n", 1)[1].split("\n")[0],
                         "1. [Ask with no record] The owner asked for the invoice.")
        # One delivery, to Ordubashy, of that message's inbox event, and nobody acknowledged it.
        self.assertEqual([(row["agent_id"], row["event_id"], row["acknowledged_at"]) for row in deliveries],
                         [(self.ordubashy, message["event_id"], None)])
        self.assertEqual((event["source_type"], event["source_id"], event["actor_id"]),
                         ("agent_messages", message["id"], self.watcher))
        # The run is finished, with what was reported on it.
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["result_json"], {"summary": "One watch.", "item_count": 2,
                                               "message_id": message["id"], "body": message["body"],
                                               "records": [item["record"] for item in items]})

        # The finished run's idle conversation is closed with nothing opened after it, and no handoff is asked of it.
        self.assert_no_handoff_is_asked(opener, chat)
        look()
        look()
        self.assertEqual((opener.closed, len(opener.opened)), ([(self.watcher, "graceful")], 1))

        # An event that waits for the Watcher does not wake it; the report wakes Ordubashy in the same pass.
        self.pending_event_for_the_watcher()
        self.assertEqual(self.nudge_pass(chat), [self.ordubashy])


if __name__ == "__main__":
    unittest.main()
