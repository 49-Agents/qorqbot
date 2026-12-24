"""One step model for saved workflows and plan runs: step fields, run block and output, step data, tools run for a step.

Definitions are judged by the schema and the semantic rules alone; runs are made on a synthetic package in a temporary
folder. Package tools run on a stand-in runtime that answers from the name of the staged code file and keeps what it was
asked, so no process is started.
"""
import hashlib
import itertools
import json
import os
import tempfile
import unittest
from pathlib import Path

from qorqut_agentic.catalog import workflow_semantic_issues
from qorqut_agentic.errors import (InvalidRequestError, NotFoundError, OperationConflictError, StateConflictError,
                                   ValidationFailedError)
from qorqut_agentic.layer import AgenticLayer
from qorqut_agentic.runtime import ExecutionResult
from qorqut_agentic.schemas import WORKFLOW_SCHEMA, schema_issues

HOST = {"actor_id": "task-plans", "actor_kind": "host"}
WORKER = {"actor_id": "worker-1", "actor_kind": "agent"}
LEAD = {"actor_id": "lead-1", "actor_kind": "agent"}
NOTE = "step-model/note"
LOOKUP = "step-model/lookup"
VERIFY = "step-model/verify"
CRASH = "step-model/crash"
BIG = "step-model/big"
IDS = itertools.count(1)

MANIFEST = """schema_version: 1
id: step-model
name: Step model
description: Synthetic package for the step model tests.
entries:
  - {id: note, kind: instruction, description: A text., when_to_use: Never., path: instructions/note.md}
  - {id: lookup, kind: tool, description: Answers., when_to_use: Never., path: tools/lookup.yaml}
  - {id: verify, kind: tool, description: Verifies., when_to_use: Never., path: tools/verify.yaml}
  - {id: crash, kind: tool, description: Fails., when_to_use: Never., path: tools/crash.yaml}
  - {id: big, kind: tool, description: Answers at length., when_to_use: Never., path: tools/big.yaml}
  - {id: full, kind: workflow, description: Every field., when_to_use: Never., path: workflows/full.yaml}
  - {id: old-style, kind: workflow, description: A verifier., when_to_use: Never., path: workflows/old-style.yaml}
  - {id: new-style, kind: workflow, description: A tool check., when_to_use: Never., path: workflows/new-style.yaml}
  - {id: with-add-ref, kind: workflow, description: Text from an entry., when_to_use: Never., path: workflows/with-add-ref.yaml}
  - {id: plain, kind: workflow, description: No new field., when_to_use: Never., path: workflows/plain.yaml}
"""
TOOL = """schema_version: 1
description: A tool.
runtime: python
code: tools/{name}.py
input_schema: {{type: object}}
output_schema: {output}
"""
FULL = """schema_version: 1
id: full
description: Uses every step field.
run:
  session: fresh
  add: Work in the owner's tone.
output:
  description: What the run hands back.
  schema:
    type: object
    required: [summary]
    properties: {summary: {type: string}}
    additionalProperties: false
steps:
  - id: gather
    instructions: Gather the facts.
  - id: write
    instructions: Write it up.
    depends_on: [gather]
    notify: both
    check: {kind: review}
    context:
      - {ref: step-model/note}
      - {from_step: gather}
      - {tool: step-model/lookup}
    hooks:
      started: [{text: Begin with the headline.}]
      approved:
        - {text: Well done.}
        - {text_ref: step-model/note}
        - {tool: step-model/lookup}
        - {notify: coordinator}
      submitted: [{notify: agent}]
      done: [{tool: step-model/lookup}]
"""
OLD_STYLE = """schema_version: 1
id: old-style
description: A verifier written the old way.
steps:
  - id: draft
    instructions: Draft it.
  - id: check
    instructions: Hand it in.
    depends_on: [draft]
    verifier: step-model/verify
"""
NEW_STYLE = OLD_STYLE.replace("old-style", "new-style").replace("verifier: step-model/verify",
                                                                  "check: {kind: tool, tool: step-model/verify}")
WITH_ADD_REF = """schema_version: 1
id: with-add-ref
description: Text from an entry.
run: {add_ref: step-model/note}
steps:
  - id: only
    instructions: Do it.
"""
PLAIN = """schema_version: 1
id: plain
description: A workflow as it was before step fields.
arguments: []
steps:
  - id: one
    instructions: Do the first thing.
  - id: two
    instruction_ref: step-model/note
    depends_on: [one]
"""
FILES = {
    "agentic.yaml": MANIFEST,
    "instructions/note.md": "Keep to the owner's tone.\n",
    "tools/lookup.py": "# stand-in\n", "tools/verify.py": "# stand-in\n", "tools/crash.py": "# stand-in\n",
    "tools/big.py": "# stand-in\n",
    "tools/lookup.yaml": TOOL.format(name="lookup", output="{type: object}"),
    "tools/verify.yaml": TOOL.format(name="verify", output="{type: object, required: [passed, feedback]}"),
    "tools/crash.yaml": TOOL.format(name="crash", output="{type: object}"),
    "tools/big.yaml": TOOL.format(name="big", output="{type: object}"),
    "workflows/full.yaml": FULL, "workflows/old-style.yaml": OLD_STYLE, "workflows/new-style.yaml": NEW_STYLE,
    "workflows/with-add-ref.yaml": WITH_ADD_REF, "workflows/plain.yaml": PLAIN,
}


class StandInRuntime:
    """Answers a tool from the name of its code file and remembers every call."""

    def __init__(self):
        self.calls = []

    def execute(self, request):
        name = os.path.basename(request.code_path)
        payload = json.loads(request.stdin)
        self.calls.append((name, payload))
        if name == "crash.py":
            return ExecutionResult("exited", exit_code=3, stderr=b"boom")
        if name == "verify.py":
            ok = isinstance(payload["output"], dict) and payload["output"].get("ok") is True
            answer = {"passed": ok, "feedback": "fine" if ok else "not ok"}
        elif name == "big.py":
            answer = {"text": "x" * 70000}
        else:
            answer = {"answer": "found", "seen": payload}
        return ExecutionResult("exited", exit_code=0, stdout=json.dumps(answer).encode())


def definition(**root):
    """A small valid definition, with ``root`` fields added or replaced."""
    return {"schema_version": 1, "id": "d", "description": "d", "steps": [
        {"id": "a", "instructions": "First."},
        {"id": "b", "instructions": "Second.", "depends_on": ["a"]},
        {"id": "c", "instructions": "Third.", "depends_on": ["b"]}], **root}


def with_step(index, **fields):
    value = definition()
    value["steps"][index].update(fields)
    return value


def problems(value):
    """What the catalog would say about a definition: the schema's issues, else the semantic ones."""
    return schema_issues(value, WORKFLOW_SCHEMA) or workflow_semantic_issues(value)


