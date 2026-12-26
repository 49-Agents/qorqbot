"""The conversation with the owner: the list of the owner's own messages over a period, and the search of both sides."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import NAMESPACE_URL, uuid5

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationOptions, canonical_hash, new_id, plain

from qorqut.composition.policy import resolve_operation_policy
from qorqut.domains.owner_inputs import NOTHING_MATCHED, OwnerInputs, PAGE_CHARACTERS, _Reading
from qorqut.inbox.private_conversations import PrivateConversations
from qorqut.native_chat import projection, store
from qorqut.native_chat.contracts import InputRequest, STATE_SUBMITTED, STATE_SUBMITTING

from private_thread_runtime import build_runtime, card, create, invoke, reply, source, telegram

NOW = datetime(2026, 11, 12, 18, tzinfo=timezone.utc)
COVERED = "2026-11-10T00:00:00.000000Z"      # when chat indexing began in these tests


def at(hour, minute=0):
    return f"2026-11-12T{hour:02d}:{minute:02d}:00.000000Z"


class Archive:
    """One conversation's records by offset, as the transcript archive serves them."""

    def __init__(self):
        self.records, self.ends = [], []

    def add(self, text, uuid, speaker="user"):
        offset = len(self.records) * 10
        value = {"type": speaker, "sessionId": "session", "uuid": uuid, "message": {"role": speaker, "content": text}}
        if speaker == "assistant":
            value["message"].update(content=[{"type": "text", "text": text}], stop_reason="end_turn")
        self.records.append(SimpleNamespace(kind="json", value=value, offset=offset, length=10, end=offset + 10))
        return offset

    def load_receipt(self, receipt_id):
        return SimpleNamespace(receipt_id=receipt_id, record_boundary=len(self.records) * 10)

    @contextmanager
    def iter_records(self, receipt, offset=0, end=None):
        self.ends.append(end)
        yield iter(row for row in self.records if row.offset >= offset)


class OwnerInputsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = build_runtime(Path(directory.name))
        self.addCleanup(runtime.database.close)
        runtime.registry = runtime.application.registry
        self.archives = {}
        runtime.native_chat = SimpleNamespace(indexer=SimpleNamespace(archive=lambda profile: self.archives[profile["agent_id"]]))
        # The label of a thread's source is the Focus board's projection; the read authorization before it is the real one.
        runtime.application.attention = SimpleNamespace(legacy=SimpleNamespace(
            resolve=lambda ctx, found, uow: {**found, "label": "A private thread", "project_slug": None}))
        OwnerInputs(runtime, clock=lambda: NOW).register()
        # These tests place stored private messages at chosen times.
        self.write("DROP TRIGGER owner_conversation_messages_no_update", ())
        self.owner, self.lead, self.worker = (ctx.principal_id for ctx in (runtime.owner, runtime.coordinator, runtime.worker))

    # ----- fixtures --------------------------------------------------------------------------------------------------

    def write(self, sql, values):
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(sql, values)

    def opened(self):
        """Make the fixture's worker a session of Ordubashy."""
        self.write("INSERT INTO sessions(id,type,title,manager_id,state,task_ids_json,arguments_json,toolkits_json,client,model,folder,"
                   "created_at) VALUES(?,'research','Quotes',?,'running','[]','{}','[]','claude','sonnet','/work',?)",
                   (self.worker, self.lead, at(1)))

    def turn(self, agent, text, when, *, via="typed", redacted=False, uuid=None, provider="claude", sender=None):
        """One indexed turn of ``agent``'s conversation and its record in that agent's archive."""
        archive = self.archives.setdefault(agent, Archive())
        uuid = uuid or new_id()
        offset = archive.add(text, uuid)
        lineage = projection.Lineage(agent, "claude", "session", "archive")
        with self.runtime.database.transaction() as uow:
            conn = uow.connection
            session = self.session(conn, agent)
            delivered = None
            if via != "typed":      # delivered by the service: the turn points at the input that typed it
                request = InputRequest(agent, via, new_id(), text, principal_id=sender or (self.owner if via == "chat" else None))
                delivered = store.insert_input(conn, session, request, store.request_hash(request), state=STATE_SUBMITTING)["id"]
                store.settle_input(conn, delivered, STATE_SUBMITTED, None, {}, (STATE_SUBMITTING,))
            conn.execute(
                "INSERT INTO native_owner_turns(id,agent_id,provider,conversation_id,archive_id,identity_kind,identity_key,receipt_id,"
                "raw_offset,raw_length,occurred_at,indexed_at,chars,input_id,via,redacted) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (lineage.turn_id("native_id", uuid), agent, provider, "session", "archive", "native_id", uuid, "receipt", offset,
                 10, when, COVERED, 0 if redacted else len(text), delivered, via, 1 if redacted else 0))
        return "chat:" + lineage.turn_id("native_id", uuid), offset

    @staticmethod
    def session(conn, agent):
        """The agent's one conversation and its capture, made on first use."""
        session = {"agent_id": agent, "provider": "claude", "conversation_id": "session", "id": "binding-" + agent,
                   "transcript_path": "/registered/session.jsonl"}
        if store.get_capture(conn, agent, "claude", "session") is None:
            conn.execute("INSERT INTO native_sessions(id,agent_id,provider,conversation_id,generation,transport,process_pid,"
                         "process_started,observed_at,verified_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (session["id"], agent, "claude", "session", 1, "terminal", 1, "started", COVERED, COVERED))
            capture = store.ensure_capture(conn, session)
            store.update_capture(conn, capture, receipt_id="receipt")
        return session

    def said(self, agent, text, when, *, origin="user"):
        """One chat reply of ``agent``: its record in the archive and the completion indexed at that position."""
        archive = self.archives.setdefault(agent, Archive())
        uuid = new_id()
        offset = archive.add(text, uuid, "assistant")
        lineage = projection.Lineage(agent, "claude", "session", "archive")
        with self.runtime.database.transaction() as uow:
            self.session(uow.connection, agent)
            store.insert_reply(uow.connection, lineage=lineage, kind="native_id", key=uuid, session_id=None, receipt_id="receipt",
                               offset=offset, length=10, completed_at=when, preview=text[:180], origin=origin,
                               user_work=origin == "user")
        return "reply:" + lineage.reply_id("native_id", uuid)

    def answer(self, agent, offset, when, preview="Done."):
        with self.runtime.database.transaction() as uow:
            store.insert_reply(uow.connection, lineage=projection.Lineage(agent, "claude", "session", "archive"), kind="raw_range",
                               key=f"{offset}#reply", session_id=None, receipt_id="receipt", offset=offset + 5, length=5,
                               completed_at=when, preview=preview, origin="user", user_work=True)

    def read(self, args=None, *, ctx=None, operation="conversation_history_search"):
        return invoke(self.runtime, operation, args, ctx=ctx or self.runtime.coordinator)

    def refused(self, ctx, operation="conversation_history_search", args=None):
        result = self.runtime.application.invoke(ctx, operation, {"scope": "global", **(args or {})},
                                                 InvocationOptions(idempotency_key=new_id()))
        return None if result.status == "ok" else plain(result.error)["code"]

    def stored_directive(self, service, text, replaces=None):
        """A directive as the capture stored it before the preferences replaced it: its row, the owner's review and the
        pending receipt. Returns its id and the review's Signoff."""
        identity, ctx = new_id(), self.runtime.coordinator
        form = {"title": "Review a captured instruction", "explanation": "Scope: replies\n\nProposed rule: " + text,
                "kind": "request", "selection_mode": "single", "response_policy": "owner_only", "selection_required": True,
                "notes_required": False, "choices": [{"id": "approve", "label": "Approve", "explanation": "Queue it."},
                                                     {"id": "reject", "label": "Reject", "explanation": "Keep the rules."}]}
        with self.runtime.database.transaction() as uow:
            rows = uow.repository("owner_directives")
            rows.insert({"id": identity, "owner_id": self.owner, "recorded_by": self.lead, "recorded_at": at(9),
                         "source_id": "chat:" + identity, "source_hash": "0" * 64, "clause_start": 0,
                         "clause_end": len(text), "scope_hint": "replies"})
            signoff = service.experience.owner_question(ctx, f"owner-directive:{identity}:1", form, uow)
            service._append(uow, {"subject_kind": "directive", "subject_id": identity,
                                  "subject_hash": canonical_hash(rows.get(identity))}, "pending", self.lead, at(9),
                            {"signoff_id": signoff, "replaces_id": replaces})
        return identity, signoff

    def receipts(self, identity):
        with self.runtime.database.read() as uow:
            return [row["state"] for row in uow.connection.execute(
                "SELECT state FROM instruction_receipts WHERE subject_id=? ORDER BY sequence", (identity,))]

    def respond(self, signoff_id, choice, **extra):
        rt = self.runtime
        signoff = invoke(rt, "signoffs_get", {"signoff_id": signoff_id})["signoff"]
        answer = rt.signoffs.respond(rt.owner, signoff["id"], proposal_revision=signoff["proposal_revision"],
            expected_status_revision=signoff["status_revision"], payload_hash=signoff["payload_hash"],
            idempotency_key=new_id(), selected_choices=[choice], **extra)
        self.assertEqual(answer.status, "ok", answer.error)

    def test_a_conditional_approval_of_a_stored_directive_queues_nothing(self):
        from qorqut.experience.operations import Experience
        from qorqut.experience.instructions import Instructions
        service = Instructions(Experience(self.runtime))
        identity, signoff = self.stored_directive(service, "Use short replies.")
        self.respond(signoff, "approve", notes="Only for status updates.")
        with self.runtime.database.transaction() as uow:
            service.settle(uow)
        self.assertEqual(self.receipts(identity), ["pending"])

    def test_review_publication_and_correction_update_one_status_automatically(self):
        from qorqut.experience.operations import Experience
        from qorqut.experience.instructions import Instructions
        from qorqut.overseer.operations import OverseerOperations
        from qorqut_agentic.layer import AgenticLayer
        from qorqut.experience.instructions import latest

        rt = self.runtime
        rt.experience = Experience(rt)
        rt.experience.instructions = Instructions(rt.experience)
        rt.overseer = OverseerOperations(rt)
        rt.overseer.executor_ready = True
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        real = AgenticLayer.initialize(root / "agentic", root / "state",
                                      git_user={"name": "Test", "email": "test@example.org"})
        # Use the real Signoff, approval queue and delta store. Stub only the native
        # session and final Git merge, which have their own integration tests.
        applications = Mock()
        layer = SimpleNamespace(instance_id=real.instance_id, changes={}, overseer=real.overseer)
        layer.overseer.applications = applications
        rt.agentic_layer = layer
        self.enterContext(patch("qorqut.overseer.operations.current_overseer", return_value=(rt.worker, None)))
        self.enterContext(patch("qorqut.overseer.continuation.require_run"))

        def mutate(name, **args):
            return rt.overseer.mutate("overseer_" + name, rt.worker, {**args, "operation_id": new_id()})

        reviews = {}

        def capture(text, replaces=None):
            identity, reviews[identity] = self.stored_directive(rt.experience.instructions, text, replaces)
            return identity

        def state(identity):
            return self.receipts(identity)[-1]

        def decide(identity, choice):
            self.assertEqual(state(identity), "pending")
            self.respond(reviews[identity], choice)
            if choice == "approve":
                # Simulate interruption between the portable commit and the host commit.
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    with rt.database.transaction() as uow:
                        rt.experience.settle(uow)
                        queued = latest(uow, "directive", identity)["evidence_json"]["application_id"]
                        raise RuntimeError("interrupted")
            for _ in range(2):
                with rt.database.transaction() as uow:
                    rt.experience.settle(uow)
            with rt.database.read() as uow:
                evidence = latest(uow, "directive", identity)["evidence_json"]
            if choice == "reject":
                self.assertNotIn("application_id", evidence)
                return
            self.assertEqual(evidence["application_id"], queued)
            return {"id": evidence["application_id"], "run_id": new_id(), "delta_id": evidence["delta_id"],
                    "accepted_revision": 1, "plan_revision": 1, "phase": "prepared"}

        def publish(app, checks):
            path, change_id, revision = "user-preferences/SKILL.md", new_id(), "b"*40
            app.update(agreement_ref="plan", plan={"changes": [{"path": path}], "checks": checks},
                       merge={"base": "a"*40, "merged_commit": revision, "change_id": change_id})
            layer.changes[change_id] = {"change": {"kind": "overseer_publication", "change_id": change_id,
                "details": {"application_id": app["id"], "delta_id": app["delta_id"], "candidate_commit": revision},
                "files": [{"path": path, "commit": revision}]}}
            applications.get.return_value = app
            applications.publish.return_value = applications.record_checks.return_value = {"application": app}
            mutate("application_publish", application_id=app["id"], expected_revision=1)

        rejected = capture("Sign with A.")
        decide(rejected, "reject")
        self.assertEqual(state(rejected), "rejected")
        first = capture("Sign with B.")
        app = decide(first, "approve")
        self.assertEqual(state(first), "approved")
        applications.publication_checks_passed.return_value = True
        publish(app, [{"id": "catalog", "kind": "catalog", "phase": "post_merge"}])
        self.assertEqual(state(first), "published")
        second = capture("Replace B with C.", replaces=first)
        app = decide(second, "approve")
        self.assertEqual(state(first), "published")
        applications.publication_checks_passed.return_value = False
        publish(app, [{"id": "instruction_" + case, "phase": "post_merge", "kind": "command",
                       "argv": ["check", case]} for case in ("behavior", "control")])
        self.assertEqual(state(second), "published")
        self.assertEqual(state(first), "withdrawn")
        applications.publication_checks_passed.return_value = True
        for _ in range(2):
            mutate("application_record_checks", application_id=app["id"], phase="post_merge", expected_revision=2)
        self.assertEqual(self.receipts(second), ["pending", "approved", "published", "verified"])
        with rt.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT count(*) FROM instruction_receipts").fetchone()[0], 10)

    def test_publication_refuses_a_skill_rule_that_would_be_skipped(self):
        from qorqut_agentic.errors import AgenticError
        from qorqut.agentic import skill_rules
        from qorqut.agentic.view import HostAgenticView
        from qorqut.experience.instructions import Instructions, latest
        from qorqut.experience.operations import Experience
        from qorqut.overseer.operations import OverseerOperations
        from test_stopped_publication_recovery import prepare_application, publishing_layer

        rt = self.runtime
        rt.experience = Experience(rt)
        rt.experience.instructions = Instructions(rt.experience)
        rt.overseer = OverseerOperations(rt)
        rt.overseer.executor_ready = True
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        layer = rt.agentic_layer = publishing_layer(Path(directory.name).resolve())
        view = rt.agentic_view = object.__new__(HostAgenticView)
        view._layer = layer

        def binding(*skills):
            return {'enabled': True, 'template': False,
                    'skills': [{'native_skill_id': skill, 'canonical_entry': ref} for skill, ref in skills]}

        recording = 'imported-role-skills/asset-b6a7a666d69edf128ff0'
        view._bindings = {
            ('role', 'ordubashy'): binding(('action-recording', recording),
                                           ('owner-input', 'imported-role-skills/asset-e7fd82311103ade31a44'),
                                           ('operations-delegation', recording)),
            ('plugin', 'notes'): binding(('greet', 'notes/greet')),
            ('plugin', 'email-management'): binding(('email-management', 'imported-email-management/email-management'))}
        self.enterContext(patch("qorqut.overseer.operations.current_overseer", return_value=(rt.worker, None)))
        self.enterContext(patch("qorqut.overseer.continuation.require_run"))
        folder = "user-preferences/scoped/skills/"
        rule, earlier = (folder + "role/imported-role-skills/" + name + ".md"
                         for name in ("owner-input", "action-recording"))
        unknown = folder + "role/imported-role-skills/missing.md"
        # A rule that is already skipped and is not touched blocks nothing.
        old = layer.root / (folder + "extension/gone/send.md")
        old.parent.mkdir(parents=True)
        old.write_bytes(b"x" * 3000)

        def skill_text(name, description="Text.", extra=""):
            return f"---\nname: {name}\ndescription: {description}\n{extra}---\nText.\n"

        def package(name, entry, *, source=""):
            path = layer.root / "plugins" / name / "agentic.yaml"
            path.parent.mkdir(parents=True, exist_ok=True)
            head = f"schema_version: 1\nid: {name}\nname: {name}\ndescription: Demo.\n{source}entries:\n"
            text = path.read_text() if path.exists() else head
            path.write_text(text + f"  - id: {entry}\n    kind: skill\n    description: Text.\n"
                                   f"    when_to_use: Always.\n    path: skills/{entry}/SKILL.md\n")
            skill = path.parent / "skills" / entry / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text(skill_text("qorqut-plugin-" + entry))

        package("demo", "send", source="source: {kind: extension, extension: demo}\n")
        package("notes", "greet")
        package("imported-email-management", "email-management")
        guide = layer.root / "plugins/imported-email-management/guidance/email/SKILL.md"
        guide.parent.mkdir(parents=True)
        guide.write_text(skill_text("email-guide"))
        view.extensions = SimpleNamespace(found=[SimpleNamespace(id="demo")])
        view._entries = {item['canonical_entry']: {
                             'kind': 'skill', 'path': layer.catalog.read_entry(item['canonical_entry'])['entry']['path']}
                         for bound in view._bindings.values() for item in bound['skills']}
        layer.history.commit("Skills of each kind and an old skipped rule")

        def approve(text, replaces=None):
            identity, signoff = self.stored_directive(rt.experience.instructions, text, replaces)
            self.respond(signoff, "approve")
            with rt.database.transaction() as uow:
                rt.experience.settle(uow)
            with rt.database.read() as uow:
                return identity, latest(uow, "directive", identity)["evidence_json"]["application_id"]

        def publisher(application, files):
            prepared = prepare_application(layer, rt.worker.principal_id, application, files)
            args = {"application_id": application, "expected_revision": prepared["revision"],
                    "operation_id": new_id()}
            return lambda: rt.overseer.mutate("overseer_application_publish", rt.worker, args)

        def refused(files, why, *, replaces=None):
            identity, application = approve("Change " + new_id(), replaces)
            publish = publisher(application, files)
            head, kept = layer.history.status()["head"], (layer.root / rule).read_bytes()
            history = self.receipts(replaces) if replaces else None
            with self.assertRaises(DomainError) as error:
                publish()
            self.assertEqual(error.exception.code, "validation_error")
            self.assertIn(why, error.exception.message)
            self.assertEqual((layer.history.status()["head"], (layer.root / rule).read_bytes()), (head, kept))
            self.assertEqual(self.receipts(identity), ["pending", "approved"])
            if replaces:
                self.assertEqual(self.receipts(replaces), history)
            self.assertIsNone(layer.overseer.applications.get(application)["merge"])

        first, application = approve("Sign with B.")
        publisher(application, {rule: "é" * 1024})()  # exactly 2,048 bytes
        self.assertEqual(self.receipts(first), ["pending", "approved", "published"])

        refused({rule: "é" * 1024 + "a"}, "exceed 2048 bytes", replaces=first)
        refused({rule: "é" * 1500}, "exceed 2048 bytes", replaces=first)
        refused({unknown: "Short."}, "No installed skill has this key")
        with patch.object(skill_rules, "MAX_TOTAL_BYTES", 2048):
            # The new rule fits by itself and sorts first: the rule that applies now would fall off.
            refused({earlier: "Short."}, f"{rule} would be skipped")
        with patch.object(skill_rules, "MAX_TOTAL_BYTES", 100):
            refused({rule: "b" * 101}, "All skill preferences together exceed", replaces=first)

        # A rule counts only when agents would be handed the skill it lands in, with every file of that skill.
        send, greet, mail = (f"plugins/{name}/skills/{entry}/" for name, entry in (
            ("demo", "send"), ("notes", "greet"), ("imported-email-management", "email-management")))
        sent, greeted, mailed = (folder + name + ".md" for name in (
            "extension/demo/send", "plugin/notes/greet", "plugin/imported-email-management/email-management"))
        for key, skill, name in ((sent, send, "qorqut-plugin-send"), (greeted, greet, "qorqut-plugin-greet")):
            refused({key: "Short.", skill + "SKILL.md": skill_text(name, extra="extra: 1\n")},
                    "unsupported frontmatter")
            refused({key: "Short.", skill + "notes.md": "!`date`"}, "substitutions are not supported")
        # The email skill is judged as agents receive it: the placeholder filled in.
        long = "{{EMAIL_MANAGEMENT_HOME}}".ljust(590, "x")
        refused({mailed: "Short.", mail + "SKILL.md": skill_text("qorqut-plugin-email-management", f'"{long}"')},
                "bounded description")
        refused({folder + "role/imported-role-skills/operations-delegation.md": "Short."}, "retired")

        # The commit that is published is the one judged: a check checkout that holds anything else, from the
        # start or once the check has begun, refuses before there is a publication intent.
        consistent = HostAgenticView.consistent
        for during in (False, True):
            identity, application = approve("Change " + new_id(), first)
            publish = publisher(application, {rule: "é" * 1500})
            apps = layer.overseer.applications
            with apps.ctx.store.reader() as conn:
                execution = apps._last_execution(conn, application, 1)
            copied = apps._check_layer(execution, "pre_merge").root / rule
            head, history = layer.history.status()["head"], self.receipts(first)

            def shorten(view, reader, **kwargs):
                if view is not rt.agentic_view and copied.read_text() != "Short.":
                    copied.write_text("Short.")
                return consistent(view, reader, **kwargs)

            if not during:
                copied.write_text("Short.")
            with patch.object(HostAgenticView, "consistent", shorten), self.assertRaises(AgenticError) as error:
                publish()
            self.assertEqual(error.exception.code, "active_tree_changed")
            self.assertEqual((layer.history.status()["head"], self.receipts(identity), self.receipts(first)),
                             (head, ["pending", "approved"], history))
            self.assertIsNone(apps.get(application)["merge"])

        second, application = approve("Sign with C.", first)
        publish = publisher(application, {rule: "Sign with C."})
        publish()
        publish()
        self.assertEqual((layer.root / rule).read_text(), "Sign with C.")
        self.assertEqual(self.receipts(second), ["pending", "approved", "published"])
        self.assertEqual(self.receipts(first), ["pending", "approved", "published", "withdrawn"])

        third, application = approve("No signature rule.", second)
        publisher(application, {rule: None})()
        self.assertFalse((layer.root / rule).exists())
        self.assertEqual(self.receipts(third), ["pending", "approved", "published"])

        fourth, application = approve("Send nothing twice.")
        publish = publisher(application, {sent: "Send nothing twice.", greeted: "Greet once.", mailed: "Sign mail."})
        with patch.object(skill_rules, "rules_status", wraps=skill_rules.rules_status) as inventory, \
                patch.object(skill_rules, "apply_rules", wraps=skill_rules.apply_rules) as applied:
            publish()
        # What applies now and what would: one inventory each, and one application of all the written rules.
        self.assertEqual((inventory.call_count, applied.call_count), (2, 1))
        self.assertEqual(self.receipts(fourth), ["pending", "approved", "published"])

    def task(self):
        identity = new_id()
        self.write("INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) VALUES(NULL,?,?,?,?,?,?)",
                   (identity, "Linden contract", "open", self.lead, COVERED, COVERED))
        return identity

    def stamp_thread(self, text, when):
        self.write("UPDATE owner_conversation_messages SET created_at=? WHERE body=?", (when, text))

    def table(self, title="Suppliers"):
        identity = new_id()
        self.write('INSERT INTO "data_tables"(project_id,id,title,columns_json,created_by,created_at,updated_at) '
                   "VALUES(NULL,?,?,'[]',?,?,?)", (identity, title, self.lead, COVERED, COVERED))
        return identity

    def focus_card(self, title, when, notes):
        """The owner's Focus board, as the service has it, with a card and the owner's notes on it."""
        from qorqut.inbox.attention import AttentionBoard
        labels = {"signoff": "Renew the domain", "task": "Linden contract", "table": "Suppliers", "focus_card": title}
        legacy = SimpleNamespace(app=self.runtime.application, signoffs=self.runtime.signoffs,
                                 resolve=lambda ctx, found, uow: {**found, "label": labels[found["type"]], "project_slug": None})
        self.runtime.application.attention = AttentionBoard(legacy).register()
        identity = new_id()
        self.write("INSERT INTO focus_cards(id,source_key,position,created_by,created_at,updated_at,display_name) "
                   "VALUES(?,?,?,?,?,?,?)", (identity, "card-" + identity, 1, self.owner, when, when, title))
        for number, body, written in notes:
            self.write("INSERT INTO focus_notes(id,card_id,body,created_by,created_at) VALUES(?,?,?,?,?)",
                       (number, identity, body, self.owner, written))
        return identity

    def note(self, item, on, onto, body, who, when):
        """One note the owner, or an agent, wrote in the discussion on a Task or a table."""
        self.write("INSERT INTO thread_messages(project_id,id,item_type,item_id,kind,body,author_id,recorder_id,created_at) "
                   "VALUES(NULL,?,?,?,?,?,?,?,?)", (item, on, onto, "comment", body, who, who, when))

    # ----- tests -----------------------------------------------------------------------------------------------------

    def test_the_owners_words_in_every_chat_come_back_exactly_in_time_order(self):
        first, offset = self.turn(self.lead, "Send the Linden contract today.", at(9))
        second, _ = self.turn(self.worker, "Also chase the invoice.\nBefore noon.", at(10), via="chat")
        self.answer(self.lead, offset, at(9, 5), "Sent the contract to Linden.")
        result = self.read()
        self.assertEqual([(item["id"], item["channel"], item["via"], item["text"], item["agent"]["id"]) for item in result["items"]], [
            (first, "chat", "typed", "Send the Linden contract today.", self.lead),
            (second, "chat", "chat", "Also chase the invoice.\nBefore noon.", self.worker)])
        self.assertEqual(result["items"][0]["followed_by"]["reply"], {"at": at(9, 5), "preview": "Sent the contract to Linden."})
        self.assertIsNone(result["items"][1]["followed_by"]["reply"])
        self.assertEqual((result["nothing_matched"], result["next_cursor"], result["chat_covered_from"]), (1, None, COVERED))
        self.assertEqual((result["since"], result["until"]), ("2026-11-11T18:00:00.000000Z", "2026-11-12T18:00:00.000000Z"))
        self.assertEqual(result["gaps"], [])
        # The owner reads the same list.
        self.assertEqual(self.read(ctx=self.runtime.owner)["items"], result["items"])

    def test_the_period_is_hours_a_since_until_range_or_the_last_n_messages(self):
        ids = [self.turn(self.lead, f"Message {hour}", at(hour))[0] for hour in (3, 9, 12, 15)]
        listed = lambda **args: [item["id"] for item in self.read(args)["items"]]
        self.assertEqual(listed(hours=4), ids[3:])
        self.assertEqual(listed(since="2026-11-12T10:00:00+01:00", until=at(13)), ids[1:3])
        self.assertEqual(listed(last_n=2), ids[2:])
        self.assertEqual(listed(agent_id=self.worker), [])
        early = self.read({"hours": 24 * 5})
        self.assertEqual(early["gaps"], [{"code": "chat_not_indexed_before", "at": COVERED,
                                          "message": "The owner's chat messages written before chat indexing began are not read."}])
        for bad in ({"hours": 2, "since": at(1)}, {"since": "2026-11-12T10:00:00"}, {"since": at(14), "until": at(13)},
                    {"last_n": 2, "cursor": "abc"}):
            self.assertEqual(self.refused(self.runtime.coordinator, args=bad), "validation_error", bad)

    def test_what_the_service_typed_into_a_session_is_not_the_owners_and_what_he_typed_there_stays_his(self):
        self.opened()
        derived = lambda name: str(uuid5(NAMESPACE_URL, name))
        words = "Message from your manager:\n\nGet the quotes."
        first, _ = self.turn(self.lead, "Get me quotes.", at(8), via="chat")
        brief, _ = self.turn(self.worker, "Research: get the quotes.", at(9), uuid=derived("brief"))
        told, _ = self.turn(self.worker, words, at(10), via="direct_message", sender=self.lead)
        again, _ = self.turn(self.worker, words, at(11), uuid=derived("reopened"))
        # Typed in the session's own client: his, also when it reads like the manager's, and also a possibly private one.
        his = [self.turn(self.worker, text, at(12, minute), redacted=hidden)[0] for minute, (text, hidden) in enumerate(
            (("Only two quotes.", False), (words, False), ("Research: get the quotes.", False), ("secret-code-4417", True)))]
        telegram, _ = self.turn(self.lead, "And the quotes?", at(13), via="telegram")

        listed = self.read()
        self.assertEqual([(item["id"], item["by"]) for item in listed["items"]],
                         [(identity, "owner") for identity in (first, *his, telegram)])
        self.assertEqual(listed["left_out"], [{"why": "to_sessions", "matches": 3, "with": {"agent_id": "the session's id"}}])
        # The newest N are N of the owner's, and the count is of the time they reach back to.
        newest = self.read({"last_n": 5})
        self.assertEqual(([item["id"] for item in newest["items"]], newest.get("left_out")), ([*his, telegram], None))
        # Asked for by the session, all of it is there with who wrote it.
        session = self.read({"agent_id": self.worker})
        self.assertEqual([(item["id"], item["by"]) for item in session["items"]],
                         [(identity, "ordubashy") for identity in (brief, told, again)] + [(identity, "owner") for identity in his])
        self.assertNotIn("left_out", session)
        self.assertEqual(self.read({"id": brief}, operation="conversation_history_get")["item"]["by"], "ordubashy")

        found = self.read({"query": "quotes"})
        self.assertEqual({item["id"] for item in found["items"]}, {first, *his[:3], telegram})
        self.assertEqual(found["left_out"], [{"why": "to_sessions", "matches": 3, "with": {"agent_id": "the session's id"},
                                              "agent_ids": [self.worker]}])
        self.assertEqual({item["id"] for item in self.read({"query": "quotes", "agent_id": self.worker, "by": "ordubashy"})["items"]},
                         {brief, told, again})
        # The session's handoff still holds what it works from.
        with self.runtime.database.read() as uow:
            own = self.runtime.owner_inputs.addressed(self.runtime.worker, uow, since=at(8), until=at(14))
            self.assertEqual([(item["id"], item["by"]) for item in own], [(item["id"], item["by"]) for item in session["items"]])
            with self.assertRaises(DomainError):        # nobody acts on a manager's message as on the owner's
                self.runtime.owner_inputs.named(self.runtime.coordinator, "owner_chat", told, uow)

    def test_a_message_delivered_under_its_own_id_is_its_senders_whatever_its_words_and_place(self):
        self.opened()
        words = "Message from your manager:\n\nPause."
        key = str(uuid5(NAMESPACE_URL, "opened by the owner"))
        opening, _ = self.turn(self.worker, words, at(9), uuid=key)         # indexed before its input was admitted
        with self.runtime.database.transaction() as uow:
            conn = uow.connection
            request = InputRequest(self.worker, "chat", new_id(), words, principal_id=self.owner)
            sent = store.insert_input(conn, self.session(conn, self.worker), request, store.request_hash(request), state=STATE_SUBMITTING)
            store.settle_input(conn, sent["id"], STATE_SUBMITTED, None, {"message_uuid": key}, (STATE_SUBMITTING,))
        self.assertEqual([(item["id"], item["by"]) for item in self.read()["items"]], [(opening, "owner")])
        # The same words from both: each turn belongs to the input that was delivered as it.
        with self.runtime.database.transaction() as uow:
            conn, told = uow.connection, {}
            for sender, via in ((self.lead, "direct_message"), (self.owner, "chat")):
                request = InputRequest(self.worker, via, new_id(), "Go on.", principal_id=sender)
                sent = store.insert_input(conn, self.session(conn, self.worker), request, store.request_hash(request), state=STATE_SUBMITTING)
                told[sender] = new_id()
                store.settle_input(conn, sent["id"], STATE_SUBMITTED, None, {"message_uuid": told[sender]}, (STATE_SUBMITTING,))
            for minute, sender in enumerate((self.owner, self.lead)):
                turn = store.insert_owner_turn(conn, lineage=projection.Lineage(self.worker, "claude", "session", "archive"),
                    kind="native_id", key=told[sender], session_id=None, receipt_id="receipt", offset=1000 + minute, length=1,
                    occurred_at="2099-01-01T00:00:00Z", digest=store.text_digest("Go on."), chars=6)
                self.assertEqual(store.sender_of(conn, self.worker, turn["input_id"], told[sender]),
                                 None if sender == self.owner else self.lead)

    def test_a_codex_session_is_opened_by_its_manager_and_an_agents_start_line_is_the_services(self):
        self.turn(self.lead, "Take up your work: read your Todo and inbox and continue.", at(8), uuid=str(uuid5(NAMESPACE_URL, "start")))
        self.assertEqual([item["by"] for item in self.read({"agent_id": self.lead})["items"]], ["service"])
        self.assertEqual(self.read()["items"], [])
        self.opened()
        texts = {self.turn(self.worker, text, at(hour), provider="codex")[0]: text for hour, text in (
            (9, "Research: get the quotes."), (10, "Only two quotes."), (11, "Message from your manager:\n\nThree."))}
        with patch.object(_Reading, "turn_text", lambda reading, row: texts[row["item"]]):
            session = self.read({"agent_id": self.worker})["items"]
        self.assertEqual([(item["id"], item["by"]) for item in session], list(zip(texts, ("ordubashy", "owner", "ordubashy"))))

    def test_the_newest_messages_that_do_not_fit_one_page_are_reached_by_its_cursor(self):
        ids = [self.turn(self.lead, "y" * 2000, at(12, minute))[0] for minute in range(25)]
        page = self.read({"last_n": 24})
        rest = self.read({"cursor": page["next_cursor"]})
        self.assertEqual([item["id"] for item in page["items"] + rest["items"]], ids[1:])
        self.assertIsNone(rest["next_cursor"])

    def test_a_time_shown_to_the_minute_and_given_back_skips_no_message(self):
        ids = [self.turn(self.lead, f"Message {second}", f"2026-11-12T10:15:{second}.000000Z")[0] for second in (10, 50)]
        listed = lambda **args: [item["id"] for item in self.read(args)["items"]]
        self.assertEqual((listed(since=at(9), until="2026-11-12T10:15Z"), listed(since="2026-11-12T10:15Z", until=at(11))), (ids, ids))
        self.assertEqual(listed(since=at(9), until="2026-11-12T10:15:30Z"), ids[:1])
        self.assertEqual(listed(hours=1, until="2026-11-12T11:15Z"), ids)

    def test_pages_keep_their_period_and_long_text_is_cut_until_it_is_asked_for(self):
        long_text = "x" * 5000
        ids = [self.turn(self.lead, long_text if hour == 10 else f"Message {hour}", at(hour))[0] for hour in (9, 10, 11)]
        page = self.read({"limit": 2})
        self.assertEqual([item["id"] for item in page["items"]], ids[:2])
        cut = page["items"][1]
        self.assertEqual((len(cut["text"]), cut["chars"], cut["truncated"]), (2000, 5000, True))
        rest = self.read({"limit": 2, "cursor": page["next_cursor"]})
        self.assertEqual(([item["id"] for item in rest["items"]], rest["next_cursor"], rest["since"]), (ids[2:], None, page["since"]))
        self.assertEqual(self.refused(self.runtime.coordinator, args={"limit": 3, "channels": ["chat"], "cursor": page["next_cursor"]}),
                         "validation_error")
        full = self.read({"id": ids[1]}, operation="conversation_history_get")["item"]
        self.assertEqual((full["text"], full["truncated"], full["id"]), (long_text, False, ids[1]))
        # A page stops before the transport would cut it, and the cursor passes nothing that is not on it.
        for minute in range(1, 30):
            ids.append(self.turn(self.worker, "y\u5b57" * 1000, at(12, minute))[0])
        for period in ({"limit": 100}, {"last_n": 100}):
            page, read = self.read(period), []
            while True:
                self.assertLessEqual(len(json.dumps(page["items"], separators=(",", ":"))), PAGE_CHARACTERS)
                read += [item["id"] for item in page["items"]]
                if not page["next_cursor"]:
                    break
                page = self.read({"limit": 100, "cursor": page["next_cursor"]})
            self.assertEqual(read, ids)

    def test_the_last_n_messages_with_much_text_go_on_to_the_newest_one(self):
        ids = [self.turn(self.worker, "y" * 2000, at(12, minute))[0] for minute in range(1, 31)]
        page = self.read({"last_n": 25})
        self.assertIsNotNone(page["next_cursor"])
        read = [item["id"] for item in page["items"]]
        while page["next_cursor"]:
            page = self.read({"cursor": page["next_cursor"]})
            read += [item["id"] for item in page["items"]]
        self.assertEqual(read, ids[5:])
        # Older messages than the ones asked for are no further page.
        self.assertIsNone(self.read({"last_n": 5})["next_cursor"])

    def test_private_threads_and_the_reply_that_followed(self):
        answered = create(self.runtime, "Did the supplier confirm?")
        reply(self.runtime, answered, "Yes, confirmed this morning.")
        open_chat = create(self.runtime, "And the second supplier?")
        self.stamp_thread("Did the supplier confirm?", at(9))
        self.stamp_thread("Yes, confirmed this morning.", at(9, 30))
        self.stamp_thread("And the second supplier?", at(11))
        self.write("UPDATE signoffs SET updated_at=?", (at(8),))
        result = self.read({"channels": ["thread"]})
        self.assertEqual([(item["channel"], item["text"], item["source"]["type"], item["source"]["id"]) for item in result["items"]], [
            ("thread", "Did the supplier confirm?", "signoff", answered["id"]),
            ("thread", "And the second supplier?", "signoff", open_chat["id"])])
        self.assertEqual(result["items"][0]["followed_by"]["reply"], {"at": at(9, 30), "preview": "Yes, confirmed this morning."})
        self.assertIsNone(result["items"][1]["followed_by"]["reply"])
        self.assertEqual(result["nothing_matched"], 1)
        self.assertEqual(self.read({"id": result["items"][0]["id"]}, operation="conversation_history_get")["item"]["text"],
                         "Did the supplier confirm?")
        # A retired per-worker channel is never read.
        self.write("UPDATE owner_conversations SET peer_agent_id=? WHERE source_id=?", (self.worker, open_chat["id"]))
        self.assertEqual([item["source"]["id"] for item in self.read({"channels": ["thread"]})["items"]], [answered["id"]])

    def test_the_text_of_a_named_message_is_read_for_the_coordinators_record_of_it(self):
        identity, _ = self.turn(self.worker, "From now on, send one summary.", at(12))
        service = OwnerInputs(self.runtime, clock=lambda: NOW)
        with self.runtime.database.read() as uow:
            self.assertEqual(service.said(self.runtime.coordinator, "owner_chat", identity, uow), "From now on, send one summary.")
        self.archives.clear()
        service = OwnerInputs(self.runtime, clock=lambda: NOW)
        self.runtime.native_chat = None
        with self.runtime.database.read() as uow:
            self.assertIsNone(service.said(self.runtime.coordinator, "owner_chat", identity, uow))

    def test_the_owners_message_to_the_inbox_is_read_by_its_id_alone(self):
        owner, agent = self.runtime.owner.principal_id, self.runtime.coordinator.principal_id
        for identity, sender in (("sent", owner), ("theirs", self.worker)):
            self.write("INSERT INTO inbox_events(source_type,source_id,actor_id,event_type,summary,created_at) "
                       "VALUES('agent_messages',?,?,'direct_message','',?)", (identity, sender, at(9)))
            self.write("INSERT INTO agent_messages(id,event_id,sender_id,recipient_id,thread_id,body,created_at,current_sender_id,"
                       "current_recipient_id) SELECT source_id,id,actor_id,?,source_id,'Is it sent?',created_at,actor_id,? "
                       "FROM inbox_events WHERE source_id=?", (agent, agent, identity))
        item = self.read({"id": "message:sent"}, operation="conversation_history_get")["item"]
        self.assertEqual((item["text"], item["at"], item["by"], item["agent"]["id"]), ("Is it sent?", at(9), "owner", agent))
        self.assertEqual(self.read()["items"], [])
        self.assertEqual(self.refused(self.runtime.coordinator, "conversation_history_get", {"id": "message:theirs"}), "not_found")

    def test_a_source_the_caller_cannot_read_now_is_left_out(self):
        create(self.runtime, "Did the supplier confirm?")
        self.stamp_thread("Did the supplier confirm?", at(9))
        with patch.object(PrivateConversations, "source_check", side_effect=DomainError("not_found", "Signoff does not exist")):
            self.assertEqual(self.read({"channels": ["thread"]})["items"], [])

    def test_the_owners_own_notes_are_listed_and_relays_are_not(self):
        signoff = create(self.runtime, "Opening message")
        self.stamp_thread("Opening message", at(7))
        task = self.task()
        for identity, author, recorder, body, when in (
                ("m1", self.owner, self.owner, "Use the blue logo.", at(9)),
                ("m2", self.owner, self.lead, "The owner said: use the blue logo.", at(9, 10)),
                ("m3", self.worker, self.worker, "Switched to the blue logo.", at(9, 20))):
            self.write("INSERT INTO thread_messages(project_id,id,item_type,item_id,kind,body,author_id,recorder_id,created_at) "
                       "VALUES(NULL,?,?,?,?,?,?,?,?)", (identity, "task", task, "comment", body, author, recorder, when))
        self.write("INSERT INTO signoff_notes(id,signoff_id,body,created_by,created_at) VALUES(?,?,?,?,?)",
                   ("n1", signoff["id"], "Approved, but cap it at 500.", self.owner, at(10)))
        with patch.object(PrivateConversations, "source_check", return_value=None):
            result = self.read({"channels": ["note"]})
        self.assertEqual([(item["id"], item["text"], item["source"]["type"], item["source"]["id"]) for item in result["items"]], [
            ("task-note:m1", "Use the blue logo.", "task", task),
            ("signoff-note:n1", "Approved, but cap it at 500.", "signoff", signoff["id"])])
        # The next comment in that discussion by someone else is the reply; a relay of the owner's words is not one.
        self.assertEqual(result["items"][0]["followed_by"]["reply"], {"at": at(9, 20), "preview": "Switched to the blue logo."})
        self.assertIsNone(result["items"][1]["followed_by"]["reply"])

    def test_record_changes_written_before_the_owners_next_message_are_attached(self):
        first, _ = self.turn(self.worker, "Close the Linden task.", at(9))
        second, _ = self.turn(self.worker, "Now open one for the invoice.", at(11))
        task = self.task()
        for identity, recorder, body, when in (("s1", self.worker, "Status: open -> done", at(9, 30)),
                                               ("s2", self.lead, "Workers changed", at(9, 40)),
                                               ("s3", self.worker, "Created", at(11, 30))):
            self.write("INSERT INTO thread_messages(project_id,id,item_type,item_id,kind,body,recorder_id,change_json,created_at) "
                       "VALUES(NULL,?,?,?,?,?,?,?,?)", (identity, "task", task, "system", body, recorder, "{}", when))
        with patch.object(PrivateConversations, "source_check", return_value=None):
            items = self.read()["items"]
        changes = lambda item: [(line["at"], line["change"], line["record"]["id"]) for line in item["followed_by"]["records"]]
        self.assertEqual(changes(items[0]), [(at(9, 30), "Status: open -> done", task)])
        self.assertEqual(changes(items[1]), [(at(11, 30), "Created", task)])
        # Without a readable record there is nothing to attach.
        with patch.object(PrivateConversations, "source_check", side_effect=DomainError("forbidden", "No access")):
            self.assertEqual(self.read()["items"][0]["followed_by"]["records"], [])

    def test_the_cards_and_sends_that_followed_are_listed_with_who_they_went_to(self):
        self.turn(self.lead, "Tell the supplier we accept.", at(9))
        self.turn(self.lead, "And the venue?", at(10))
        self.turn(self.lead, "Thanks.", at(12))
        runtime = self.runtime
        final = card(runtime, {"chat_name": "Supplier", "text": "We accept."}, at=at(9, 10), done=at(9, 30))
        card(runtime, {"chat_name": "Supplier", "text": "We accept the offer."}, at=at(9, 5), state="pending", superseded_by_id=final)
        asked = card(runtime, {}, at=at(10, 5), done=at(10, 20), state="answered", category="input_request", operation="signoffs_input_create",
                     preview_json=json.dumps({"title": "Which venue?", "input": {"choices": [{"id": "a", "label": "The hall"}]}}),
                     decision_json=json.dumps({"kind": "respond", "selected_choices": ["a"]}))
        failed = card(runtime, {"to": ["venue@example.test"], "subject": "Booking"}, at=at(10, 30), done=at(10, 31), execution="failed",
                      operation="fastmail_send")
        card(runtime, {"chat_name": "Someone else"}, by=runtime.worker, at=at(10, 40), done=at(10, 41))
        telegram(runtime, "t1", at(10, 50), body="The venue is asked.")
        first, second, third = self.read()["items"]
        shown = lambda item: [(line["id"], line["about"], line["result"], line.get("answer")) for line in item["followed_by"]["outcomes"]]
        # The replaced card counts as the one that was sent, once.
        self.assertEqual(shown(first), [(final, "to Supplier, “We accept.”", "completed", None)])
        self.assertEqual((first["followed_by"]["outcomes"][0]["at"], first["followed_by"]["outcomes"][0]["done_at"]), (at(9, 5), at(9, 30)))
        self.assertNotIn("note", first["followed_by"])
        self.assertEqual(shown(second), [
            (asked, "Which venue?", "answered", "The hall"),
            (failed, "to venue@example.test, subject “Booking”", "failed", None),
            ("t1", "to the owner, “The venue is asked.”", "sent", None)])
        # Where nothing is matched the item says that this proves nothing.
        self.assertEqual((third["followed_by"]["outcomes"], third["followed_by"]["note"]), ([], NOTHING_MATCHED))
        # A read that a limit cut says from when on, and the message alone is read further.
        with patch("qorqut.domains.owner_inputs.RECORD_SCAN", 2):
            self.assertIn(at(10, 5), self.read()["items"][1]["followed_by"]["note"])
        for minute in range(7):
            card(runtime, {"chat_name": f"Guest {minute}"}, at=at(12, 10 + minute), done=at(13))
        third = self.read()["items"][2]
        self.assertEqual((len(third["followed_by"]["outcomes"]), third["followed_by"]["more_outcomes"]), (5, 2))
        alone = self.read({"id": third["id"]}, operation="conversation_history_get")["item"]["followed_by"]
        self.assertEqual((len(alone["outcomes"]), "more_outcomes" in alone), (7, False))

    def test_what_the_owner_wrote_on_a_record_is_matched_with_the_cards_of_that_record(self):
        task, other = self.task(), self.task()
        self.note("m1", "task", task, "Tell them it is ready.", self.owner, at(9))
        self.note("m2", "task", other, "Leave this one.", self.owner, at(9))
        sent = card(self.runtime, {"chat_name": "Supplier"}, by=self.runtime.worker, at=at(9, 30), done=at(9, 40))
        card(self.runtime, {"chat_name": "Someone else"}, by=self.runtime.worker, at=at(9, 35), done=at(9, 41))
        self.write("INSERT INTO signoff_source_links(id,signoff_id,source_type,source_id,source_namespace,created_by,created_at) "
                   "VALUES(?,?,'task',?,'global',?,?)", (new_id(), sent, task, self.worker, at(9, 30)))
        self.write("INSERT INTO signoff_notes(id,signoff_id,body,created_by,created_at) VALUES(?,?,?,?,?)",
                   ("n1", sent, "Yes, send it.", self.owner, at(9, 36)))
        with patch.object(PrivateConversations, "source_check", return_value=None):
            found = {item["id"]: item["followed_by"] for item in self.read({"channels": ["note"]})["items"]}
        self.assertEqual({item: [line["id"] for line in followed["outcomes"]] for item, followed in found.items()},
                         {"task-note:m1": [sent], "task-note:m2": [], "signoff-note:n1": [sent]})
        self.assertEqual(found["task-note:m2"]["note"], NOTHING_MATCHED)

    def test_a_possibly_private_turn_has_no_text_and_one_broadcast_is_listed_once(self):
        hidden, _ = self.turn(self.lead, "secret-code-4417", at(9), redacted=True)
        self.turn(self.lead, "Team: stop all sends.", at(10), via="broadcast")
        self.turn(self.worker, "Team: stop all sends.", at(10), via="broadcast")
        result = self.read()
        private, broadcast = result["items"]
        self.assertEqual((private["id"], private["text"], private["chars"], private["redacted"]), (hidden, None, None, True))
        self.assertEqual(result["nothing_matched"], 1)
        self.assertEqual({broadcast["agent"]["id"], broadcast["also_to"][0]["id"]}, {self.lead, self.worker})
        self.assertNotIn("secret-code-4417", str(self.read({"id": hidden}, operation="conversation_history_get")))

    def test_an_archive_that_cannot_be_read_is_named_as_a_gap(self):
        listed, _ = self.turn(self.lead, "Send the contract.", at(9))
        self.archives[self.lead].records.clear()
        result = self.read()
        self.assertEqual((result["items"], [gap["code"] for gap in result["gaps"]]), ([], ["turn_not_found"]))
        self.assertEqual(self.refused(self.runtime.coordinator, "conversation_history_get", {"id": listed}), "operation_unavailable")
        self.assertEqual(self.refused(self.runtime.coordinator, "conversation_history_get", {"id": "chat:" + "0" * 64}), "not_found")
        self.assertEqual(self.refused(self.runtime.coordinator, "conversation_history_get", {"id": "other:1"}), "validation_error")

    def test_the_coordinators_own_messages_for_a_handoff_are_its_chat_and_the_private_threads(self):
        early, _ = self.turn(self.lead, "Send the contract.", at(8))
        mine, _ = self.turn(self.lead, "Chase the invoice.", at(10), via="chat")
        theirs, _ = self.turn(self.worker, "Worker, clean the list.", at(10, 30), via="chat")
        hidden, _ = self.turn(self.lead, "secret-code-4417", at(11), redacted=True)
        unread, _ = self.turn(self.lead, "Call the bank.", at(11, 30))
        self.archives[self.lead].records.pop()
        chat = create(self.runtime, "Did the supplier confirm?")
        self.stamp_thread("Did the supplier confirm?", at(12))
        with self.runtime.database.read() as uow:
            found = self.runtime.owner_inputs.addressed(self.runtime.coordinator, uow, since=at(9), until=at(13), ids=(early, "chat:" + "0" * 64))
            # Another agent gets its own chat, never the coordinator's chat, not even by id, and no private thread.
            own = self.runtime.owner_inputs.addressed(self.runtime.worker, uow, since=at(9), until=at(13), ids=(early,))
        self.assertEqual([(item["id"], item["channel"], item["text"]) for item in own], [(theirs, "chat", "Worker, clean the list.")])
        # Its own chat only, a message named by id from before the period, and a message without text keeps its place.
        self.assertEqual([(item["id"], item["channel"], item["text"], item["redacted"]) for item in found[:4]], [
            (early, "chat", "Send the contract.", False), (mine, "chat", "Chase the invoice.", False),
            (hidden, "chat", None, True), (unread, "chat", None, False)])
        self.assertEqual((found[4]["channel"], found[4]["text"], found[4]["place"]),
                         ("thread", "Did the supplier confirm?", {"type": "signoff", "id": chat["id"], "project_id": None, "title": "A private thread"}))
        self.assertEqual(len(found), 5)

    def test_a_carried_id_is_still_listed_for_the_coordinator_and_the_owner_whatever_its_channel_or_agent(self):
        carried, _ = self.turn(self.lead, "Send the contract.", at(8))
        theirs, _ = self.turn(self.worker, "Clean the list.", at(8, 30), via="chat")
        create(self.runtime, "Earlier question?")
        self.stamp_thread("Earlier question?", at(7))
        with self.runtime.database.read() as uow:
            thread = "thread:" + uow.connection.execute("SELECT id FROM owner_conversation_messages WHERE body=?", ("Earlier question?",)).fetchone()[0]
            for ctx in (self.runtime.coordinator, self.runtime.owner):
                found = self.runtime.owner_inputs.addressed(ctx, uow, since=at(9), until=at(13), ids=(carried, thread, theirs))
                self.assertEqual([(item["id"], item["channel"]) for item in found], [(thread, "thread"), (carried, "chat"), (theirs, "chat")])

    def test_the_coordinators_handoff_lists_the_owners_notes_where_they_were_written(self):
        """The owner's notes on a card, a Task, a table and a focus card are messages a handoff answers for; an agent's own
        note in a discussion is not one of them, and another agent's handoff lists no notes at all."""
        from qorqut.domains.compaction_handoff import where
        signoff = create(self.runtime, "Opening message")
        task, table = self.task(), self.table()
        self.focus_card("Cash flow", at(12), [("f1", "Chase the bank.", at(12))])
        self.write("INSERT INTO signoff_notes(id,signoff_id,body,created_by,created_at) VALUES('n1',?,?,?,?)",
                   (signoff["id"], "Approved, but cap it at 500.", self.owner, at(10)))
        self.note("t1", "task", task, "Get quotes from all three.", self.owner, at(9))
        self.note("t2", "table", table, "Two suppliers only.", self.owner, at(11))
        self.note("t3", "task", task, "Ordered the quotes.", self.lead, at(9, 30))
        with self.runtime.database.read() as uow, patch.object(PrivateConversations, "source_check", return_value=None):
            # The owner reads the coordinator's list; the Focus board is a dashboard read, so its note has a place here.
            found = self.runtime.owner_inputs.addressed(self.runtime.owner, uow, since=at(8), until=at(13))
            own = self.runtime.owner_inputs.addressed(self.runtime.worker, uow, since=at(8), until=at(13))
        self.assertEqual([(item["id"], item["channel"], item["text"], where(item)) for item in found], [
            ("task-note:t1", "note", "Get quotes from all three.", 'note on Task "Linden contract"'),
            ("signoff-note:n1", "note", "Approved, but cap it at 500.", 'note on card "Renew the domain"'),
            ("task-note:t2", "note", "Two suppliers only.", 'note on table "Suppliers"'),
            ("focus-note:f1", "note", "Chase the bank.", 'note on focus card "Cash flow"')])
        self.assertEqual(found[1]["place"], {"type": "signoff", "id": signoff["id"], "project_id": None, "title": "Renew the domain"})
        self.assertEqual(own, [])

    def test_a_note_named_by_its_id_is_listed_before_the_period_and_never_for_another_agent(self):
        """A handoff carries a note it left open by the id of that note, whatever kind of note it is. A note whose record the
        caller may not read now is still listed, without text, as a chat message that cannot be read is."""
        signoff = create(self.runtime, "Opening message")
        task = self.task()
        self.focus_card("Cash flow", at(7), [("f1", "Chase the bank.", at(7))])
        self.write("INSERT INTO signoff_notes(id,signoff_id,body,created_by,created_at) VALUES('n1',?,?,?,?)",
                   (signoff["id"], "Cap it at 500.", self.owner, at(7)))
        self.note("t1", "task", task, "Get quotes.", self.owner, at(7, 10))
        carried = ("signoff-note:n1", "task-note:t1", "focus-note:f1", "task-note:missing")
        with self.runtime.database.read() as uow, patch.object(PrivateConversations, "source_check", return_value=None):
            found = self.runtime.owner_inputs.addressed(self.runtime.coordinator, uow, since=at(9), until=at(13), ids=carried)
            own = self.runtime.owner_inputs.addressed(self.runtime.worker, uow, since=at(9), until=at(13), ids=carried)
        self.assertEqual([(item["id"], item["channel"], item["text"]) for item in found], [
            ("focus-note:f1", "note", None), ("signoff-note:n1", "note", "Cap it at 500."), ("task-note:t1", "note", "Get quotes.")])
        self.assertEqual(own, [])

    def role(self, role):
        """Give the fixture's worker another role."""
        self.write("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.role.id',?) WHERE agent_id=?", (role, self.worker))

    def test_a_worker_reads_the_owners_messages_in_its_own_chat_by_id_and_gets_the_message_alone(self):
        long = "Clean the list. " * 500
        mine, offset = self.turn(self.worker, long, at(10), via="chat")
        self.answer(self.worker, offset, at(10, 5))
        hidden, _ = self.turn(self.worker, "secret-code-4417", at(11), redacted=True)
        for role in ("learning-applier",):
            self.role(role)
            self.assertEqual(self.read({"id": mine}, ctx=self.runtime.worker, operation="conversation_history_get")["item"], {
                "id": mine, "at": at(10), "channel": "chat", "by": "owner", "text": long, "chars": len(long), "truncated": False,
                "redacted": False}, role)
        withheld = self.read({"id": hidden}, ctx=self.runtime.worker, operation="conversation_history_get")["item"]
        self.assertEqual((withheld["text"], withheld["redacted"]), (None, True))

    def test_a_worker_is_refused_every_other_message_and_not_told_whether_it_exists(self):
        self.role("learning-applier")
        theirs, _ = self.turn(self.lead, "Send the contract.", at(9))
        create(self.runtime, "Did the supplier confirm?")
        with self.runtime.database.read() as uow:
            thread = "thread:" + uow.connection.execute("SELECT id FROM owner_conversation_messages").fetchone()[0]
        own_reply = self.said(self.worker, "Cleaned.", at(10))
        answers = []
        for identity in (theirs, thread, own_reply, "task-note:" + new_id(), "chat:" + "0" * 64):
            result = self.runtime.application.invoke(self.runtime.worker, "conversation_history_get",
                                                     {"scope": "global", "id": identity}, InvocationOptions(idempotency_key=new_id()))
            answers.append((plain(result.error)["code"], plain(result.error)["message"]))
        self.assertEqual(set(answers), {("forbidden", "You may read here only the messages sent to you in your own chat")})

    def test_only_the_owner_and_the_coordinator_in_person_may_read(self):
        self.turn(self.lead, "Send the contract.", at(9))
        for operation, args in (("conversation_history_search", {}), ("conversation_history_get", {"id": "chat:" + "0" * 64})):
            self.assertEqual(self.refused(self.runtime.worker, operation, args), "forbidden")
        self.role("watcher")
        mine, _ = self.turn(self.worker, "Watch the mail.", at(9), via="chat")
        self.assertEqual(self.refused(self.runtime.worker, "conversation_history_get", {"id": mine}), "forbidden")

    # ----- the search ------------------------------------------------------------------------------------------------

    def test_a_search_returns_the_messages_of_both_sides_that_hold_every_word_newest_first(self):
        asked, _ = self.turn(self.lead, "Send the Linden contract today.", at(9))
        told = self.said(self.lead, "The Linden contract went out at noon; the card on file paid the fee.", at(9, 5))
        self.said(self.lead, "Linden contract checked again, nothing new.", at(9, 30), origin="nudge")
        self.said(self.worker, "The Linden invoice is paid.", at(10))
        self.said(self.worker, "Linden contract folder tidied.", at(10, 30), origin="nudge")      # a worker's own chatter
        chat = create(self.runtime, "Where is the Linden contract kept?")
        reply(self.runtime, chat, "The contract is in the Linden folder.")
        self.stamp_thread("Where is the Linden contract kept?", at(12))
        self.stamp_thread("The contract is in the Linden folder.", at(12, 5))
        result = self.read({"query": "linden CONTRACT"})
        self.assertEqual([(item["channel"], item["by"], item["at"]) for item in result["items"]], [
            ("thread", "ordubashy", at(12, 5)), ("thread", "owner", at(12)), ("chat", "ordubashy", at(9, 30)),
            ("chat", "ordubashy", at(9, 5)), ("chat", "owner", at(9))])
        self.assertEqual((result["items"][3]["id"], result["items"][4]["id"]), (told, asked))
        self.assertEqual((result["words"], result["order"], result["more"]), (["linden", "contract"], "newest_first", False))
        self.assertEqual(result["items"][3]["excerpt"], "The Linden contract went out at noon; the card on file paid the fee.")
        self.assertEqual(result["items"][0]["source"]["type"], "signoff")
        self.assertEqual(result["items"][4]["agent"]["id"], self.lead)
        self.assertNotIn("text", result["items"][0])
        self.assertEqual(result["by"], "both")
        # One side alone: what the owner wrote, or what Ordubashy wrote.
        sides = {by: [(item["channel"], item["by"], item["at"]) for item in self.read({"query": "linden", "by": by})["items"]]
                 for by in ("owner", "ordubashy")}
        self.assertEqual(sides["owner"], [("thread", "owner", at(12)), ("chat", "owner", at(9))])
        self.assertEqual(sides["ordubashy"], [("thread", "ordubashy", at(12, 5)), ("chat", "ordubashy", at(9, 30)),
                                              ("chat", "ordubashy", at(9, 5))])
        for other in ("agent", "coordinator"):
            self.assertEqual(self.refused(self.runtime.coordinator, args={"query": "linden", "by": other}), "validation_error")
        self.assertEqual(self.read({"query": "linden", "by": "owner"})["by"], "owner")
        # by narrows a search; the list is of the owner's messages already.
        self.assertEqual(self.refused(self.runtime.coordinator, args={"by": "owner"}), "validation_error")
        # Another agent's reply is not part of this conversation, even when it answered the owner.
        self.assertEqual(self.read({"query": "invoice"})["items"], [])
        # The default period is four days back; it is named in the answer.
        self.assertEqual((result["since"], result["searched_from"]), ("2026-11-08T18:00:00.000000Z", "2026-11-08T18:00:00.000000Z"))
        # The owner searches the same conversation.
        self.assertEqual(self.read({"query": "linden contract"}, ctx=self.runtime.owner)["items"], result["items"])

    def test_every_word_must_appear_and_a_word_matches_only_where_a_word_starts(self):
        self.turn(self.lead, "Check the fastmail inbox for the hotel reservation.", at(9))
        found = lambda query: len(self.read({"query": query})["items"])      # noqa: E731
        self.assertEqual([found("reserv"), found("hotel inbox"), found("mail"), found("hotel flight")], [1, 1, 0, 0])
        self.assertEqual(self.refused(self.runtime.coordinator, args={"query": "..."}), "validation_error")
        self.assertEqual(self.refused(self.runtime.coordinator, args={"query": " ".join(f"w{n}" for n in range(13))}),
                         "validation_error")

    def test_the_search_period_is_days_and_more_says_when_the_limit_cut_it(self):
        self.turn(self.lead, "Renew the Linden domain.", "2026-11-10T09:00:00.000000Z")
        self.turn(self.lead, "Did the Linden domain renew?", at(9))
        self.turn(self.lead, "Linden wrote back.", at(10))
        times = lambda args: [item["at"] for item in self.read({"query": "linden", **args})["items"]]      # noqa: E731
        self.assertEqual(times({}), [at(10), at(9), "2026-11-10T09:00:00.000000Z"])
        self.assertEqual(times({"days": 1}), [at(10), at(9)])
        self.assertEqual(times({"hours": 8}), [at(10)])
        self.assertEqual(times({"since": "2026-11-10T00:00:00Z", "until": "2026-11-11T00:00:00Z"}), ["2026-11-10T09:00:00.000000Z"])
        cut = self.read({"query": "linden", "limit": 2})
        self.assertEqual(([item["at"] for item in cut["items"]], cut["more"]), ([at(10), at(9)], True))
        for args in ({"last_n": 5}, {"cursor": "x"}, {"limit": 51}, {"days": 2, "hours": 3}):
            self.assertEqual(self.refused(self.runtime.coordinator, args={"query": "linden", **args}), "validation_error", args)
        # The list takes days as well.
        self.assertEqual(len(self.read({"days": 3})["items"]), 3)

    def test_a_search_that_finds_nothing_counts_what_its_own_arguments_left_out(self):
        self.turn(self.lead, "Did Quenby write?", at(9))
        self.said(self.lead, "Quenby wrote on Monday.", "2026-11-02T09:00:00.000000Z")
        self.said(self.lead, "x " * 100 + "then Quenby wrote again.", "2026-11-01T09:00:00.000000Z")
        self.said(self.lead, "Quenby wrote first.", "2026-10-01T09:00:00.000000Z")       # further back than the look goes
        self.turn(self.worker, "Ask Tarquin.", at(9))
        create(self.runtime, "Where is Ottoline?")
        self.stamp_thread("Where is Ottoline?", at(12))
        for args, expected in (
                ({"query": "quenby", "by": "ordubashy", "hours": 12}, [("other_side", 1), ("older", 2)]),
                ({"query": "quenby", "by": "ordubashy", "days": 2, "limit": 1}, [("other_side", 1), ("older", 1)]),
                ({"query": "tarquin", "agent_id": self.lead}, [("other_agents", 1)]),
                ({"query": "ottoline", "channels": ["chat", "note"]}, [("other_channels", 1)])):
            found = self.read(args)
            self.assertEqual((found["items"], [(line["why"], line["matches"]) for line in found["left_out"]]), ([], expected))
            self.assertNotIn("near_spellings", found)
            for line in found["left_out"]:
                # The call it names is complete, and it returns exactly the messages that were counted.
                shown = self.read(line["with"])
                self.assertEqual((len(shown["items"]), shown["more"]), (line["matches"], line.get("more", False)), line)
        self.assertEqual([line.get("more") for line in self.read({"query": "quenby", "by": "ordubashy", "limit": 1})["left_out"]],
                         [None, True])
        # Nothing further back either: the answer says how far that holds.
        nothing = self.read({"query": "zebedee"})
        self.assertEqual((nothing["since"][:10], nothing["searched_from"][:10]), ("2026-11-08", "2026-10-13"))
        self.assertFalse({"left_out", "near_spellings"} & set(nothing))
        with patch("qorqut.domains.owner_inputs.LOOK_SECONDS", 0):
            # Out of time, only what needs no archive is counted, and the answer claims no more than was read.
            late = self.read({"query": "quenby", "by": "ordubashy", "hours": 12})["left_out"]
            self.assertEqual([(line["why"], line["matches"], line.get("more")) for line in late], [("older", 1, True)])
            self.assertEqual(len(self.read(late[0]["with"])["items"]), 1)
            self.assertEqual(self.read({"query": "wrote again", "hours": 12})["searched_from"], "2026-11-02T09:00:00.000000Z")

    def test_a_search_that_finds_nothing_names_the_words_spelled_alike(self):
        told = self.said(self.lead, "Katja Lindqvist signed.", at(9))
        self.assertEqual(self.read({"query": "Катя"})["near_spellings"]["words"],
                         [{"asked": "Катя", "written": "Katja", "in": [{"id": told, "at": at(9)}]}])
        # A search that found something reads and says nothing more.
        with patch("qorqut.domains.owner_inputs.near_spellings") as near, patch.object(OwnerInputs, "unfound") as unfound:
            self.assertEqual(set(self.read({"query": "katja"})), {
                "query", "words", "by", "since", "until", "channels", "order", "items", "more", "searched_from",
                "chat_covered_from", "gaps"})
            self.assertEqual(len(self.read({"days": 3})["items"]), 0)
            self.assertFalse(near.called or unfound.called)

    def test_a_search_that_finds_nothing_tells_nothing_of_a_message_the_caller_may_not_read(self):
        self.turn(self.lead, "the code is with Quenby", at(9), redacted=True)
        self.said(self.lead, "Saved the code of Quenby.", at(9, 1))
        create(self.runtime, "Did Ottoline confirm?")
        self.stamp_thread("Did Ottoline confirm?", at(12))
        with patch.object(PrivateConversations, "source_check", side_effect=DomainError("not_found", "Signoff does not exist")):
            for query in ("quenby", "quenbi", "ottoline", "otoline"):
                for args in ({}, {"by": "ordubashy"}, {"by": "owner"}, {"channels": ["note"]}, {"since": at(17)}):
                    found = self.read({"query": query, **args})
                    self.assertEqual((found["items"], found.get("left_out"), found.get("near_spellings")), ([], None, None),
                                     (query, args))

    def test_a_reply_is_read_in_full_with_the_owner_message_it_came_after(self):
        asked, _ = self.turn(self.lead, "Which card paid the Linden fee?", at(9))
        told = self.said(self.lead, "The card ending 5521 paid it. " + "x" * 400, at(9, 5))
        hit = self.read({"query": "card 5521"})["items"][0]
        self.assertEqual((hit["id"], hit["chars"], len(hit["excerpt"]) < 260), (told, 430, True))
        item = self.read({"id": told}, operation="conversation_history_get")["item"]
        self.assertEqual((item["by"], item["channel"], item["chars"], item["truncated"], item["text"][:29]),
                         ("ordubashy", "chat", 430, False, "The card ending 5521 paid it."))
        self.assertEqual(item["after"], {"id": asked, "at": at(9), "preview": "Which card paid the Linden fee?"})
        self.assertNotIn("followed_by", item)
        # A thread message of the coordinator opens by its id too.
        chat = create(self.runtime, "Where is the Linden contract kept?")
        reply(self.runtime, chat, "In the Linden folder.")
        self.stamp_thread("In the Linden folder.", at(12))
        answer = next(hit for hit in self.read({"query": "linden folder"})["items"] if hit["by"] == "ordubashy")
        opened = self.read({"id": answer["id"]}, operation="conversation_history_get")["item"]
        self.assertEqual((opened["by"], opened["text"]), ("ordubashy", "In the Linden folder."))
        # One message is read as its own bytes: every archive read names where it ends.
        self.assertTrue(self.archives[self.lead].ends and all(end is not None for end in self.archives[self.lead].ends))

    def test_a_reply_after_a_possibly_private_input_is_not_returned(self):
        self.turn(self.lead, "the door code is 4417", at(9), redacted=True)
        echoed = self.said(self.lead, "Saved the door code 4417.", at(9, 1))
        self.turn(self.lead, "Thanks.", at(9, 10))
        later = self.said(self.lead, "The door code is saved in Settings.", at(9, 11))
        self.assertEqual([item["id"] for item in self.read({"query": "door code"})["items"]], [later])
        self.assertEqual(self.refused(self.runtime.coordinator, "conversation_history_get", {"id": echoed}), "not_found")

    def test_among_agents_only_the_ordubashy_role_is_allowed_the_conversation(self):
        registry = self.runtime.application.registry
        for name in ("conversation_history_search", "conversation_history_get"):
            decide = lambda role, overrides=None: resolve_operation_policy(      # noqa: E731
                name, {}, overrides or {}, registry, role_id=role, scope="global")
            self.assertEqual((decide("ordubashy").mode, decide("ordubashy", {name: "deny"}).mode), ("allow", "deny"))
            for role in ("worker", None, *(("learning-applier",) if name.endswith("search") else ())):
                self.assertEqual((decide(role).mode, decide(role).provenance), ("deny", "conversation_history_ordubashy_only"), role)
                # No override opens it to another role.
                self.assertEqual(decide(role, {name: "allow"}).mode, "deny", role)
        # A worker may call the read by id; its handler limits it to the owner's messages in its own chat.
        for role in ("learning-applier",):
            self.assertEqual(resolve_operation_policy("conversation_history_get", {}, {}, registry, role_id=role, scope="global").mode,
                             "allow", role)
        # A worker that reached the handler all the same is refused there too.
        self.assertEqual(self.refused(self.runtime.worker, args={"query": "linden"}), "forbidden")

    def test_reading_writes_nothing(self):
        chat = create(self.runtime, "Did the supplier confirm?")
        reply(self.runtime, chat, "Yes.")
        self.turn(self.lead, "Send the contract.", at(9))
        # ``data_version`` moves when any other connection commits a change to any table. The watcher is therefore a connection
        # of its own, open for the whole test: a read takes its connection from the store's pool.
        watcher = self.runtime.database.dedicated_connection()
        self.addCleanup(watcher.close)
        version = lambda: watcher.execute("PRAGMA data_version").fetchone()[0]      # noqa: E731
        with self.runtime.database.read() as uow:
            reads = uow.connection.execute("SELECT count(*) FROM owner_conversation_reads").fetchone()[0]
        before = version()
        self.read(ctx=self.runtime.owner)
        self.read({"last_n": 5})
        self.read({"query": "contract"})
        self.assertEqual(version(), before, "a read committed a change to the store")
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT count(*) FROM owner_conversation_reads").fetchone()[0], reads)
            self.assertEqual(uow.connection.execute("SELECT count(*) FROM native_reads").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
