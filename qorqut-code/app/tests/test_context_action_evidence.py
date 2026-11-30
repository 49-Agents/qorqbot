"""Action evidence through the per-revision Action admission, authorized reads and Context publication.

The composed service no longer queues one Context input per Action revision (recorded Actions reach Context through the
daily Action digest), but the driver still files ``action`` inputs already in the queue. These tests wire the
per-revision admission in by hand so that path keeps its coverage."""
from copy import deepcopy
from dataclasses import replace
from functools import partial
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest import mock

from qorqut_context import Conflict, Context, bootstrap
from qorqut_context import input_modes as modes
from qorqut_context.integration.action_evidence import EXCERPT_BYTES, ActionEvidence
from qorqut_context.integration.driver import ContextQueueDriver, submission_of
from qorqut_context.integration.queue import transitions
from qorqut_context.integration.queue.queue import (action_payload, admit_action_revision, enqueue_action, input_view,
                                                    public_payload)
from qorqut_context.integration.service import ContextLocations, ContextSettings, compose_context
from qorqut_context.pipeline import PropagationError
from qorqut_context.runner import RunResult, RunnerConfig
from qorqut_operations.actions.operations import ActionOperations
from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import DomainError, InvocationContext, Principal, PolicyDecision, new_id, plain
from qorqut_operations.documents import library as document_library
from qorqut_operations.documents.library import SourceLibrary
from qorqut_operations.documents.operations import DocumentSources
from qorqut_operations.documents.store import DocumentStore
from qorqut_operations.items import ItemContribution, ItemResolver
from qorqut_operations.roles import ORDUBASHY_ROLE
from qorqut_operations.storage.database import Database
from qorqut_operations.tasks import TaskOperations, TaskPorts
from qorqut.composition.assembly import host_assembly
from qorqut.service.changes import ChangeFeed


def noop(*args, **kwargs):
    return None


class Policy:
    def __init__(self):
        self.denied = set()

    def resolve(self, ctx, descriptor, targets, uow):
        return PolicyDecision("deny" if descriptor.name in self.denied else "allow", "test")


class FilingRunner:
    """Deterministic model boundary: tests transport/publication, not an LLM quality score."""
    config = RunnerConfig()

    def __init__(self):
        self.calls = []
        self.fail_once = False

    def run(self, *, stage, instructions, payload, directory, tools=None, **kwargs):
        self.calls.append((stage, deepcopy(payload), instructions))
        if stage == "bootstrap":
            output = json.dumps({"node_ids": [item["record"]["id"] for item in payload["candidates"]]})
        elif self.fail_once:
            self.fail_once = False
            return RunResult("failed", "", "test-thread", "test-turn", self.config.model)
        else:
            meta = payload["source_change"]["private_context"]["action_metadata"]
            for name, args in (
                ("stage_action_associations", {"date": meta["occurred"]["at"],
                    "summary": "Owner sent the Example project request.", "associations": []}),
                ("stage_handoff_note", {"text": ""}),
                ("finish_propagation", {"status": "complete", "summary": "Filed the supplied occurrence and evidence.",
                                       "reassessed": []}),
            ):
                result = tools.dispatch(name, args)
                if not result["ok"]:
                    raise AssertionError(result)
            output = ""
        return RunResult("completed", output, "test-thread", "test-turn", self.config.model)


class ActionEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.db = Database(self.root / "state.sqlite", assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.project, self.document = new_id(), new_id(), new_id()
        self.ctx = InvocationContext(Principal(self.owner, "human"), source="dashboard",
            allowed_project_ids=frozenset({self.project}), global_capabilities=frozenset({"read_global_context"}))
        with self.db.transaction() as uow:
            uow.repository("principals").insert({"id": self.owner, "kind": "human", "display_name": "Synthetic owner"})
            uow.repository("installation").insert({"id": "service", "installation_id": new_id(),
                                                   "owner_principal_id": self.owner})
            uow.repository("projects").insert({"id": self.project, "name": "Example", "slug": "example",
                                                 "workspace": "example"})
            uow.repository("tasks", project_id=None).insert({"id": "evidence-task", "title": "Example request",
                "status": "working", "created_by": self.owner,
                "fields_json": {"$task": {"overview": "Request details: https://example.test/evidence"}}})
        self.registry, self.policy = OperationRegistry(), Policy()
        self.app = Application(self.db, self.registry, policy=self.policy)
        self.runner = FilingRunner()
        locations = ContextLocations(self.root / "context", self.root / "runtime", self.root / "questions.sqlite",
                                     self.root / "locks", self.root / "operations")
        self.composed = compose_context(self.app, locations, ContextSettings(runner=self.runner),
                                       instruct_roles=(), coordinator=lambda uow: self.owner)
        lookup = NS(resource=noop, resolve=noop, relationship_item=noop, fingerprint=noop)
        items = ItemResolver(self.app, [ItemContribution("test", ("task",), lookup)], candidates=NS(candidates=lambda *_: []))
        ports = TaskPorts(assignees=NS(protect=noop, owner_directed=lambda *_: False, worker_excluded=lambda *_: False),
            references=NS(types=(), host_types=(), resolve=noop, derived=noop),
            routing=NS(routes=lambda *_: ((), ()), snooze_routes=lambda *_: ()))
        self.tasks = TaskOperations(self.app, items, ports)
        self.actions = ActionOperations(self.app, self.tasks.note_references(), tasks=self.tasks,
                                        on_revision=partial(admit_action_revision, evidence=ActionEvidence(self.app)),
                                        clock=lambda: datetime(2026, 11, 10, 12, tzinfo=timezone.utc))
        for contribution in (self.tasks.contribution(), self.actions.contribution(), self.composed.queue.contribution()):
            for entry in contribution.entries:
                self.registry.declare(entry)
            for descriptor in contribution.descriptors:
                self.registry.register(descriptor)
        self.store = DocumentStore(self.db, operations_root=self.root / "sources",
                                  document_root=lambda project, path: self.root / "sources")
        self.library = SourceLibrary(self.store)
        sources = DocumentSources(self.store, self.library)
        self.registry.register(sources.descriptors["context_get"])
        # Only one source descriptor is registered here, so the port ``DocumentSources.register`` publishes is set by hand.
        self.app.document_library = self.library
        self.registry.freeze()
        self.path = self.root / "sources/context/evidence.md"
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"The request concerns Example. Evidence: https://example.test/evidence\n")
        with self.db.transaction() as uow:
            uow.repository("documents", project_id=self.project).insert({
                "id": self.document, "namespace": "project:" + self.project, "kind": "context_note",
                "path": "context/evidence.md", "content_hash": hashlib.sha256(self.path.read_bytes()).hexdigest(),
                "metadata_json": {"title": "Example request evidence"}})

    def invoke(self, name, args, **options):
        result = self.app.invoke(self.ctx, name, args, {"idempotency_key": new_id(), **options})
        self.assertEqual("ok", result.status, result.error)
        return plain(result.data)

    def record(self, **changes):
        return self.invoke("actions_record", {"text": "Owner sent the Example project request.",
            "category": "project-operational", "project_ids": [self.project], "real_time": "2026-11-04T10",
            "evidence": {"task": "evidence-task", "document": self.document, "url": "https://example.test/evidence",
                         "signoff": "accepted-signoff"}, **changes})

    def queued(self, result):
        with self.db.read() as uow:
            row = uow.connection.execute("SELECT * FROM context_inputs WHERE id=?", (result["context_input_id"],)).fetchone()
            return input_view(row, payload=True)

    def revision(self, result):
        payload = self.queued(result)["payload"]
        with self.db.read() as uow:
            return uow.repository("action_revisions", project_id=None).get(
                {"action_id": payload["action_ref"], "revision": result["revision"]})

    def metadata(self, result):
        return self.queued(result)["payload"]["action_metadata"]

    def test_admission_keeps_exact_revision_and_versioned_authorized_excerpts(self):
        result = self.record()
        revision, meta = self.revision(result), self.metadata(result)
        for field in ("occurred", "refs", "project_ids"):
            self.assertEqual(revision["snapshot_json"][field], meta[field])
        self.assertEqual(revision["created_at"], meta["recorded_at"])
        self.assertEqual("hour", meta["occurred"]["precision"])
        task, document = meta["evidence"]
        self.assertEqual(["available", "available"], [item["status"] for item in meta["evidence"]])
        self.assertIn("Request details", task["excerpt"])
        self.assertEqual(self.path.read_text(), document["excerpt"])
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), document["content_hash"])
        self.assertEqual(self.project, document["project_id"])
        self.assertEqual(1, document["revision"])
        self.assertEqual({"kind": "global"}, self.queued(result)["payload"]["scope"])
        self.assertNotIn("notes", task)
        envelope = action_payload(revision)
        envelope["action_metadata"]["refs"]["url"] = "changed"
        self.assertEqual("https://example.test/evidence", revision["snapshot_json"]["refs"]["url"])

    def test_supplied_metadata_cannot_forge_the_canonical_queue_payload(self):
        result = self.record()
        revision = self.revision(result)
        payload = action_payload(revision)
        payload["action_metadata"]["evidence"] = [{"excerpt": "forged"}]
        with self.db.transaction() as uow:
            with self.assertRaises(DomainError):
                enqueue_action(uow, action_id=revision["action_id"], revision=revision["revision"],
                               operation="add", payload=payload, capture_evidence=lambda _: self.fail("read before validation"))

    def test_policy_denial_scope_and_private_documents_do_not_leak_content(self):
        self.policy.denied = {"tasks_get", "context_get"}
        denied = self.metadata(self.record())["evidence"]
        self.assertEqual(["unavailable", "unavailable"], [item["status"] for item in denied])
        self.assertTrue(all(set(item) == {"kind", "id", "status", "observed_at"} for item in denied))
        self.policy.denied.clear()
        self.ctx = replace(self.ctx, allowed_project_ids=frozenset())
        # Preserve a reference without granting access or a project association.
        denied = self.metadata(self.record(category="global-operational", project_ids=[]))["evidence"]
        self.assertEqual("unavailable", denied[1]["status"])
        self.ctx = replace(self.ctx, allowed_project_ids=frozenset({self.project}))
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE documents SET kind='journal' WHERE id=?", (self.document,))
        private = self.metadata(self.record())["evidence"][1]
        self.assertEqual({"kind", "id", "status", "observed_at"}, set(private))
        self.assertEqual("unavailable", private["status"])

    def test_changed_bytes_are_unavailable_and_excerpts_have_utf8_byte_bounds(self):
        self.path.write_bytes(b"Unregistered changed bytes")
        self.assertEqual("unavailable", self.metadata(self.record())["evidence"][1]["status"])
        body = "é" * 6000
        self.path.write_bytes(body.encode())
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE documents SET content_hash=?,revision=2 WHERE id=?",
                                   (hashlib.sha256(self.path.read_bytes()).hexdigest(), self.document))
            uow.connection.execute("UPDATE tasks SET fields_json=?,revision=2 WHERE id=?",
                                   (json.dumps({"$task": {"overview": body}}), "evidence-task"))
        for item in self.metadata(self.record())["evidence"]:
            self.assertEqual(2, item["revision"])
            self.assertEqual(EXCERPT_BYTES, len(item["excerpt"].encode("utf-8")))
            self.assertTrue(item["truncated"])

    def test_a_task_id_resolves_in_the_scope_that_holds_the_task(self):
        result = self.record()
        revision = self.revision(result)
        with self.db.transaction() as uow:
            for owning in (None, self.project):
                revision["project_id"] = owning
                evidence = ActionEvidence(self.app)(self.ctx, revision, uow)
                self.assertEqual(("available", None), (evidence[0]["status"], evidence[0]["project_id"]))
            revision["snapshot_json"]["refs"]["task"] = "missing-task"
            self.assertEqual("unavailable", ActionEvidence(self.app)(self.ctx, revision, uow)[0]["status"])

    def test_correction_gets_new_evidence_withdrawal_does_not_reread_and_old_input_is_immutable(self):
        first = self.record()
        original = self.queued(first)
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE tasks SET title='Revised request',revision=2 WHERE id=?", ("evidence-task",))
        corrected = self.invoke("actions_correct", {"action_id": original["payload"]["action_ref"],
            "text": "Owner sent the corrected Example project request.", "real_time": "2026-11-05"},
            expected_revision=1)
        self.assertEqual(2, self.metadata(corrected)["evidence"][0]["revision"])
        self.assertEqual("day", self.metadata(corrected)["occurred"]["precision"])
        withdrawn = self.invoke("actions_withdraw", {"action_id": original["payload"]["action_ref"]}, expected_revision=2)
        self.assertTrue(self.metadata(withdrawn)["withdrawn"])
        self.assertNotIn("evidence", self.metadata(withdrawn))
        self.assertNotIn("text", self.queued(withdrawn)["payload"])
        self.assertEqual(original, self.queued(first))

    def test_metadata_reaches_both_model_stages_and_a_retry_but_is_never_published(self):
        result = self.record()
        queued = self.queued(result)
        context = Context.initialize(self.composed.locations.repository, self.composed.locations.runtime)
        self.runner.fail_once = True
        args, kwargs = submission_of(queued, "ev001")
        with self.assertRaises(PropagationError):
            self.composed.pipeline.submit_action(*args, **kwargs)
        # The model-only context is part of the submission: the same event cannot be resubmitted with different evidence.
        changed = deepcopy(kwargs)
        changed["private_context"]["action_metadata"]["evidence"][1]["excerpt"] = "Different evidence"
        with self.assertRaises(Conflict):
            self.composed.pipeline.submit_action(*args, **changed)
        # Neither a retry nor publication can observe a later document/task mutation.
        self.path.write_bytes(b"Later contents that must never reach this filing")
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE tasks SET title='Later task',revision=2 WHERE id=?", ("evidence-task",))
        receipt = self.composed.pipeline.retry("ev001")
        self.assertEqual("published", receipt["status"], receipt)
        expected = queued["payload"]["action_metadata"]
        self.assertEqual(2, len(expected["evidence"]))
        propagations = [payload for stage, payload, _ in self.runner.calls if stage == "propagation"]
        self.assertEqual(2, len(propagations))
        for _, payload, _ in self.runner.calls:
            change = payload["source_change"]
            self.assertEqual({"action_metadata": expected}, change["private_context"])
            self.assertNotIn("action_metadata", change["record_context"]["provenance"])
            self.assertNotIn("action_metadata", change["after"])
        snapshot = context.snapshot()
        event = snapshot.events["ev001"]
        # The published record context is the revision's scope and provenance, exactly as before Action metadata existed.
        self.assertEqual({"scope": queued["payload"]["scope"], "provenance": queued["payload"]["provenance"]},
                         event["record_context"])
        self.assertNotIn("private_context", event)
        source = json.loads(snapshot.files[event["source"]["path"]])
        self.assertEqual(queued["payload"]["revision_ref"], source["revision_ref"])
        self.assertEqual(event["record_context"], source["record_context"])
        self.assertEqual({"action_ref", "text", "pointers", "tags", "revision_ref", "record_context"}, set(source))
        # Nothing the evidence carried is in any published file: no excerpt, reference, linked project or metadata key.
        published = b"\n".join(content for content in snapshot.files.values() if content is not None)
        secrets = [expected["evidence"][0]["excerpt"], expected["evidence"][1]["excerpt"].strip(),
                   "https://example.test/evidence", "accepted-signoff", self.project, self.document, "action_metadata"]
        for secret in secrets:
            self.assertNotIn(secret.encode(), published, secret)
        self.assertIsNone(context.pending())
        action = snapshot.actions[queued["payload"]["action_ref"]]
        self.assertNotEqual(0, action["action_associations"]["date"])
        # The fake runner supplies a grounded date and no questions; this verifies the publication contract.
        self.assertEqual([], context.question_output("ev001")["questions"])

    def test_metadata_adds_nothing_to_the_text_bootstrap_matches_candidates_on(self):
        queued = self.queued(self.record())
        Context.initialize(self.composed.locations.repository, self.composed.locations.runtime)
        args, kwargs = submission_of(queued, "ev001")
        self.composed.pipeline.submit_action(*args, **kwargs)
        change = self.runner.calls[-1][1]["source_change"]
        # The source text is byte for byte what an input without metadata produces, so candidate matching is unchanged.
        legacy = modes.action_document(args[1], kwargs["revision_ref"], kwargs["text"], modes.pointers(kwargs["related_objects"]),
            modes.tag_snapshots(kwargs["tags"]), RunnerConfig().source_bytes, modes.record_context(kwargs["record_context"]))
        self.assertEqual(legacy.decode(), change["after"])
        matched = bootstrap.tokens(change["after"])
        for word in ("excerpt", "occurred", "precision", "withdrawn", "truncated"):
            self.assertNotIn(word, matched)
            self.assertIn(word, bootstrap.tokens(json.dumps(change["private_context"])))

    def test_a_queue_read_never_shows_the_model_only_metadata(self):
        result = self.record()
        stored = self.queued(result)["payload"]
        self.assertIn("evidence", stored["action_metadata"])
        with self.db.read() as uow:
            shown = self.composed.queue.get_input(self.ctx, {"input_id": result["context_input_id"]}, None, uow)["input"]
        self.assertEqual(public_payload(stored), shown["payload"])
        self.assertNotIn("action_metadata", shown["payload"])
        self.assertNotIn("example.test", json.dumps(shown))
        self.assertEqual(stored["provenance"], shown["payload"]["provenance"])

    def test_document_evidence_is_read_without_loading_the_library_or_parsing_the_document(self):
        body = ("## Section\n\nA paragraph with *emphasis*, a [link](https://example.test) and `code`.\n\n" * 20000)[:1_900_000]
        self.path.write_bytes(body.encode())
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE documents SET content_hash=?,revision=2 WHERE id=?",
                                   (hashlib.sha256(self.path.read_bytes()).hexdigest(), self.document))
        refused = AssertionError("Action evidence must not use the unbounded context_get read")
        with mock.patch.object(document_library, "MarkdownIt", side_effect=refused), \
                mock.patch.object(SourceLibrary, "select", side_effect=refused):
            document = self.metadata(self.record())["evidence"][1]
        self.assertEqual("available", document["status"])
        self.assertEqual(body[:EXCERPT_BYTES], document["excerpt"])
        self.assertEqual(hashlib.sha256(body.encode()).hexdigest(), document["content_hash"])
        self.assertTrue(document["truncated"])

    def test_the_bounded_excerpt_serves_what_context_get_serves(self):
        selected = self.ctx.select_project(self.project)
        args = {"document_id": self.document, "scope": "project", "max_chars": EXCERPT_BYTES}
        served = self.app.invoke(selected, "context_get", args)
        self.assertEqual("ok", served.status, served.error)
        full = plain(served.data)
        with self.db.read() as uow:
            short = self.library.excerpt(selected, args, uow)
            for field in ("id", "project_id", "kind", "title", "revision", "content_hash", "metadata_stale", "archived", "body"):
                self.assertEqual(full["document"][field], short["document"][field], field)
            self.assertEqual(full["complete"], short["complete"])
            # The same refusals: another scope, a missing capability and a private kind.
            with self.assertRaises(DomainError):
                self.library.excerpt(self.ctx, {**args, "scope": "shared"}, uow)
            with self.assertRaises(DomainError):
                self.library.excerpt(replace(selected, global_capabilities=frozenset()), {**args, "scope": "all"}, uow)
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE documents SET kind='journal' WHERE id=?", (self.document,))
        with self.db.read() as uow:
            with self.assertRaises(DomainError) as refused:
                self.library.excerpt(selected, args, uow)
        self.assertEqual("not_found", refused.exception.code)
        self.assertEqual("error", self.app.invoke(selected, "context_get", args).status)

    def test_default_occurrence_and_legacy_driver_inputs_remain_distinguishable(self):
        args = {"text": "Owner sent the Example project request.", "category": "project-operational",
                "project_ids": [self.project]}
        result = self.invoke("actions_record", args)
        meta = self.metadata(result)
        self.assertEqual("instant", meta["occurred"]["precision"])
        self.assertEqual(meta["recorded_at"], meta["occurred"]["at"])
        legacy = deepcopy(self.queued(result))
        del legacy["payload"]["action_metadata"]
        _, kwargs = submission_of(legacy, "old01")
        self.assertEqual(legacy["payload"]["provenance"], kwargs["record_context"]["provenance"])
        self.assertNotIn("private_context", kwargs)
        # A new input publishes the same record context as a legacy one; only the model-only context differs.
        _, current = submission_of(self.queued(result), "new01")
        self.assertEqual(kwargs["record_context"], current["record_context"])
        self.assertEqual({"action_metadata": meta}, current["private_context"])


    # -- a blocked Action input holds only that Action -----------------------------------------------------------------

    def blocked_action_queue(self):
        """Action A recorded and then corrected, then Action B; A's first filing fails and, with no automatic retry, blocks."""
        self.driver_id, coordinator = new_id(), new_id()
        profile = {"status": "active", "role": {"id": ORDUBASHY_ROLE},
                   "scope": {"kind": "ecosystem", "global_capabilities": ["read_global_context"]}}
        with self.db.transaction() as uow:
            uow.repository("principals").insert({"id": self.driver_id, "kind": "system", "display_name": "Context queue driver"})
            uow.repository("principals").insert({"id": coordinator, "kind": "agent", "display_name": "Coordinator"})
            now = datetime.now(timezone.utc).isoformat()
            uow.connection.execute(
                "INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?)", (coordinator, coordinator, "Coordinator", "coordinator", json.dumps(profile), now, now))
        Context.initialize(self.composed.locations.repository, self.composed.locations.runtime)
        self.driver = ContextQueueDriver(self.db, self.composed.context, self.composed.pipeline, driver_id=self.driver_id,
            outcomes=self.composed.outcomes, programs=NS(get=lambda _: None), coordinator=lambda uow: coordinator,
            graph_authority=self.composed.graph_edits.authority, retry_delays=())
        first = self.record()
        action = self.queued(first)["payload"]["action_ref"]
        correction = self.invoke("actions_correct", {"action_id": action,
            "text": "Owner sent the corrected Example project request."}, expected_revision=1)
        other = self.record(text="Owner sent a second, unrelated Example request.")
        ids = [result["context_input_id"] for result in (first, correction, other)]
        self.runner.fail_once = True
        self.assertEqual("input_blocked", self.driver.process_next()["status"])
        return ids

    def state(self, input_id):
        with self.db.read() as uow:
            return transitions.get(uow, driver_id=self.driver_id, input_id=input_id)["state"]

    def control(self, name, input_id):
        """The registered retry/discard operation, invoked in the input's own namespace."""
        with self.db.read() as uow:
            project = uow.connection.execute("SELECT project_id FROM context_inputs WHERE id=?", (input_id,)).fetchone()[0]
        ctx = replace(self.ctx, project_id=project) if project else self.ctx
        result = self.app.invoke(ctx, name, {"input_id": input_id, "expected_state": "blocked"}, {"idempotency_key": new_id()})
        self.assertEqual("ok", result.status, result.error)
        return plain(result.data)["result"]

    def test_a_later_input_for_the_same_action_waits_behind_a_blocked_one_while_another_action_goes_on(self):
        first, correction, other = self.blocked_action_queue()
        self.assertEqual("published", self.driver.process_next()["status"])
        self.assertEqual(("blocked", "queued", "published"), tuple(map(self.state, (first, correction, other))))
        # Nothing else may start: the correction is held by its own Action's blocked input.
        self.assertEqual("blocked", self.driver.process_next()["status"])
        self.assertEqual("queued", self.state(correction))
        self.assertEqual("pending", self.control("context_queue_retry", first)["status"])
        self.assertEqual("published", self.driver.process_next()["status"])
        self.assertEqual("published", self.state(first))
        self.assertEqual("published", self.driver.process_next()["status"])
        self.assertEqual("published", self.state(correction))
        self.assertEqual("idle", self.driver.process_next()["status"])

    def test_discarding_the_blocked_action_input_through_the_operation_releases_its_later_input(self):
        first, correction, other = self.blocked_action_queue()
        self.assertEqual("published", self.driver.process_next()["status"])
        self.assertEqual("discard_requested", self.control("context_queue_discard", first)["state"])
        self.assertEqual("discarded", self.driver.process_next()["status"])
        self.assertEqual("discarded", self.state(first))
        # The correction is released and tried. With the Action's first revision discarded it has no accepted Action to
        # correct, so Context refuses it for good: that is Context's rule, not the queue holding it.
        released = self.driver.process_next()
        self.assertEqual(("input_blocked", correction, False), (released["status"], released["input_id"], released["error"]["retryable"]))
        self.assertEqual("Action edit/removal requires a current accepted action", released["error"]["message"])
        self.assertEqual("discard_requested", self.control("context_queue_discard", correction)["state"])
        self.assertEqual("discarded", self.driver.process_next()["status"])
        self.assertEqual(("discarded", "discarded", "published"), tuple(map(self.state, (first, correction, other))))
        self.assertEqual("idle", self.driver.process_next()["status"])


if __name__ == "__main__":
    unittest.main()