class DefinitionFormatTests(unittest.TestCase):
    def test_every_new_field_is_accepted(self):
        value = definition(run={"session": "fresh", "add": "x" * 8000}, output={"schema": {"type": "string"},
                                                                              "description": "A line."})
        value["steps"][2].update(
            check={"kind": "review"}, notify="done",
            context=[{"ref": "p/e"}, {"from_step": "a"}, {"from_step": "b"}, {"tool": "p/t"}] * 2,
            hooks={event: [{"text": "x" * 4000}, {"text_ref": "p/e"}, {"tool": "p/t"}, {"notify": "starter"},
                        {"notify": "agent"}] for event in ("started", "done", "submitted", "approved", "returned",
                                                           "skipped")})
        self.assertEqual(problems(value), [])
        self.assertEqual(problems(definition(run={"session": "current", "add_ref": "p/e"})), [])
        self.assertEqual(problems(definition(run={})), [])

    def test_an_old_definition_is_unchanged(self):
        value = with_step(2, verifier="p/t")
        self.assertEqual(problems(value), [])
        self.assertEqual(problems(definition()), [])

    def test_the_run_block_has_its_own_rules(self):
        for run in ({"session": "later"}, {"session": 1}, {"add": ""}, {"add": "x" * 8001}, {"add": 3},
                    {"add_ref": "no-slash"}, {"add": "x", "add_ref": "p/e"}, {"as": "agent"}, "fresh", ["fresh"]):
            with self.subTest(run=run):
                self.assertTrue(problems(definition(run=run)))

    def test_the_output_block_has_its_own_rules(self):
        for output in ({}, {"description": "No schema."}, {"schema": {"type": "string"}, "other": 1}, "text",
                       {"schema": "text"}, {"schema": {"type": "string"}, "description": ""}):
            with self.subTest(output=output):
                self.assertTrue(problems(definition(output=output)))
        self.assertEqual(problems(definition(output={"schema": True})), [])
        self.assertTrue(any("output schema" in text for text in problems(definition(output={"schema": {"type": "nope"}}))))
        self.assertTrue(any("output schema" in text for text in problems(
            definition(output={"schema": {"$ref": "https://example.test/schema.json"}}))))

    def test_a_check_names_its_kind_and_only_its_own_target(self):
        for check in ({"kind": "tool", "tool": "p/t"}, {"kind": "review"}, {"kind": "signoff"},
                      {"kind": "signoff", "signoff_id": "s" * 100}, {"kind": "task"}, {"kind": "task", "task_id": "t1"},
                      {"kind": "file"}, {"kind": "file", "path": "p" * 1000},
                      {"kind": "file", "document_id": "d" * 100}):
            with self.subTest(check=check):
                self.assertEqual(problems(with_step(0, check=check)), [])
        for check in ({}, {"kind": "command"}, {"kind": "tool"}, {"kind": "tool", "tool": "no-slash"},
                      {"kind": "tool", "tool": "p/t", "path": "x"}, {"kind": "review", "tool": "p/t"},
                      {"kind": "review", "path": "x"}, {"kind": "signoff", "task_id": "x"},
                      {"kind": "task", "signoff_id": "x"}, {"kind": "file", "signoff_id": "x"},
                      {"kind": "signoff", "signoff_id": ""}, {"kind": "signoff", "signoff_id": "s" * 101},
                      {"kind": "task", "task_id": "t" * 101}, {"kind": "file", "path": "p" * 1001},
                      {"kind": "file", "document_id": "d" * 101}, {"kind": "file", "path": 3},
                      {"kind": "file", "path": "p", "document_id": "d"}, {"kind": "review", "extra": 1}, "review", ["review"]):
            with self.subTest(check=check):
                self.assertTrue(problems(with_step(0, check=check)))

    def test_a_verifier_and_a_check_are_not_both_allowed(self):
        for check in ({"kind": "tool", "tool": "p/t"}, {"kind": "review"}):
            with self.subTest(check=check):
                found = problems(with_step(1, verifier="p/t", check=check))
                self.assertTrue(any("both a verifier and a check" in text for text in found), found)

    def test_notify_context_and_hooks_have_their_own_rules(self):
        for field, value in (
                ("notify", "end"), ("notify", True), ("notify", ["start"]),
                ("context", []), ("context", [{"ref": "p/e"}] * 9), ("context", [{}]), ("context", ["p/e"]),
                ("context", [{"ref": "p/e", "tool": "p/t"}]), ("context", [{"ref": "p/e", "extra": 1}]),
                ("context", [{"ref": "no-slash"}]), ("context", [{"from_step": "Not An Id"}]),
                ("context", [{"tool": "no-slash"}]), ("context", {"ref": "p/e"}),
                ("hooks", {"later": [{"text": "x"}]}), ("hooks", {"done": []}), ("hooks", {"done": [{"text": "x"}] * 6}),
                ("hooks", {"done": [{}]}), ("hooks", {"done": [{"text": "x", "notify": "agent"}]}),
                ("hooks", {"done": [{"text": ""}]}), ("hooks", {"done": [{"text": "x" * 4001}]}),
                ("hooks", {"done": [{"notify": "owner"}]}), ("hooks", {"done": [{"text_ref": "no-slash"}]}),
                ("hooks", {"done": [{"tool": "no-slash"}]}), ("hooks", {"done": [{"other": "x"}]}),
                ("hooks", {"done": {"text": "x"}}), ("hooks", ["done"])):
            with self.subTest(field=field, value=value):
                self.assertTrue(problems(with_step(1, **{field: value})))
        self.assertEqual(problems(with_step(1, hooks={})), [])

    def test_context_from_a_step_needs_a_step_this_one_depends_on(self):
        self.assertEqual(problems(with_step(2, context=[{"from_step": "b"}])), [])
        # Through other steps counts: c depends on b, which depends on a.
        self.assertEqual(problems(with_step(2, context=[{"from_step": "a"}])), [])
        for index, source in ((0, "b"), (1, "c"), (1, "b"), (2, "c"), (2, "zzz")):
            with self.subTest(step=index, source=source):
                found = problems(with_step(index, context=[{"from_step": source}]))
                self.assertTrue(any("does not depend on" in text for text in found), found)

    def test_a_step_may_run_in_parallel_and_still_take_context(self):
        value = definition()
        value["steps"][2] = {"id": "c", "instructions": "Third.", "depends_on": ["a", "b"],
                             "context": [{"from_step": "a"}]}
        value["steps"][1]["depends_on"] = []
        self.assertEqual(problems(value), [])
        value["steps"][1]["context"] = [{"from_step": "a"}]
        self.assertTrue(problems(value))


class StepModelCase(unittest.TestCase):
    """One layer for the class: tests start their own runs under their own operation IDs."""

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.base = Path(cls.directory.name)
        cls.runtime = StandInRuntime()
        cls.layer = AgenticLayer.initialize(cls.base / "tree", cls.base / "state", runtimes={"python": cls.runtime})
        cls.layer.authoring.import_package(
            {"actor_id": "tests", "actor_kind": "host", "reason": "step model tests"}, "step-model",
            {"files": [{"path": path, "content": content} for path, content in FILES.items()]})
        cls.workflows = cls.layer.workflows

    def op(self):
        return f"op-{next(IDS)}"

    def start(self, ref="step-model/full", **kwargs):
        return self.workflows.start(ref, HOST, operation_id=self.op(), **kwargs)["run"]

    def plan(self, steps, **kwargs):
        return self.workflows.start_plan(steps, HOST, "task:t1", self.op(), **kwargs)["run"]

    def step(self, run, step_id):
        return next(step for step in run["steps"] if step["id"] == step_id)

    def ready(self, run):
        return {item["step_id"]: item for item in run["ready_steps"]}

    def get(self, run):
        return self.workflows.get(run["run_id"])["run"]

    def stored(self, run):
        with self.workflows.ctx.store.reader() as conn:
            row = conn.execute("SELECT workflow_revision, selection, snapshot FROM runs WHERE run_id = ?",
                               (run["run_id"],)).fetchone()
        return row["workflow_revision"], json.loads(row["selection"]), json.loads(row["snapshot"])

    def events(self, run, kind):
        return [event for event in self.get(run)["events"] if event["type"] == kind]

    def complete(self, run, step_id, note="", output=None):
        return self.workflows.complete_step(run["run_id"], step_id, WORKER, self.op(), note, output)["run"]

    def entry(self, ref):
        from qorqut_agentic.catalog import load_catalog
        from qorqut_agentic.files import DiskSource
        return load_catalog(DiskSource(self.workflows.ctx.tree)).get(ref)

    def finish_full(self, run):
        """Complete both steps of a ``full`` run, so that it is completed."""
        self.complete(run, "gather", "gathered", {"facts": 3})
        return self.complete(run, "write", "written", {"words": 40})


class CatalogReferenceTests(StepModelCase):
    def import_workflow(self, steps_yaml, root="", extra_entries="", name="probe"):
        manifest = (MANIFEST.replace("id: step-model\nname: Step model", f"id: {name}\nname: Probe")
                    .split("entries:")[0] + "entries:\n" + extra_entries)
        files = [{"path": "agentic.yaml", "content": manifest}, {"path": "workflows/w.yaml", "content":
                 f"schema_version: 1\nid: w\ndescription: d\n{root}steps:\n{steps_yaml}"}]
        return self.layer.authoring.import_package(
            {"actor_id": "tests", "actor_kind": "host", "reason": "probe"}, name, {"files": files})

    ENTRY = "  - {id: w, kind: workflow, description: w, when_to_use: w, path: workflows/w.yaml}\n"

    def refused(self, steps_yaml, root=""):
        with self.assertRaises(ValidationFailedError) as raised:
            self.import_workflow(steps_yaml, root, self.ENTRY)
        return [issue["message"] for issue in raised.exception.details["issues"]]

    def test_every_reference_is_a_requirement_of_the_workflow(self):
        entry = self.entry("step-model/full")
        self.assertEqual(sorted(entry.requires), [LOOKUP, NOTE])
        self.assertEqual(self.entry("step-model/new-style").requires, (VERIFY,))
        self.assertEqual(self.entry("step-model/old-style").requires, (VERIFY,))
        self.assertEqual(self.entry("step-model/with-add-ref").requires, (NOTE,))

    def test_a_reference_of_the_wrong_kind_removes_the_workflow(self):
        cases = {
            "    context: [{tool: step-model/note}]": "context tool must be a tool entry, found instruction",
            "    context: [{ref: step-model/lookup}]": "context ref must be one of",
            "    check: {kind: tool, tool: step-model/note}": "check tool must be a tool entry, found instruction",
            '    hooks: {done: [{tool: step-model/note}]}': "hooks tool must be a tool entry, found instruction",
            '    hooks: {done: [{text_ref: step-model/lookup}]}': "hooks text_ref must be one of",
            "    verifier: step-model/note": "verifier must be a tool entry, found instruction",
            "    instruction_ref: step-model/lookup": "instruction_ref must be one of",
        }
        for body, message in cases.items():
            with self.subTest(body=body):
                steps = "  - id: a\n    instructions: x\n" + body + "\n"
                if "instruction_ref" in body:
                    steps = "  - id: a\n" + body + "\n"
                found = self.refused(steps)
                self.assertTrue(any(message in text for text in found), found)
        found = self.refused("  - id: a\n    instructions: x\n", "run: {add_ref: step-model/lookup}\n")
        self.assertTrue(any("run add_ref must be one of" in text for text in found), found)

    def test_a_reference_to_nothing_removes_the_workflow(self):
        for body in ("    context: [{ref: step-model/missing}]", '    hooks: {done: [{tool: nowhere/tool}]}',
                     "    check: {kind: tool, tool: step-model/missing}"):
            with self.subTest(body=body):
                found = self.refused("  - id: a\n    instructions: x\n" + body + "\n")
                self.assertTrue(any("requires" in text for text in found), found)

    def test_a_definition_that_breaks_the_rules_is_not_imported(self):
        found = self.refused("  - id: a\n    instructions: x\n    notify: never\n")
        self.assertTrue(any("notify" in text for text in found), found)
        found = self.refused("  - id: a\n    instructions: x\n  - id: b\n    instructions: y\n    depends_on: [a]\n"
                             "    context: [{from_step: c}]\n  - id: c\n    instructions: z\n")
        self.assertTrue(any("does not depend on" in text for text in found), found)


