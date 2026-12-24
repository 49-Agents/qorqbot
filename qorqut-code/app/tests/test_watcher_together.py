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
4. One whole hourly run: the queue makes it due, the driver's own transition starts it, ``watcher_run_get`` describes it,
   ``watcher_report_send`` writes the one body Ordubashy receives (the contract's note first, word for word), and a second
   report for the same run is refused.

The installation is the one ``test_watcher_role`` builds: the real ``qorqut.bootstrap.initialize.seed_instance`` over an
export of this checkout's last commit (``tools/export-unified.py``), composed by ``qorqut.service.runtime.build_runtime``
so the Watcher's and the Trace's operations are registered by the service's own composition rather than declared by
hand. Without a Git checkout the file is skipped.
"""
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationOptions, Principal, new_id, plain

from qorqut.composition.policy import TRACE_READS, WATCHER_WORK
from qorqut.watcher.runs import WatcherSource, moment, stamp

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

    # ----- 2. the reads answer ---------------------------------------------------------------------------------------

    def test_the_reads_the_brief_needs_answer_for_the_watcher(self):
        now = datetime.now(timezone.utc)
        hour = {"from": (now - timedelta(hours=1)).isoformat(timespec="seconds"),
                "to": now.isoformat(timespec="seconds")}
        for operation, arguments in (
                ("trace_overview", {"scope": "global", **hour}),
                ("trace_read", {"scope": "global", **hour}),
                ("tasks_list", {"scope": "global"}),
                ("reminders_list", {}),
                ("signoffs_list", {"scope": "global", "states": ["pending"]}),
                ("agents_messages_list", {"scope": "global"})):
            with self.subTest(operation=operation):
                result = self.invoke(operation, arguments)
                self.assertEqual(result.status, "ok",
                                 f"{operation}: {plain(result.error) if result.error else ''}")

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

        # The driver's own transition for a waiting run (the conversation it opens is the driver's step, not needed here).
        started = stamp(datetime.now(timezone.utc))
        with self.database.transaction() as uow:
            running = WatcherSource(self.runtime.watcher.runs).mark_running(
                uow, uow.repository("watcher_runs").get(queued), self.watcher, started)
        self.assertEqual((running["state"], running["agent_id"], running["attempts"]), ("running", self.watcher, 1))

        shown = self.ok("watcher_run_get", {"scope": "global", "run_id": queued})
        self.assertEqual((shown["run_id"], shown["state"]), (queued, "running"))
        self.assertEqual(shown["period"], {"start": waiting["window_start"], "end": waiting["window_end"]})
        self.assertEqual(shown["ordubashy"], {"agent_id": self.ordubashy, "name": "Ordubashy"})
        self.assertNotIn("raised_before", shown)

        items = [{"kind": "unrecorded_ask", "text": "The owner asked for the invoice.",
                  "evidence": 'owner: "Send the invoice."'},
                 {"kind": "stalled_work", "text": "A Task has had no step for a day.",
                  "evidence": 'task:abc "Renew the domain."'}]
        report = {"scope": "global", "run_id": queued, "items": items, "summary": "One watch."}
        reported = self.invoke("watcher_report_send", report, write=True)
        self.assertEqual(reported.status, "ok", plain(reported.error) if reported.error else "")
        sent = plain(reported.data)
        self.assertEqual((sent["items"], sent["run"]["state"]), (2, "done"))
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
                         ("agent_messages", sent["message_id"], self.watcher))
        # The run is finished, with what was reported on it.
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["result_json"], {"summary": "One watch.", "item_count": 2,
                                               "message_id": sent["message_id"], "body": message["body"]})


if __name__ == "__main__":
    unittest.main()