class SnapshotAndViewTests(StepModelCase):
    def test_start_freezes_every_text_and_pins_every_tool(self):
        run = self.start()
        _, _, snapshot = self.stored(run)
        note, lookup = self.entry(NOTE), self.entry(LOOKUP)
        self.assertEqual(snapshot["texts"], {NOTE: {"revision": note.revision, "text": "Keep to the owner's tone.\n"}})
        self.assertEqual(snapshot["tools"], {LOOKUP: {"revision": lookup.revision, "code_revision": lookup.code_revision}})
        # The definition itself is kept as written.
        write = snapshot["steps"][1]
        self.assertEqual(write["check"], {"kind": "review"})
        self.assertEqual(write["context"], [{"ref": NOTE}, {"from_step": "gather"}, {"tool": LOOKUP}])
        self.assertEqual(snapshot["run"], {"session": "fresh", "add": "Work in the owner's tone."})
        self.assertEqual(run["workflow_revision"], self.entry("step-model/full").revision)

    def test_the_view_returns_the_run_block_the_output_schema_and_every_step_field(self):
        run = self.start()
        self.assertEqual(run["run"], {"session": "fresh", "add": "Work in the owner's tone."})
        self.assertEqual(run["output_schema"]["required"], ["summary"])
        self.assertEqual(run["output_description"], "What the run hands back.")
        self.assertEqual((run["output"], run["output_summary"]), (None, ""))
        gather, write = self.step(run, "gather"), self.step(run, "write")
        self.assertEqual((gather["check"], gather["notify"], gather["context"], gather["hooks"], gather["data"]),
                         (None, None, [], {}, []))
        self.assertEqual((write["check"], write["notify"]), ({"kind": "review"}, "both"))
        self.assertEqual(write["context"], [{"ref": NOTE}, {"from_step": "gather"}, {"tool": LOOKUP}])
        self.assertEqual(write["data"], [])
        # A hook's text is as authored; a hook's text reference carries the frozen text.
        self.assertEqual(write["hooks"]["started"], [{"text": "Begin with the headline."}])
        self.assertEqual(write["hooks"]["approved"], [
            {"text": "Well done."}, {"text_ref": NOTE, "text": "Keep to the owner's tone.\n"}, {"tool": LOOKUP},
            {"notify": "coordinator"}])
        self.assertEqual(write["hooks"]["submitted"], [{"notify": "agent"}])

    def test_the_text_of_a_run_may_come_from_an_entry(self):
        run = self.start("step-model/with-add-ref")
        self.assertEqual(run["run"], {"session": "current", "add": "Keep to the owner's tone.\n", "add_ref": NOTE})
        _, _, snapshot = self.stored(run)
        self.assertEqual(snapshot["texts"][NOTE]["text"], "Keep to the owner's tone.\n")
        self.assertNotIn("tools", snapshot)

    def test_a_workflow_with_no_new_field_is_frozen_and_read_as_before(self):
        run = self.start("step-model/plain")
        revision, selection, snapshot = self.stored(run)
        definition_now = self.entry("step-model/plain").definition
        note = self.entry(NOTE)
        expected = json.loads(json.dumps(definition_now))
        expected["steps"][1].update(instructions="Keep to the owner's tone.\n", instruction_revision=note.revision)
        self.assertEqual(snapshot, expected)
        self.assertEqual(revision, self.entry("step-model/plain").revision)
        self.assertEqual(run["run"], {"session": "current"})
        self.assertEqual((run["output_schema"], run["output_description"], run["output"], run["output_summary"]), (None, None, None, ""))
        for step in run["steps"]:
            self.assertEqual((step["check"], step["notify"], step["context"], step["hooks"], step["data"]),
                             (None, None, [], {}, []))
        self.assertEqual(self.ready(run)["one"]["context"], [])
        self.assertEqual(self.ready(run)["one"]["arguments"], {})

    def test_a_verifier_and_a_tool_check_are_one_and_the_same(self):
        old, new = self.start("step-model/old-style"), self.start("step-model/new-style")
        verify = self.entry(VERIFY)
        for run in (old, new):
            _, _, snapshot = self.stored(run)
            step = snapshot["steps"][1]
            self.assertEqual((step["verifier"], step["check"]), (VERIFY, {"kind": "tool", "tool": VERIFY}))
            self.assertEqual((step["verifier_revision"], step["verifier_code_revision"]),
                             (verify.revision, verify.code_revision))
            view = self.step(run, "check")
            self.assertEqual((view["verifier"], view["check"]), (VERIFY, {"kind": "tool", "tool": VERIFY}))
        for run in (old, new):
            self.complete(run, "draft")
            failed = self.complete(run, "check", "done", {"ok": False})
            self.assertEqual((self.step(failed, "check")["state"], self.step(failed, "check")["verification"]),
                             ("active", "failed"))
            self.assertEqual(self.step(failed, "check")["attempts"][0]["feedback"], "not ok")
            passed = self.complete(run, "check", "done again", {"ok": True})
            self.assertEqual((passed["state"], self.step(passed, "check")["verification"]), ("completed", "verified"))

    def test_a_run_stored_before_check_existed_still_reads(self):
        run = self.start("step-model/old-style")
        _, _, snapshot = self.stored(run)
        for step in snapshot["steps"]:
            step.pop("check", None)
        with self.workflows.ctx.store.transaction() as conn:
            conn.execute("UPDATE runs SET snapshot = ? WHERE run_id = ?", (json.dumps(snapshot), run["run_id"]))
        current = self.get(run)
        self.assertEqual(self.step(current, "check")["check"], {"kind": "tool", "tool": VERIFY})
        self.assertIsNone(self.step(current, "draft")["check"])
        self.complete(current, "draft")
        done = self.complete(current, "check", output={"ok": True})
        self.assertEqual(done["state"], "completed")

    def test_a_workflow_is_unavailable_when_a_reference_is_outside_the_selection(self):
        with self.assertRaises(Exception) as raised:
            self.start(selection={"package_ids": ["other-package"]})
        self.assertEqual(raised.exception.code, "unavailable")


class ContextTests(StepModelCase):
    def write_ready(self):
        run = self.start()
        self.complete(run, "gather", "gathered", {"facts": 3})
        return self.get(run)

    def test_the_ready_step_carries_its_context_in_declared_order(self):
        run = self.write_ready()
        self.assertEqual(self.ready(run)["write"]["context"], [
            {"source": "ref", "ref": NOTE, "text": "Keep to the owner's tone.\n"},
            {"source": "step", "step_id": "gather", "note": "gathered", "output": {"facts": 3}},
            {"source": "tool", "tool": LOOKUP, "state": "pending"}])
        self.assertEqual(self.ready(self.start())["gather"]["context"], [])

    def test_a_tool_source_is_pending_recorded_or_failed_as_its_data_says(self):
        run = self.write_ready()
        record = lambda data: self.workflows.record_step_data(run["run_id"], "write", WORKER, self.op(), "context", data)["run"]
        run = record({"index": 2, "tool": LOOKUP, "value": {"answer": 1}})
        self.assertEqual(self.ready(run)["write"]["context"][2],
                         {"source": "tool", "tool": LOOKUP, "state": "recorded", "value": {"answer": 1}})
        run = record({"index": 2, "tool": LOOKUP, "error": {"code": "timeout", "message": "too slow"}})
        self.assertEqual(self.ready(run)["write"]["context"][2],
                         {"source": "tool", "tool": LOOKUP, "state": "failed",
                          "error": {"code": "timeout", "message": "too slow"}})
        # The latest record for the source decides; one for another source or a hook does not.
        run = record({"index": 2, "tool": LOOKUP, "value": None})
        self.assertEqual(self.ready(run)["write"]["context"][2]["state"], "recorded")
        run = self.workflows.record_step_data(run["run_id"], "write", WORKER, self.op(), "hook",
                                              {"index": 2, "error": {"code": "x", "message": "y"}})["run"]
        run = record({"index": 0, "tool": NOTE, "error": {"code": "x", "message": "y"}})
        self.assertEqual(self.ready(run)["write"]["context"][2]["state"], "recorded")

    def test_a_skipped_step_hands_over_its_reason_and_no_output(self):
        run = self.start()
        run = self.workflows.skip_step(run["run_id"], "gather", LEAD, self.op(), "Nothing to gather")["run"]
        self.assertEqual(self.ready(run)["write"]["context"][1],
                         {"source": "step", "step_id": "gather", "note": "Nothing to gather", "output": None})

    def test_context_may_name_a_step_that_comes_later_in_the_file(self):
        # The step written first follows the steps written after it; its context still reads their output.
        run = self.start("step-model/plain")
        self.complete(run, "one", "first", {"n": 1})
        self.assertEqual(self.ready(self.get(run))["two"]["context"], [])


class SavedWorkflowStepTests(StepModelCase):
    def test_a_saved_workflow_step_is_submitted_and_reviewed(self):
        run = self.start("step-model/plain")
        run = self.workflows.submit_step(run["run_id"], "one", WORKER, self.op(), "found it", {"n": 1})["run"]
        step = self.step(run, "one")
        self.assertEqual((step["state"], step["verification"], step["ready"]), ("active", "awaiting_review", False))
        self.assertEqual(self.ready(run), {})
        run = self.workflows.review_step(run["run_id"], "one", LEAD, self.op(), True)["run"]
        step = self.step(run, "one")
        self.assertEqual((step["state"], step["verification"], step["completed_by"], step["output"]),
                         ("completed", "reviewed", LEAD, {"n": 1}))
        self.assertEqual(list(self.ready(run)), ["two"])

    def test_a_saved_workflow_step_is_sent_back_and_submitted_again(self):
        run = self.start("step-model/plain")
        run = self.workflows.submit_step(run["run_id"], "one", WORKER, self.op(), "first try")["run"]
        run = self.workflows.review_step(run["run_id"], "one", LEAD, self.op(), False, "Not that")["run"]
        step = self.step(run, "one")
        self.assertEqual((step["state"], step["verification"], step["ready"]), ("active", "rejected", True))
        self.assertEqual(step["attempts"][0]["feedback"], "Not that")
        run = self.workflows.submit_step(run["run_id"], "one", WORKER, self.op(), "second try")["run"]
        run = self.workflows.review_step(run["run_id"], "one", LEAD, self.op(), True)["run"]
        self.assertEqual([attempt["status"] for attempt in self.step(run, "one")["attempts"]], ["rejected", "approved"])

    def test_a_saved_workflow_step_is_skipped_and_the_run_can_finish(self):
        run = self.start("step-model/plain")
        run = self.workflows.skip_step(run["run_id"], "one", LEAD, self.op(), "Done elsewhere")["run"]
        step = self.step(run, "one")
        self.assertEqual((step["state"], step["completion_note"], step["completed_by"]), ("skipped", "Done elsewhere", LEAD))
        self.assertEqual(list(self.ready(run)), ["two"])
        run = self.workflows.skip_step(run["run_id"], "two", LEAD, self.op(), "Not needed")["run"]
        self.assertEqual(run["state"], "completed")

    def test_a_submitted_step_of_a_saved_workflow_can_be_skipped(self):
        run = self.start("step-model/plain")
        self.workflows.submit_step(run["run_id"], "one", WORKER, self.op(), "found it")
        run = self.workflows.skip_step(run["run_id"], "one", LEAD, self.op(), "Withdrawn")["run"]
        self.assertEqual(self.step(run, "one")["attempts"][0]["status"], "withdrawn")
        self.assertEqual(self.events(run, "step_skipped")[0]["payload"]["withdrawn"], True)

    def test_a_step_with_a_check_can_also_be_handed_in_for_review(self):
        run = self.start("step-model/new-style")
        self.complete(run, "draft")
        run = self.workflows.submit_step(run["run_id"], "check", WORKER, self.op(), "for a look", {"ok": False})["run"]
        run = self.workflows.review_step(run["run_id"], "check", LEAD, self.op(), True)["run"]
        self.assertEqual((run["state"], self.step(run, "check")["verification"]), ("completed", "reviewed"))

    def test_adding_a_step_is_still_only_for_plans(self):
        run = self.start("step-model/plain")
        with self.assertRaises(StateConflictError):
            self.workflows.add_step(run["run_id"], "One more", WORKER, self.op())

    def test_review_calls_keep_their_other_rules_on_a_saved_workflow(self):
        run = self.start("step-model/plain")
        with self.assertRaises(StateConflictError):
            self.workflows.submit_step(run["run_id"], "two", WORKER, self.op())
        with self.assertRaises(StateConflictError):
            self.workflows.review_step(run["run_id"], "one", LEAD, self.op(), True)
        with self.assertRaises(NotFoundError):
            self.workflows.skip_step(run["run_id"], "nine", LEAD, self.op(), "No such step")
        self.workflows.pause(run["run_id"], LEAD, self.op())
        with self.assertRaises(StateConflictError):
            self.workflows.submit_step(run["run_id"], "one", WORKER, self.op())


class StepDataTests(StepModelCase):
    def record(self, run, step_id="write", kind="hook", data=None, operation_id=None):
        return self.workflows.record_step_data(run["run_id"], step_id, WORKER, operation_id or self.op(), kind,
                                               {"event": "done"} if data is None else data)["run"]

    def test_data_is_appended_in_order_and_returned_with_the_step(self):
        run = self.start()
        first = self.record(run, data={"n": 1})
        second = self.record(run, kind="context", data={"n": 2})
        records = self.step(second, "write")["data"]
        self.assertEqual([(item["kind"], item["data"]) for item in records], [("hook", {"n": 1}), ("context", {"n": 2})])
        self.assertEqual(records[0]["actor"], WORKER)
        self.assertTrue(records[0]["at"])
        self.assertEqual(self.step(first, "write")["data"][0]["data"], {"n": 1})
        self.assertEqual(self.step(second, "gather")["data"], [])
        event = self.events(second, "step_data")[1]
        self.assertEqual(event["actor"], WORKER)
        self.assertEqual({key: event["payload"][key] for key in ("step_id", "kind", "data")},
                         {"step_id": "write", "kind": "context", "data": {"n": 2}})

    def test_recording_never_changes_a_step(self):
        run = self.start()
        before = self.step(run, "write")
        after = self.step(self.record(run), "write")
        for field in ("state", "verification", "ready", "started_at", "completed_at", "attempts"):
            self.assertEqual(before[field], after[field], field)

    def test_the_kind_and_the_data_have_their_rules(self):
        run = self.start()
        for kind in ("note", "", None, 3):
            with self.assertRaises(InvalidRequestError):
                self.record(run, kind=kind)
        for data in ("text", ["a"], 3, None, {"when": object()}, {"n": float("nan")}):
            with self.assertRaises(InvalidRequestError):
                self.workflows.record_step_data(run["run_id"], "write", WORKER, self.op(), "hook", data)
        self.assertEqual(self.step(self.get(run), "write")["data"], [])

    def test_the_data_may_be_as_long_as_sixty_four_thousand_characters(self):
        run = self.start()
        fill = 64000 - len(json.dumps({"k": ""}, ensure_ascii=False))
        exact = {"k": "é" * fill}
        self.assertEqual(len(json.dumps(exact, ensure_ascii=False)), 64000)
        self.assertEqual(self.step(self.record(run, data=exact), "write")["data"][0]["data"], exact)
        with self.assertRaises(InvalidRequestError):
            self.record(run, data={"k": "é" * (fill + 1)})

    def test_a_repeated_record_changes_nothing(self):
        run = self.start()
        operation_id = self.op()
        first = self.record(run, data={"n": 1}, operation_id=operation_id)
        again = self.record(run, data={"n": 1}, operation_id=operation_id)
        self.assertEqual(first, again)
        self.assertEqual(len(self.step(self.get(run), "write")["data"]), 1)
        self.assertEqual(len(self.events(run, "step_data")), 1)
        with self.assertRaises(OperationConflictError):
            self.record(run, data={"n": 2}, operation_id=operation_id)
        with self.assertRaises(OperationConflictError):
            self.record(run, kind="context", data={"n": 1}, operation_id=operation_id)
        with self.assertRaises(OperationConflictError):
            self.record(run, step_id="gather", data={"n": 1}, operation_id=operation_id)

    def test_any_step_takes_data_whatever_its_state(self):
        run = self.start()
        self.record(run, step_id="write")  # not ready yet
        self.complete(run, "gather", "gathered")
        run = self.record(run, step_id="gather")  # finished
        self.assertEqual(len(self.step(run, "gather")["data"]), 1)
        with self.assertRaises(NotFoundError):
            self.record(run, step_id="nine")
        with self.assertRaises(NotFoundError):
            self.workflows.record_step_data("run_nothing", "write", WORKER, self.op(), "hook", {})

    def test_data_is_taken_while_running_or_completed_and_not_otherwise(self):
        run = self.start()
        done = self.finish_full(run)
        self.assertEqual(done["state"], "completed")
        self.assertEqual(len(self.step(self.record(run), "write")["data"]), 1)
        paused = self.start()
        self.workflows.pause(paused["run_id"], LEAD, self.op())
        with self.assertRaises(StateConflictError):
            self.record(paused)
        self.workflows.resume(paused["run_id"], LEAD, self.op())
        self.record(paused)
        cancelled = self.start()
        self.workflows.cancel(cancelled["run_id"], LEAD, self.op())
        with self.assertRaises(StateConflictError):
            self.record(cancelled)

    def test_data_is_taken_by_a_plan_run_too(self):
        run = self.plan(["One", "Two"])
        run = self.record(run, step_id="s2")
        self.assertEqual(self.step(run, "s2")["data"][0]["data"], {"event": "done"})


class StepToolTests(StepModelCase):
    def setUp(self):
        self.runtime.calls.clear()

    def write_ready(self, output=None):
        run = self.start()
        self.complete(run, "gather", "gathered", {"facts": 3})
        return self.get(run)

    def run_tool(self, run, where, step_id="write", operation_id=None, actor=WORKER):
        return self.workflows.run_step_tool(run["run_id"], step_id, actor, operation_id or self.op(), where)

    def test_a_context_tool_is_run_and_its_answer_recorded(self):
        run = self.write_ready()
        result = self.run_tool(run, {"context": 2}, operation_id="tool-context")
        self.assertEqual(result["operation_id"], "tool-context")
        data = self.step(result["run"], "write")["data"]
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["kind"], "context")
        self.assertEqual(set(data[0]["data"]), {"index", "tool", "value"})
        self.assertEqual((data[0]["data"]["index"], data[0]["data"]["tool"]), (2, LOOKUP))
        asked = self.runtime.calls[-1]
        self.assertEqual(asked[0], "lookup.py")
        self.assertEqual(asked[1], {"run_id": run["run_id"], "step_id": "write", "purpose": "context", "arguments": {},
                                    "outputs": {"gather": {"facts": 3}}})
        self.assertEqual(data[0]["data"]["value"]["answer"], "found")
        context = self.ready(result["run"])["write"]["context"][2]
        self.assertEqual((context["state"], context["value"]["answer"]), ("recorded", "found"))
        # What the tool was asked is the invocation named by the run and the operation.
        invocation = "wt-" + hashlib.sha256(json.dumps([run["run_id"], "tool-context"], sort_keys=True,
                                                       separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(self.workflows.tools.receipt(invocation, actor=WORKER)["receipt"]["tool_ref"], LOOKUP)

    def test_a_hook_tool_is_run_with_its_event_and_the_steps_output(self):
        run = self.write_ready()
        run = self.workflows.submit_step(run["run_id"], "write", WORKER, self.op(), "written", {"words": 40})["run"]
        result = self.run_tool(run, {"hook": "approved", "action": 2})
        data = self.step(result["run"], "write")["data"][0]
        self.assertEqual(data["kind"], "hook")
        self.assertEqual({key: data["data"][key] for key in ("event", "action", "tool")},
                         {"event": "approved", "action": 2, "tool": LOOKUP})
        self.assertIn("value", data["data"])
        asked = self.runtime.calls[-1][1]
        self.assertEqual((asked["purpose"], asked["event"], asked["output"]), ("hook", "approved", {"words": 40}))
        self.assertEqual(asked["outputs"], {"gather": {"facts": 3}})
        # Once the step is completed its own output is handed over, and only steps before it are listed.
        run = self.workflows.review_step(run["run_id"], "write", LEAD, self.op(), True)["run"]
        self.run_tool(run, {"hook": "done", "action": 0})
        asked = self.runtime.calls[-1][1]
        self.assertEqual((asked["event"], asked["output"]), ("done", {"words": 40}))
        self.assertNotIn("write", asked["outputs"])

    def test_the_run_arguments_are_handed_over(self):
        run = self.plan([{"instructions": "One", "context": [{"tool": LOOKUP}]}])
        self.run_tool(run, {"context": 0}, step_id="s1")
        asked = self.runtime.calls[-1][1]
        self.assertEqual((asked["arguments"], asked["outputs"]), ({}, {}))
        self.assertNotIn("output", asked)
        self.assertNotIn("event", asked)

    def test_a_tool_that_fails_is_recorded_and_never_raises(self):
        run = self.plan([{"instructions": "One", "hooks": {"done": [{"tool": CRASH}]}, "context": [{"tool": CRASH}]}])
        result = self.run_tool(run, {"context": 0}, step_id="s1")
        step = self.step(result["run"], "s1")
        self.assertEqual(step["data"][0]["data"]["error"]["code"], "nonzero_exit")
        self.assertIn("status 3", step["data"][0]["data"]["error"]["message"])
        self.assertNotIn("value", step["data"][0]["data"])
        self.assertEqual((step["state"], step["verification"]), ("pending", "none"))
        self.assertEqual(self.ready(result["run"])["s1"]["context"][0]["state"], "failed")
        self.assertEqual(self.ready(result["run"])["s1"]["context"][0]["error"]["code"], "nonzero_exit")
        result = self.run_tool(result["run"], {"hook": "done", "action": 0}, step_id="s1")
        data = self.step(result["run"], "s1")["data"][1]
        self.assertEqual((data["kind"], data["data"]["event"], data["data"]["error"]["code"]),
                         ("hook", "done", "nonzero_exit"))

    def test_a_tool_that_cannot_be_run_is_recorded_too(self):
        # A tool whose code changed after the run started is not run: the pinned revision no longer holds.
        run = self.plan([{"instructions": "One", "context": [{"tool": BIG}]}])
        path = self.base / "tree" / "plugins" / "step-model" / "tools" / "big.py"
        path.write_text("# changed\n")
        try:
            result = self.run_tool(run, {"context": 0}, step_id="s1")
        finally:
            path.write_text("# stand-in\n")
        self.assertEqual(self.step(result["run"], "s1")["data"][0]["data"]["error"]["code"], "revision_conflict")

    def test_an_answer_longer_than_the_data_limit_is_recorded_as_an_error(self):
        run = self.plan([{"instructions": "One", "context": [{"tool": BIG}]}])
        result = self.run_tool(run, {"context": 0}, step_id="s1")
        data = self.step(result["run"], "s1")["data"][0]["data"]
        self.assertEqual(data["error"]["code"], "limit_exceeded")
        self.assertNotIn("value", data)
        self.assertEqual((data["index"], data["tool"]), (0, BIG))

    def test_a_repeated_call_returns_the_stored_result_and_does_not_run_the_tool_again(self):
        run = self.write_ready()
        first = self.run_tool(run, {"context": 2}, operation_id="tool-once")
        calls = len(self.runtime.calls)
        again = self.run_tool(run, {"context": 2}, operation_id="tool-once")
        self.assertEqual(first, again)
        self.assertEqual(len(self.runtime.calls), calls)
        self.assertEqual(len(self.step(self.get(run), "write")["data"]), 1)
        # Another operation ID is another call.
        self.run_tool(run, {"context": 2})
        self.assertEqual(len(self.runtime.calls), calls + 1)
        self.assertEqual(len(self.step(self.get(run), "write")["data"]), 2)
        with self.assertRaises(OperationConflictError):
            self.run_tool(run, {"hook": "done", "action": 0}, operation_id="tool-once")
        with self.assertRaises(OperationConflictError):
            self.run_tool(run, {"context": 2}, operation_id="tool-once", actor=LEAD)

    def test_a_retry_after_an_interruption_reads_the_receipt_instead_of_running_again(self):
        run = self.write_ready()
        operation_id = "tool-interrupted"
        # The first call got as far as the tool and no further: the operation is reserved and the receipt exists.
        original = self.workflows._event

        def crash(*args, **kwargs):
            raise RuntimeError("interrupted")
        self.workflows._event = crash
        try:
            with self.assertRaises(RuntimeError):
                self.run_tool(run, {"context": 2}, operation_id=operation_id)
        finally:
            self.workflows._event = original
        calls = len(self.runtime.calls)
        self.assertEqual(calls, 1)
        self.assertEqual(self.step(self.get(run), "write")["data"], [])
        # The gather step's output has moved on since; the retry must not be refused for a changed request.
        result = self.run_tool(run, {"context": 2}, operation_id=operation_id)
        self.assertEqual(len(self.runtime.calls), calls)
        self.assertEqual(self.step(result["run"], "write")["data"][0]["data"]["value"]["answer"], "found")

    def test_a_wrong_request_is_refused(self):
        run = self.write_ready()
        for where in (None, "context", {}, {"context": "2"}, {"context": True}, {"context": -1}, {"context": 1.5},
                      {"context": 2, "hook": "done"}, {"hook": "done"}, {"action": 0}, {"hook": 3, "action": 0},
                      {"hook": "done", "action": "0"}, {"hook": "done", "action": 0, "context": 0}, [2]):
            with self.subTest(where=where):
                with self.assertRaises(InvalidRequestError):
                    self.run_tool(run, where)
        # Not a tool of the step: a text source, an action that is no tool, a place past the end, an event left out.
        for where in ({"context": 0}, {"context": 1}, {"context": 3}, {"hook": "approved", "action": 0},
                      {"hook": "approved", "action": 1}, {"hook": "approved", "action": 3}, {"hook": "approved", "action": 4},
                      {"hook": "returned", "action": 0}, {"hook": "nonsense", "action": 0}):
            with self.subTest(where=where):
                with self.assertRaises(InvalidRequestError):
                    self.run_tool(run, where)
        with self.assertRaises(NotFoundError):
            self.run_tool(run, {"context": 0}, step_id="nine")
        with self.assertRaises(NotFoundError):
            self.workflows.run_step_tool("run_nothing", "write", WORKER, self.op(), {"context": 2})
        self.assertEqual(self.runtime.calls, [])
        self.assertEqual(self.step(self.get(run), "write")["data"], [])

    def test_no_tool_runs_for_a_run_that_is_cancelled_or_paused(self):
        run = self.write_ready()
        self.workflows.pause(run["run_id"], LEAD, self.op())
        with self.assertRaises(StateConflictError):
            self.run_tool(run, {"context": 2})
        self.workflows.cancel(run["run_id"], LEAD, self.op())
        with self.assertRaises(StateConflictError):
            self.run_tool(run, {"context": 2})
        self.assertEqual(self.runtime.calls, [])

    def test_a_tool_runs_for_a_completed_run(self):
        run = self.start()
        done = self.finish_full(run)
        result = self.run_tool(done, {"hook": "done", "action": 0})
        self.assertEqual(len(self.step(result["run"], "write")["data"]), 1)
        self.assertEqual(result["run"]["state"], "completed")


class OutputTests(StepModelCase):
    def test_the_output_is_recorded_once_a_run_is_completed(self):
        run = self.finish_full(self.start())
        result = self.workflows.set_output(run["run_id"], WORKER, "out-1", {"summary": "All done"}, "Short summary")
        self.assertEqual(result["operation_id"], "out-1")
        view = result["run"]
        self.assertEqual((view["output"], view["output_summary"]), ({"summary": "All done"}, "Short summary"))
        self.assertEqual(view["state"], "completed")
        event = self.events(view, "output_recorded")[0]
        self.assertEqual(event["actor"], WORKER)
        self.assertEqual((event["payload"]["output"], event["payload"]["summary"]),
                         ({"summary": "All done"}, "Short summary"))
        self.assertEqual(self.get(run)["output"], {"summary": "All done"})
        self.assertEqual(view["output_schema"]["required"], ["summary"])

    def test_a_value_that_does_not_match_the_schema_is_refused_with_the_reason(self):
        run = self.finish_full(self.start())
        for value in ({"summary": 3}, {}, {"summary": "x", "extra": 1}, "text", None):
            with self.subTest(value=value):
                with self.assertRaises(InvalidRequestError) as raised:
                    self.workflows.set_output(run["run_id"], WORKER, self.op(), value)
                self.assertIn("output schema", raised.exception.message)
                self.assertTrue(raised.exception.details["issues"])
                if value == {"summary": 3}:
                    self.assertIn("/summary", raised.exception.message)
        self.assertEqual(self.get(run)["output"], None)
        self.assertEqual(self.events(run, "output_recorded"), [])

    def test_the_output_is_recorded_once(self):
        run = self.finish_full(self.start())
        self.workflows.set_output(run["run_id"], WORKER, "out-once", {"summary": "First"})
        again = self.workflows.set_output(run["run_id"], WORKER, "out-once", {"summary": "First"})
        self.assertEqual(again["run"]["output"], {"summary": "First"})
        with self.assertRaises(StateConflictError):
            self.workflows.set_output(run["run_id"], WORKER, self.op(), {"summary": "Second"})
        with self.assertRaises(StateConflictError):
            self.workflows.set_output(run["run_id"], WORKER, self.op(), {"summary": "First"})
        with self.assertRaises(OperationConflictError):
            self.workflows.set_output(run["run_id"], WORKER, "out-once", {"summary": "Second"})
        self.assertEqual(len(self.events(run, "output_recorded")), 1)
        self.assertEqual(self.get(run)["output"], {"summary": "First"})

    def test_a_run_that_is_not_completed_takes_no_output(self):
        run = self.start()
        with self.assertRaises(StateConflictError):
            self.workflows.set_output(run["run_id"], WORKER, self.op(), {"summary": "Too early"})
        self.complete(run, "gather")
        with self.assertRaises(StateConflictError):
            self.workflows.set_output(run["run_id"], WORKER, self.op(), {"summary": "Still early"})
        cancelled = self.start()
        self.workflows.cancel(cancelled["run_id"], LEAD, self.op())
        with self.assertRaises(StateConflictError):
            self.workflows.set_output(cancelled["run_id"], WORKER, self.op(), {"summary": "Cancelled"})
        with self.assertRaises(NotFoundError):
            self.workflows.set_output("run_nothing", WORKER, self.op(), {"summary": "x"})
        self.assertEqual(self.get(run)["output"], None)

    def test_a_skipped_step_still_lets_the_run_finish_with_its_output(self):
        run = self.start()
        self.workflows.skip_step(run["run_id"], "gather", LEAD, self.op(), "Nothing to gather")
        self.complete(run, "write", "written")
        view = self.workflows.set_output(run["run_id"], WORKER, self.op(), {"summary": "Short"})["run"]
        self.assertEqual(view["output"], {"summary": "Short"})

    def test_a_summary_is_text_of_at_most_four_thousand_characters(self):
        run = self.finish_full(self.start())
        for summary in (3, None, ["x"], "x" * 4001):
            with self.assertRaises(InvalidRequestError):
                self.workflows.set_output(run["run_id"], WORKER, self.op(), {"summary": "x"}, summary)
        view = self.workflows.set_output(run["run_id"], WORKER, self.op(), {"summary": "x"}, "y" * 4000)["run"]
        self.assertEqual(len(view["output_summary"]), 4000)

    def test_a_workflow_without_a_schema_takes_any_json_value(self):
        for value in ({"a": [1, 2]}, [1, 2], "text", 3, None, True):
            with self.subTest(value=value):
                run = self.start("step-model/with-add-ref")
                self.assertIsNone(run["output_schema"])
                self.complete(run, "only")
                view = self.workflows.set_output(run["run_id"], WORKER, self.op(), value)["run"]
                self.assertEqual(view["output"], value)
                self.assertEqual(len(self.events(view, "output_recorded")), 1)

    def test_a_plan_run_takes_any_json_value(self):
        run = self.plan(["One"])
        self.assertIsNone(run["output_schema"])
        self.complete(run, "s1")
        view = self.workflows.set_output(run["run_id"], WORKER, self.op(), {"anything": [1, None]}, "Done")["run"]
        self.assertEqual((view["output"], view["output_summary"]), ({"anything": [1, None]}, "Done"))

    def test_a_value_that_is_not_json_is_refused(self):
        run = self.plan(["One"])
        self.complete(run, "s1")
        for value in (object(), {"n": float("nan")}, {1, 2}):
            with self.assertRaises(InvalidRequestError):
                self.workflows.set_output(run["run_id"], WORKER, self.op(), value)


class PlanStepFieldTests(StepModelCase):
    FIELDS = {"check": {"kind": "signoff", "signoff_id": "so-1"}, "notify": "done",
              "context": [{"ref": NOTE}, {"from_step": "s1"}],
              "hooks": {"approved": [{"text": "Well done."}, {"text_ref": NOTE}, {"notify": "starter"}]}}

    def test_a_plan_step_carries_the_step_fields(self):
        run = self.plan(["One", {"instructions": "Two", "meta": {"tag": 1}, **self.FIELDS}])
        first, second = self.step(run, "s1"), self.step(run, "s2")
        self.assertEqual((first["check"], first["notify"], first["context"], first["hooks"], first["data"]),
                         (None, None, [], {}, []))
        self.assertEqual((second["check"], second["notify"], second["context"]),
                         (self.FIELDS["check"], "done", self.FIELDS["context"]))
        self.assertEqual(second["hooks"]["approved"], [{"text": "Well done."},
                                                    {"text_ref": NOTE, "text": "Keep to the owner's tone.\n"},
                                                    {"notify": "starter"}])
        self.assertEqual(second["meta"], {"tag": 1})
        self.assertEqual(run["run"], {"session": "current"})
        _, selection, snapshot = self.stored(run)
        self.assertEqual(selection, {"package_ids": None, "project_id": None, "work_type": None})
        self.assertEqual(snapshot["texts"][NOTE]["text"], "Keep to the owner's tone.\n")
        self.assertNotIn("tools", snapshot)

    def test_the_context_of_a_plan_step_is_resolved_when_it_is_ready(self):
        run = self.plan(["One", {"instructions": "Two", "context": [{"from_step": "s1"}, {"ref": NOTE}]}])
        self.complete(run, "s1", "first", {"n": 1})
        self.assertEqual(self.ready(self.get(run))["s2"]["context"], [
            {"source": "step", "step_id": "s1", "note": "first", "output": {"n": 1}},
            {"source": "ref", "ref": NOTE, "text": "Keep to the owner's tone.\n"}])

    def test_the_fields_are_part_of_the_request(self):
        steps = ["One", {"instructions": "Two", **self.FIELDS}]
        operation_id = self.op()
        first = self.workflows.start_plan(steps, HOST, "task:t1", operation_id)["run"]
        again = self.workflows.start_plan(steps, HOST, "task:t1", operation_id)["run"]
        self.assertEqual(first["run_id"], again["run_id"])
        self.assertEqual(self.workflows.plan_run(operation_id)["run"]["run_id"], first["run_id"])
        for other in (["One", "Two"], ["One", {"instructions": "Two", **{**self.FIELDS, "notify": "start"}}],
                      ["One", {"instructions": "Two", "check": {"kind": "review"}}]):
            with self.assertRaises(OperationConflictError):
                self.workflows.start_plan(other, HOST, "task:t1", operation_id)
        # The selection is part of the request when it is given.
        selected = self.op()
        self.workflows.start_plan(["One"], HOST, "task:t1", selected, selection={"project_id": "p1"})
        with self.assertRaises(OperationConflictError):
            self.workflows.start_plan(["One"], HOST, "task:t1", selected)

    def test_a_plan_of_text_and_metadata_is_stored_exactly_as_before(self):
        operation_id = self.op()
        run = self.workflows.start_plan(["One", {"instructions": "Two", "meta": {"tag": 1}}, "Three"], HOST, "task:t1",
                                        operation_id, selection=None)["run"]
        revision, selection, snapshot = self.stored(run)
        expected = {"plan": True, "origin": "task:t1", "steps": [
            {"id": "s1", "instructions": "One"},
            {"id": "s2", "instructions": "Two", "depends_on": ["s1"], "meta": {"tag": 1}},
            {"id": "s3", "instructions": "Three", "depends_on": ["s2"]}]}
        self.assertEqual(snapshot, expected)
        digest = lambda value: hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                                         ensure_ascii=False).encode("utf-8")).hexdigest()
        self.assertEqual(revision, digest(expected))
        with self.workflows.ctx.store.reader() as conn:
            fingerprint = conn.execute("SELECT fingerprint FROM workflow_ops WHERE scope = 'start' AND operation_id = ?",
                                       (operation_id,)).fetchone()["fingerprint"]
        self.assertEqual(fingerprint, digest({"operation": "start_plan", "actor": HOST, "origin": "task:t1",
                                              "steps": ["One", "Two", "Three"], "meta": [None, {"tag": 1}, None]}))
        self.assertEqual(selection, {"package_ids": None, "project_id": None, "work_type": None})
        for step in run["steps"]:
            self.assertEqual((step["check"], step["notify"], step["context"], step["hooks"], step["data"]),
                             (None, None, [], {}, []))

    def test_a_step_with_a_field_that_breaks_a_rule_is_refused(self):
        bad = ({"check": {"kind": "command"}}, {"check": "review"}, {"check": {"kind": "tool"}},
               {"check": {"kind": "review", "path": "x"}}, {"notify": "never"}, {"notify": None},
               {"context": []}, {"context": [{"ref": NOTE}] * 9}, {"context": [{"ref": NOTE, "tool": LOOKUP}]},
               {"hooks": {"later": [{"text": "x"}]}}, {"hooks": {"done": []}}, {"hooks": {"done": [{"text": "x" * 4001}]}},
               {"hooks": {"done": [{"notify": "owner"}]}}, {"verifier": VERIFY}, {"depends_on": []},
               {"context": [{"from_step": "s2"}]}, {"context": [{"from_step": "s3"}]},
               {"context": [{"from_step": "s9"}]})
        for fields in bad:
            with self.subTest(fields=fields):
                operation_id = self.op()
                with self.assertRaises(InvalidRequestError):
                    self.workflows.start_plan(["One", {"instructions": "Two", **fields}, "Three"], HOST, "task:t1",
                                              operation_id)
                self.assertIsNone(self.workflows.plan_run(operation_id))
        with self.assertRaises(InvalidRequestError):
            self.workflows.start_plan([{"instructions": "One", "context": [{"from_step": "s1"}]}], HOST, "task:t1",
                                      self.op())

    def test_a_plan_that_names_an_entry_it_cannot_use_is_an_invalid_request(self):
        cases = ({"context": [{"ref": "step-model/missing"}]}, {"context": [{"ref": "nowhere/note"}]},
                 {"context": [{"ref": LOOKUP}]}, {"context": [{"tool": NOTE}]},
                 {"hooks": {"done": [{"text_ref": LOOKUP}]}}, {"hooks": {"done": [{"tool": NOTE}]}},
                 {"check": {"kind": "tool", "tool": NOTE}}, {"check": {"kind": "tool", "tool": "step-model/missing"}})
        for fields in cases:
            with self.subTest(fields=fields):
                operation_id = self.op()
                with self.assertRaises(InvalidRequestError):
                    self.workflows.start_plan([{"instructions": "One", **fields}], HOST, "task:t1", operation_id)
                self.assertIsNone(self.workflows.plan_run(operation_id))
        # An entry outside the selection is not usable either.
        with self.assertRaises(InvalidRequestError):
            self.plan([{"instructions": "One", "context": [{"ref": NOTE}]}], selection={"package_ids": ["other-package"]})
        run = self.plan([{"instructions": "One", "context": [{"ref": NOTE}]}], selection={"package_ids": ["step-model"]})
        self.assertEqual(self.stored(run)[1], {"package_ids": ["step-model"], "project_id": None, "work_type": None})

    def operations(self):
        with self.workflows.ctx.store.reader() as conn:
            return [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("runs", "workflow_ops", "run_events")]

    def test_a_plan_is_checked_without_being_started(self):
        before = self.operations()
        steps = ["One", {"instructions": "Two", "check": {"kind": "tool", "tool": VERIFY}, **{
            key: value for key, value in self.FIELDS.items() if key not in ("check",)}}]
        self.assertIsNone(self.workflows.check_plan(steps))
        self.assertIsNone(self.workflows.check_plan(steps, selection={"package_ids": ["step-model"]}))
        self.assertIsNone(self.workflows.check_plan(["Only text"]))
        # Nothing was started, written or frozen.
        self.assertEqual(self.operations(), before)

    def test_a_plan_is_checked_by_the_rules_and_the_catalog_that_start_plan_uses(self):
        cases = ({"context": [{"ref": "step-model/missing"}]}, {"context": [{"ref": LOOKUP}]}, {"context": [{"tool": NOTE}]},
                 {"hooks": {"done": [{"text_ref": LOOKUP}]}}, {"hooks": {"done": [{"tool": NOTE}]}},
                 {"check": {"kind": "tool", "tool": NOTE}}, {"check": {"kind": "command"}}, {"context": [{"from_step": "s1"}]},
                 {"hooks": {"done": []}}, {"notify": "never"})
        for fields in cases:
            with self.subTest(fields=fields):
                steps = [{"instructions": "One", **fields}]
                with self.assertRaises(InvalidRequestError) as checked:
                    self.workflows.check_plan(steps)
                with self.assertRaises(InvalidRequestError) as started:
                    self.workflows.start_plan(steps, HOST, "task:t1", self.op())
                self.assertEqual(checked.exception.message, started.exception.message)
        # The selection counts, and so do the number of steps and what an item may be.
        with self.assertRaises(InvalidRequestError):
            self.workflows.check_plan([{"instructions": "One", "context": [{"ref": NOTE}]}],
                                      selection={"package_ids": ["other-package"]})
        for bad in ([], "text", [7], [{"meta": {}}], ["x"] * 51):
            with self.subTest(steps=bad), self.assertRaises(InvalidRequestError):
                self.workflows.check_plan(bad)

    def test_a_plan_step_with_a_tool_check_is_verified_like_a_saved_workflow_step(self):
        run = self.plan(["One", {"instructions": "Two", "check": {"kind": "tool", "tool": VERIFY}}])
        verify = self.entry(VERIFY)
        _, _, snapshot = self.stored(run)
        step = snapshot["steps"][1]
        self.assertEqual((step["verifier"], step["check"]), (VERIFY, {"kind": "tool", "tool": VERIFY}))
        self.assertEqual((step["verifier_revision"], step["verifier_code_revision"]),
                         (verify.revision, verify.code_revision))
        self.complete(run, "s1")
        failed = self.complete(run, "s2", "done", {"ok": False})
        self.assertEqual((self.step(failed, "s2")["state"], self.step(failed, "s2")["verification"]), ("active", "failed"))
        self.assertEqual(self.step(failed, "s2")["attempts"][0]["feedback"], "not ok")
        passed = self.complete(run, "s2", "done again", {"ok": True})
        self.assertEqual((passed["state"], self.step(passed, "s2")["verification"]), ("completed", "verified"))
        self.assertEqual(self.step(passed, "s2")["check"], {"kind": "tool", "tool": VERIFY})

    def test_a_step_is_added_with_fields(self):
        run = self.plan(["One", "Two"])
        self.complete(run, "s1", "first", {"n": 1})
        operation_id = self.op()
        run = self.workflows.add_step(
            run["run_id"], "Between", WORKER, operation_id, after="s1", meta={"tag": 2},
            check={"kind": "tool", "tool": VERIFY}, notify="both",
            context=[{"from_step": "s1"}, {"ref": NOTE}, {"tool": LOOKUP}],
            hooks={"submitted": [{"text_ref": NOTE}, {"tool": LOOKUP}]})["run"]
        self.assertEqual([step["id"] for step in run["steps"]], ["s1", "s3", "s2"])
        added = self.step(run, "s3")
        self.assertEqual((added["check"], added["notify"], added["meta"], added["added"]),
                         ({"kind": "tool", "tool": VERIFY}, "both", {"tag": 2}, True))
        self.assertEqual(added["verifier"], VERIFY)
        self.assertEqual(added["hooks"]["submitted"][0], {"text_ref": NOTE, "text": "Keep to the owner's tone.\n"})
        self.assertEqual(self.ready(run)["s3"]["context"], [
            {"source": "step", "step_id": "s1", "note": "first", "output": {"n": 1}},
            {"source": "ref", "ref": NOTE, "text": "Keep to the owner's tone.\n"},
            {"source": "tool", "tool": LOOKUP, "state": "pending"}])
        _, _, snapshot = self.stored(run)
        self.assertEqual(sorted(snapshot["texts"]), [NOTE])
        self.assertEqual(sorted(snapshot["tools"]), [LOOKUP])
        # The same request again is the same answer; another one under that ID is a conflict.
        again = self.workflows.add_step(
            run["run_id"], "Between", WORKER, operation_id, after="s1", meta={"tag": 2},
            check={"kind": "tool", "tool": VERIFY}, notify="both",
            context=[{"from_step": "s1"}, {"ref": NOTE}, {"tool": LOOKUP}],
            hooks={"submitted": [{"text_ref": NOTE}, {"tool": LOOKUP}]})["run"]
        self.assertEqual(len(again["steps"]), 3)
        with self.assertRaises(OperationConflictError):
            self.workflows.add_step(run["run_id"], "Between", WORKER, operation_id, after="s1")
        self.complete(run, "s3", "between", {"ok": False})
        self.assertEqual(self.step(self.get(run), "s3")["verification"], "failed")

    def test_an_added_step_takes_context_from_the_steps_before_it_only(self):
        run = self.plan(["One", "Two", "Three"])
        for fields in ({"context": [{"from_step": "s2"}]}, {"context": [{"from_step": "s3"}]},
                       {"context": [{"from_step": "s9"}]}):
            with self.subTest(fields=fields):
                with self.assertRaises(InvalidRequestError):
                    self.workflows.add_step(run["run_id"], "Between", WORKER, self.op(), after="s1", **fields)
        run = self.workflows.add_step(run["run_id"], "Between", WORKER, self.op(), after="s1",
                                      context=[{"from_step": "s1"}])["run"]
        self.assertEqual(len(run["steps"]), 4)
        run = self.workflows.add_step(run["run_id"], "Last", WORKER, self.op(), context=[{"from_step": "s2"}])["run"]
        self.assertEqual(len(run["steps"]), 5)
        for fields in ({"check": "review"}, {"notify": "never"}, {"context": []}, {"hooks": {"done": []}}):
            with self.assertRaises(InvalidRequestError):
                self.workflows.add_step(run["run_id"], "Bad", WORKER, self.op(), **fields)
        self.assertEqual(len(self.get(run)["steps"]), 5)

    def test_an_added_step_names_only_entries_the_run_can_use(self):
        run = self.plan(["One"], selection={"package_ids": ["step-model"]})
        with self.assertRaises(InvalidRequestError):
            self.workflows.add_step(run["run_id"], "Two", WORKER, self.op(), context=[{"ref": "step-model/missing"}])
        with self.assertRaises(InvalidRequestError):
            self.workflows.add_step(run["run_id"], "Two", WORKER, self.op(), context=[{"tool": NOTE}])
        # With no selection of its own the step is looked up under the run's.
        with self.assertRaises(InvalidRequestError):
            self.workflows.add_step(run["run_id"], "Two", WORKER, self.op(), context=[{"ref": NOTE}],
                                    selection={"package_ids": ["other-package"]})
        run = self.workflows.add_step(run["run_id"], "Two", WORKER, self.op(), context=[{"ref": NOTE}])["run"]
        self.assertEqual(len(run["steps"]), 2)
        with self.assertRaises(NotFoundError):
            self.workflows.add_step("run_nothing", "Two", WORKER, self.op(), context=[{"ref": NOTE}])
        # A plain text step needs no catalog and keeps the call as it was.
        run = self.workflows.add_step(run["run_id"], "Three", WORKER, self.op())["run"]
        self.assertEqual(len(run["steps"]), 3)
        _, _, snapshot = self.stored(run)
        self.assertEqual(snapshot["steps"][2], {"id": "s3", "instructions": "Three", "depends_on": ["s2"], "added": True})

    def test_a_text_that_was_frozen_at_the_start_stays_frozen_for_a_later_step(self):
        run = self.plan([{"instructions": "One", "context": [{"ref": NOTE}]}])
        frozen = self.stored(run)[2]["texts"][NOTE]
        run = self.workflows.add_step(run["run_id"], "Two", WORKER, self.op(), hooks={"done": [{"text_ref": NOTE}]})["run"]
        self.assertEqual(self.stored(run)[2]["texts"][NOTE], frozen)

    def test_a_plan_takes_review_skip_and_data_like_any_other_run(self):
        run = self.plan([{"instructions": "One", "check": {"kind": "review"}}, "Two"])
        run = self.workflows.submit_step(run["run_id"], "s1", WORKER, self.op(), "done")["run"]
        run = self.workflows.review_step(run["run_id"], "s1", LEAD, self.op(), True)["run"]
        run = self.workflows.skip_step(run["run_id"], "s2", LEAD, self.op(), "Not needed")["run"]
        self.assertEqual(run["state"], "completed")

    def test_a_template_with_a_tool_check_is_refused_like_one_with_a_verifier(self):
        for ref in ("step-model/old-style", "step-model/new-style"):
            with self.subTest(ref=ref):
                with self.assertRaises(InvalidRequestError) as raised:
                    self.workflows.plan_template(ref)
                self.assertIn("verifier", raised.exception.message)
        self.assertEqual(self.workflows.plan_template("step-model/plain")["steps"][0], "Do the first thing.")


EXAMPLE = Path(__file__).resolve().parents[3] / "qorqut-agentic" / "examples" / "packages" / "example-project-workflow"


@unittest.skipUnless(EXAMPLE.is_dir(), "the example package is not in this tree")
class ExamplePackageTests(unittest.TestCase):
    """The shipped example is imported as it is and worked through."""

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        base = Path(cls.directory.name)
        cls.layer = AgenticLayer.initialize(base / "tree", base / "state")
        cls.layer.authoring.import_package({"actor_id": "tests", "actor_kind": "host", "reason": "example"},
                                           "example-project-workflow", {"directory": str(EXAMPLE)})

    def test_the_release_note_example_uses_the_new_fields(self):
        workflows = self.layer.workflows
        run = workflows.start("example-project-workflow/release-note", WORKER, operation_id="example-start")["run"]
        self.assertEqual(run["run"]["session"], "fresh")
        self.assertIn("plain words", run["run"]["add"])
        self.assertEqual(run["output_schema"]["required"], ["title", "body"])
        write = next(step for step in run["steps"] if step["id"] == "write")
        self.assertEqual((write["check"], write["notify"]), ({"kind": "review"}, "done"))
        self.assertEqual(write["hooks"]["returned"][0]["text"], "Read the reviewer's feedback and change only what it names.")
        workflows.complete_step(run["run_id"], "gather", WORKER, "example-gather", "listed", {"changes": ["a", "b"]})
        ready = workflows.get(run["run_id"])["run"]["ready_steps"][0]
        self.assertEqual([item["source"] for item in ready["context"]], ["ref", "step"])
        self.assertIn("Landing-page brief", ready["context"][0]["text"])
        self.assertEqual(ready["context"][1]["output"], {"changes": ["a", "b"]})
        workflows.submit_step(run["run_id"], "write", WORKER, "example-submit", "written", {"title": "T", "body": "B"})
        run = workflows.review_step(run["run_id"], "write", LEAD, "example-review", True)["run"]
        self.assertEqual(run["state"], "completed")
        with self.assertRaises(InvalidRequestError):
            workflows.set_output(run["run_id"], WORKER, "example-wrong", {"title": "T"})
        run = workflows.set_output(run["run_id"], WORKER, "example-output", {"title": "T", "body": "B"}, "Done")["run"]
        self.assertEqual((run["output"], run["output_summary"]), ({"title": "T", "body": "B"}, "Done"))

    def test_the_older_example_workflow_is_unchanged(self):
        run = self.layer.workflows.start("example-project-workflow/landing-page", WORKER, operation_id="example-old")["run"]
        self.assertEqual(run["state"], "waiting_arguments")
        self.assertEqual(run["run"], {"session": "current"})
        self.assertEqual(run["steps"][-1]["check"], {"kind": "tool", "tool": "example-project-workflow/check-landing-page"})


if __name__ == "__main__":
    unittest.main()
