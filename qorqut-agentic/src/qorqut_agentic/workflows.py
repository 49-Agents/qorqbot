from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from functools import cached_property
from typing import Any

from .catalog import Selection
from .changes import normalize_actor
from .core import LayerContext
from .errors import (AgenticError, InvalidRequestError, NotFoundError, OperationConflictError, StateConflictError,
                     UnavailableError, ValidationFailedError, VerificationBlockedError)
from .schemas import TEXT_REF_KINDS, validate_instance
from .steps import TOOL, ancestors, extra_ref_uses, tool_check, workflow_ref_uses
from .tools import Tools
from .util import check_operation_id, dumps, ensure, is_int, is_ref, json_digest, loads, new_id, sha256_hex, unpack

FINISHED = ("completed", "skipped")
AWAITING_REVIEW = "awaiting_review"
TEXT_LIMIT = 4000
STEP_DATA_LIMIT = 64000
# What the view of a step shows of its definition as it stands, where it is there.
_STEP_FIELDS = ("id", "instructions", "instruction_ref", "instruction_revision", "verifier", "verifier_revision",
                "verifier_code_revision")


def _fingerprint(kind, actor, **request):
    try:
        return json_digest({"operation": kind, "actor": actor, **request})
    except (TypeError, ValueError) as exc:
        raise InvalidRequestError(f"request must contain JSON values: {exc}") from exc


def _is_text(value):
    return isinstance(value, str) and len(value) <= TEXT_LIMIT


def _argument_records(snapshot, arguments, actor, defaults=False):
    ensure(isinstance(arguments, dict), "arguments must map names to value/source records")
    definitions = {arg["name"]: arg for arg in snapshot.get("arguments", [])}
    unknown = set(arguments) - set(definitions)
    ensure(not unknown, f"unknown argument names: {sorted(unknown)}")
    records = {}
    for name, arg in definitions.items():
        if name not in arguments:
            if defaults and arg["acquisition"] == "default":
                records[name] = {"value": arg["default"], "source": "default", "supplied_by": None, "confirmed": False,
                                 "note": None}
            continue
        what, mode, record = f"argument {name!r}", arg["acquisition"], arguments[name]
        ensure(isinstance(record, dict) and {"value", "source"} <= set(record) <= {"value", "source", "note", "confirmed"},
               f"{what} needs value/source and optional note/confirmed")
        ensure(isinstance(record["source"], str) and record["source"].strip(), f"{what} source must be a nonempty string")
        ensure(isinstance(record.get("note", ""), str), f"{what} note must be a string")
        ensure(isinstance(record.get("confirmed", False), bool), f"{what} confirmed must be a boolean")
        ensure(mode != "confirm_default" or record.get("confirmed"), f"{what} requires explicit confirmation",
               ValidationFailedError)
        ensure(mode != "derive" or record.get("note", "").strip(), f"{what} requires a derivation note",
               ValidationFailedError)
        try:
            dumps(record["value"])
        except (TypeError, ValueError) as exc:
            raise InvalidRequestError(f"{what} is not a JSON value") from exc
        issues = validate_instance(record["value"], arg["schema"])
        ensure(not issues, f"{what} violates its schema", ValidationFailedError, issues=issues)
        records[name] = {**record, "supplied_by": actor, "confirmed": record.get("confirmed", False),
                         "note": record.get("note")}
    return records


def _step_must(ok, step_id, problem):
    ensure(ok, f"step {step_id!r} {problem}", StateConflictError, step_id=step_id)


class _Run:
    """One run in the transaction of ``conn``, for the operation ``op`` of ``actor``."""

    def __init__(self, ctx, conn, run_id, actor=None, op=None):
        self.ctx, self.conn, self.id, self.actor, self.op = ctx, conn, check_operation_id(run_id, "run_id"), actor, op
        ensure(self.row, f"no workflow run {run_id!r}", NotFoundError)

    def sql(self, statement, **values):
        """``:run``, ``:actor``, ``:op`` and ``:now`` need not be given."""
        if ":now" in statement:
            values.setdefault("now", self.ctx.now())
        return self.conn.execute(statement, {"run": self.id, "actor": dumps(self.actor), "op": self.op, **values})

    @property
    def row(self):
        return self.sql("SELECT * FROM runs WHERE run_id = :run").fetchone()

    @cached_property
    def snapshot(self):
        return loads(self.row["snapshot"])

    def definition(self, step_id):
        found = next((step for step in self.snapshot["steps"] if step["id"] == step_id), None)
        ensure(found, f"no step {step_id!r}", NotFoundError)
        return found

    def step(self, step_id):
        return self.sql("SELECT * FROM run_steps WHERE run_id = :run AND step_id = :step", step=step_id).fetchone()

    def set_step(self, step_id, columns, **values):
        self.sql(f"UPDATE run_steps SET {columns} WHERE run_id = :run AND step_id = :step", step=step_id, **values)

    def activate(self, step_id, verification=None):
        self.set_step(step_id, "state = 'active', started_at = COALESCE(started_at, :now), started_by = "
                      "COALESCE(started_by, :actor), verification = COALESCE(:verification, verification)",
                      verification=verification)

    def attempt(self, where="operation_id = :op", **values):
        return self.sql(f"SELECT * FROM run_attempts WHERE run_id = :run AND {where} ORDER BY attempt_id DESC", **values
                        ).fetchone()

    def add_attempt(self, step_id, note, output, status, details, invocation_id=None):
        self.sql("INSERT INTO run_attempts(run_id, step_id, operation_id, at, updated_at, actor, note, output, status, "
                 "invocation_id, details) VALUES (:run, :step, :op, :now, :now, :actor, :note, :output, :status, :id, :details)",
                 step=step_id, note=note, output=dumps(output), status=status, id=invocation_id, details=dumps(details))

    def event(self, kind, /, **payload):
        self.sql("INSERT INTO run_events SELECT :run, COALESCE(MAX(ordinal), 0) + 1, :now, :kind, :actor, :payload "
                 "FROM run_events WHERE run_id = :run", kind=kind, payload=dumps(payload))
        self.sql("UPDATE runs SET updated_at = :now WHERE run_id = :run")

    def did(self, kind, /, **payload):
        self.event(kind, operation_id=self.op, **payload)

    def write_arguments(self, records):
        for name, record in records.items():
            self.sql("INSERT OR REPLACE INTO run_arguments(run_id, name, value, source, note, confirmed, supplied_by, at) "
                     "VALUES (:run, :name, :value, :source, :note, :confirmed, :supplied_by, :now)",
                     **{**record, "name": name, "value": dumps(record["value"]), "supplied_by": dumps(record["supplied_by"])})

    def must_be(self, states, consequence, before="run is "):
        control = self.row["control"]
        ensure(control in states, f"{before}{control}{consequence}", StateConflictError)

    def progress(self, step_id):
        self.must_be(("running",), "; progress is not allowed")
        return self.definition(step_id)

    def data_step(self, step_id):
        self.must_be(("running", "completed"), "; nothing is recorded for its steps")
        return self.definition(step_id)

    def unfinished(self, step_id):
        self.progress(step_id)
        step = self.step(step_id)
        _step_must(step["state"] not in FINISHED, step_id, f"is already {step['state']}")
        return step

    def ready(self, step_id):
        """The view of the run, whose step must be ready; locks the arguments the step may now use."""
        self.progress(step_id)
        view = self.view()
        _step_must(any(item["step_id"] == step_id for item in view["ready_steps"]), step_id, "is not ready")
        for arg in self.snapshot.get("arguments", []):
            if arg.get("step", step_id) == step_id:
                self.sql("UPDATE run_arguments SET locked = 1 WHERE run_id = :run AND name = :name", name=arg["name"])
        return view

    def complete(self, step_id, note, output, verification):
        now = self.ctx.now()
        self.set_step(step_id, "state = 'completed', verification = :verification, completed_at = :now, "
                      "completed_by = :actor, completion_note = :note, output = :output", verification=verification, now=now,
                      note=note, output=dumps(output))
        self.did("step_completed", step_id=step_id, verification=verification)
        self.finish(now)

    def finish(self, now):
        if not self.sql(f"SELECT 1 FROM run_steps WHERE run_id = :run AND state NOT IN {FINISHED}").fetchone():
            self.sql("UPDATE runs SET control = 'completed', completed_at = :now WHERE run_id = :run", now=now)
            self.event("completed")

    def generation(self):
        """Moves when the run is paused, resumed or cancelled."""
        return self.sql("SELECT COALESCE(MAX(ordinal), 0) FROM run_events WHERE run_id = :run "
                        "AND type IN ('pause', 'resume', 'cancel')").fetchone()[0]

    def unresolved(self, step_id):
        """Whether a check of the step may have run its tool and nobody knows what came of it."""
        return self.sql("SELECT 1 FROM run_attempts a JOIN invocations i ON i.invocation_id = a.invocation_id "
                        "WHERE a.run_id = :run AND a.step_id = :step AND i.status IN ('in_flight', 'indeterminate')",
                        step=step_id).fetchone() is not None

    def answer(self, scope=None, blocked=None):
        result = self.unanswered()
        if blocked:
            result = {"error": {"code": "verification_blocked", "message": f"verification blocked: {blocked}",
                                "details": {**result, "reason": blocked, "attempt_recorded": True}}}
        self.sql("UPDATE workflow_ops SET result = :result WHERE scope = :scope AND operation_id = :op",
                 result=dumps(result), scope=scope or self.id)
        return result

    def unanswered(self):
        return {"run": self.view(), "operation_id": self.op}

    def view(self):
        row, snapshot = self.row, self.snapshot
        arguments = {item["name"]: {
            **unpack(item, "value", "supplied_by", names=("value", "source", "note", "confirmed", "locked", "supplied_by", "at")),
            "confirmed": bool(item["confirmed"]), "locked": bool(item["locked"])}
                     for item in self.sql("SELECT * FROM run_arguments WHERE run_id = :run")}
        events = [unpack(item, "actor", "payload", names=("ordinal", "at", "type", "actor", "payload"))
                  for item in self.sql("SELECT * FROM run_events WHERE run_id = :run ORDER BY ordinal")]
        data, attempts, recorded = defaultdict(list), defaultdict(list), {}
        for event in events:
            payload = event["payload"]
            if event["type"] == "step_data":
                data[payload["step_id"]].append({"kind": payload["kind"], "data": payload["data"], "at": event["at"],
                                                 "actor": event["actor"]})
            elif event["type"] == "output_recorded":
                recorded = payload
        for item in self.sql("SELECT * FROM run_attempts WHERE run_id = :run ORDER BY attempt_id"):
            attempts[item["step_id"]].append(unpack(item, "actor", "output", "details"))
        stored = {item["step_id"]: unpack(item, "started_by", "completed_by", "output", names=(
            "state", "verification", "started_at", "started_by", "completed_at", "completed_by", "completion_note", "output"))
                  for item in self.sql("SELECT * FROM run_steps WHERE run_id = :run")}
        finished = {name for name, step in stored.items() if step["state"] in FINISHED}

        def reached(definition):
            return finished.issuperset(definition.get("depends_on", []))

        missing = [arg for arg in snapshot.get("arguments", []) if arg["name"] not in arguments]
        # Asked for before the start, an argument holds the whole run back even if it names a step.
        local = [arg for arg in missing if "step" in arg and arg["acquisition"] != "ask_before_start"]
        waiting, running = len(local) < len(missing), row["control"] == "running"
        requests = [{**{key: arg.get(key) for key in ("name", "schema", "prompt", "acquisition", "step")},
                     **({"proposed_default": arg["default"]} if "default" in arg else {})}
                    for arg in missing if arg not in local or not waiting and reached(self.definition(arg["step"]))]
        texts = snapshot.get("texts", {})
        steps = {}
        for definition in snapshot["steps"]:
            name = definition["id"]
            step = steps[name] = {
                **stored[name], **{key: definition[key] for key in _STEP_FIELDS if key in definition},
                "depends_on": definition.get("depends_on", []),
                # A run of an older version has only the verifier of a step, not its check.
                "check": definition.get("check") or (
                    {"kind": "tool", "tool": definition["verifier"]} if "verifier" in definition else None),
                "notify": definition.get("notify"), "context": definition.get("context", []),
                "hooks": {event: [{**action, **({"text": texts[action["text_ref"]]["text"]} if "text_ref" in action else {})}
                                  for action in actions] for event, actions in (definition.get("hooks") or {}).items()},
                "data": data[name], "attempts": attempts[name]}
            step["ready"] = (running and name not in finished and not waiting and reached(definition)
                             and step["verification"] != AWAITING_REVIEW and all(arg["step"] != name for arg in local)
                             and all(item["status"] != "verifying" for item in attempts[name]))
        values = {name: item["value"] for name, item in arguments.items()}
        block, output = snapshot.get("run") or {}, snapshot.get("output") or {}
        added = {"add": texts[block["add_ref"]]["text"]} if "add_ref" in block else {}
        return {
            **unpack(row, names=("run_id", "workflow_ref", "workflow_revision")),
            "state": "waiting_arguments" if running and waiting else row["control"],
            **unpack(row, "actor", "selection", names=(
                "actor", "selection", "created_at", "updated_at", "completed_at", "cancelled_at")),
            "run": {"session": "current", **added, **block}, "output_schema": output.get("schema"),
            "output_description": output.get("description"), "output": recorded.get("output"),
            "output_summary": recorded.get("summary", ""), "arguments": arguments, "steps": list(steps.values()),
            "ready_steps": [{"step_id": name, "instructions": step["instructions"], "arguments": values,
                             "context": self._context(step, steps)} for name, step in steps.items() if step["ready"]],
            "argument_requests": [] if row["control"] in ("completed", "cancelled") else requests, "events": events}

    def _context(self, step, steps):
        items = []
        for index, item in enumerate(step["context"]):
            if "ref" in item:
                items.append({"source": "ref", "ref": item["ref"], "text": self.snapshot["texts"][item["ref"]]["text"]})
            elif "from_step" in item:
                source = steps[item["from_step"]]
                items.append({"source": "step", "step_id": source["id"], "note": source["completion_note"],
                              "output": source["output"]})
            else:
                answers = [record["data"] for record in step["data"]
                           if record["kind"] == "context" and record["data"].get("index") == index]
                answer = ({"state": "pending"} if not answers
                          else {"state": "failed", "error": answers[-1]["error"]} if "error" in answers[-1]
                          else {"state": "recorded", "value": answers[-1].get("value")})
                items.append({"source": "tool", "tool": item["tool"], **answer})
        return items

    def tool_input(self, step_id, purpose, event):
        rows = {row["step_id"]: row for row in self.sql("SELECT * FROM run_steps WHERE run_id = :run")}
        before = ancestors({step["id"]: step.get("depends_on", []) for step in self.snapshot["steps"]}, step_id)
        given = {"run_id": self.id, "step_id": step_id, "purpose": purpose, **({"event": event} if event else {}),
                 "arguments": {name: loads(value) for name, value in self.sql(
                     "SELECT name, value FROM run_arguments WHERE run_id = :run ORDER BY name")}}
        output = loads(rows[step_id]["output"]) if rows[step_id]["state"] == "completed" else None
        if output is None and (last := self.attempt("step_id = :step", step=step_id)):
            output = loads(last["output"])
        if output is not None:
            given["output"] = output
        given["outputs"] = {step["id"]: loads(rows[step["id"]]["output"]) for step in self.snapshot["steps"]
                            if step["id"] in before and rows[step["id"]]["state"] in FINISHED}
        return given


def _known(conn, scope, operation_id, fingerprint=None):
    """The stored operation; its result is ``None`` while it is only reserved."""
    check_operation_id(operation_id)
    row = conn.execute("SELECT * FROM workflow_ops WHERE scope = ? AND operation_id = ?", (scope, operation_id)).fetchone()
    ensure(row is None or fingerprint in (None, row["fingerprint"]),
           "operation ID was already used for a different request", OperationConflictError, operation_id=operation_id)
    return row


class Workflows:
    def __init__(self, ctx: LayerContext, tools: Tools):
        self.ctx = ctx
        self.tools = tools

    def _snapshot(self, ref, selection):
        """``(revision, definition)`` with the texts and the revisions of the tools it names frozen into it."""
        ensure(is_ref(ref), "ref must be package-id/entry-id")
        with self.ctx.reading() as catalog:
            entry = catalog.get(ref)
            ensure(entry, f"no valid workflow entry {ref!r}", NotFoundError, ref=ref)
            ensure(entry.kind == "workflow", f"{ref} is not a workflow")
            available, problems = catalog.availability(entry, selection)
            ensure(available, f"workflow {ref} is unavailable", UnavailableError, diagnostics=problems)
            snapshot = loads(dumps(entry.definition))

            def read(target):
                data = catalog.source.read(target.root_path)
                ensure(sha256_hex(data) == target.revision, "instruction changed while taking workflow snapshot",
                       StateConflictError)
                try:
                    return data.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise InvalidRequestError(f"{target.ref} is not text", details={"ref": target.ref}) from exc

            for step in snapshot["steps"]:
                if "instruction_ref" in step:
                    text = catalog.get(step["instruction_ref"])
                    step.update(instructions=read(text), instruction_revision=text.revision)
                if tool := tool_check(step):
                    pinned = self.tools.locate(catalog, tool, selection)
                    step.update(verifier=tool, check={"kind": "tool", "tool": tool}, verifier_revision=pinned.revision,
                                verifier_code_revision=pinned.code_revision)
            frozen: dict[str, dict[str, Any]] = {"texts": {}, "tools": {}}
            for name, expected, _ in workflow_ref_uses(snapshot, extra_ref_uses):
                if expected == TOOL:
                    pinned = self.tools.locate(catalog, name, selection)
                    frozen["tools"][name] = {"revision": pinned.revision, "code_revision": pinned.code_revision}
                else:
                    text = catalog.get(name)
                    ensure(text, f"no valid catalog entry {name!r}", NotFoundError, ref=name)
                    ensure(text.kind in TEXT_REF_KINDS, f"{name} is a {text.kind}, not a text entry", ref=name)
                    catalog.require_available(text, selection)
                    frozen["texts"][name] = {"revision": text.revision, "text": read(text)}
            return entry.revision, {**snapshot, **{key: found for key, found in frozen.items() if found}}

    @contextmanager
    def _writing(self, run_id, actor, operation_id, uncertain=False):
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id, allow_uncertain_control=uncertain)
            yield _Run(self.ctx, conn, run_id, actor, operation_id)

    def _reserve(self, conn, scope, operation_id, fingerprint):
        conn.execute("INSERT INTO workflow_ops(scope, operation_id, fingerprint, created_at) VALUES (?, ?, ?, ?)",
                     (scope, operation_id, fingerprint, self.ctx.now()))

    def _operate(self, kind, run_id, actor, operation_id, work, uncertain=False, **request):
        """Do ``work(run)`` once for the operation id; what it raises undoes everything."""
        actor = normalize_actor(actor)
        fingerprint = _fingerprint(kind, actor, run_id=run_id, **request)
        with self._writing(run_id, actor, operation_id, uncertain) as run:
            if known := _known(run.conn, run_id, operation_id, fingerprint):
                return loads(known["result"])
            self._reserve(run.conn, run_id, operation_id, fingerprint)
            work(run)
            return run.answer()

    def get(self, run_id):
        with self.ctx.store.reader() as conn:
            conn.execute("BEGIN")
            return {"run": _Run(self.ctx, conn, run_id).view()}

    def list(self, state=None, limit=100, offset=0, *, actor=None):
        ensure(state is None or isinstance(state, str) and state in (
            "waiting_arguments", "running", "paused", "completed", "cancelled"), "unknown workflow state")
        ensure(is_int(limit, 1, 1000), "limit must be an integer between 1 and 1000")
        ensure(is_int(offset, 0), "offset must be a nonnegative integer")
        creator = None if actor is None else dumps(normalize_actor(actor))
        with self.ctx.store.reader() as conn:
            conn.execute("BEGIN")
            runs = [_Run(self.ctx, conn, row[0]).view() for row in conn.execute(
                "SELECT run_id FROM runs WHERE :actor IS NULL OR actor = :actor ORDER BY created_at, run_id",
                {"actor": creator}).fetchall()]
        runs = [run for run in runs if state in (None, run["state"])]
        return {"runs": runs[offset:offset + limit], "total": len(runs)}

    def start(self, ref, actor, arguments=None, selection=None, operation_id=None):
        actor = normalize_actor(actor)
        selection = Selection.from_value(selection)
        operation_id = new_id("op") if operation_id is None else operation_id
        fingerprint = _fingerprint("start", actor, ref=ref, arguments=arguments, selection=selection.to_dict())
        with self.ctx.store.reader() as conn:
            if known := _known(conn, "start", operation_id, fingerprint):
                return loads(known["result"])
        revision, snapshot = self._snapshot(ref, selection)
        records = _argument_records(snapshot, {} if arguments is None else arguments, actor, defaults=True)
        run_id, now = new_id("run"), self.ctx.now()
        self.ctx.require_no_check_mutation()
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            if known := _known(conn, "start", operation_id, fingerprint):
                return loads(known["result"])
            self._reserve(conn, "start", operation_id, fingerprint)
            conn.execute("INSERT INTO runs(run_id, workflow_ref, workflow_revision, created_at, updated_at, actor, control, "
                         "selection, snapshot) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?)",
                         (run_id, ref, revision, now, now, dumps(actor), dumps(selection.to_dict()), dumps(snapshot)))
            conn.executemany("INSERT INTO run_steps(run_id, step_id, state, verification) VALUES (?, ?, 'pending', 'none')",
                             [(run_id, step["id"]) for step in snapshot["steps"]])
            run = _Run(self.ctx, conn, run_id, actor, operation_id)
            run.write_arguments(records)
            run.did("started", arguments=records)
            return run.answer("start")

    def _control(self, run_id, actor, operation_id, action, allowed, target):
        def work(run):
            run.must_be(allowed, " run", f"cannot {action} a ")
            run.sql(f"UPDATE runs SET control = :target, cancelled_at = {':now' if action == 'cancel' else 'NULL'} "
                    "WHERE run_id = :run", target=target)
            run.did(action)
        return self._operate(action, run_id, actor, operation_id, work, uncertain=True)

    def pause(self, run_id, actor, operation_id):
        return self._control(run_id, actor, operation_id, "pause", ("running",), "paused")

    def resume(self, run_id, actor, operation_id):
        return self._control(run_id, actor, operation_id, "resume", ("paused",), "running")

    def cancel(self, run_id, actor, operation_id):
        return self._control(run_id, actor, operation_id, "cancel", ("running", "paused"), "cancelled")

    def supply_arguments(self, run_id, arguments, actor, operation_id):
        def work(run):
            run.must_be(("running",), "; progress is not allowed")
            records = _argument_records(run.snapshot, arguments, run.actor)
            locked = {name: loads(value) for name, value in run.sql(
                "SELECT name, value FROM run_arguments WHERE run_id = :run AND locked")}
            for name in [name for name in records if name in locked]:
                ensure(json_digest(locked[name]) == json_digest(records[name]["value"]),
                       f"argument {name!r} has already been consumed and is locked", StateConflictError)
                del records[name]  # the same value again leaves its first source on record
            run.write_arguments(records)
            run.did("arguments_supplied", arguments=records)
        return self._operate("supply_arguments", run_id, actor, operation_id, work, arguments=arguments)

    def start_step(self, run_id, step_id, actor, operation_id):
        def work(run):
            run.ready(step_id)
            ensure(run.step(step_id)["state"] == "pending", "step has already started", StateConflictError)
            run.activate(step_id)
            run.did("step_started", step_id=step_id)
        return self._operate("start_step", run_id, actor, operation_id, work, step_id=step_id)

    def submit_step(self, run_id, step_id, actor, operation_id, note="", output=None):
        actor = normalize_actor(actor)
        ensure(isinstance(note, str), "note must be a string", field="note")

        def work(run):
            _step_must(run.unfinished(step_id)["verification"] != AWAITING_REVIEW, step_id, "already awaits review")
            run.ready(step_id)
            run.add_attempt(step_id, note, output, "submitted", {})
            run.activate(step_id, AWAITING_REVIEW)
            run.did("step_submitted", step_id=step_id)
        return self._operate("submit_step", run_id, actor, operation_id, work, step_id=step_id, note=note, output=output)

    def review_step(self, run_id, step_id, actor, operation_id, passed, feedback=""):
        actor = normalize_actor(actor)
        ensure(type(passed) is bool, "passed must be true or false", field="passed")
        ensure(_is_text(feedback), f"feedback must be text of at most {TEXT_LIMIT} characters", field="feedback")
        feedback = feedback.strip()
        ensure(passed or feedback, "a step is sent back with feedback", field="feedback")

        def work(run):
            run.progress(step_id)
            attempt = run.attempt("step_id = :step AND status = 'submitted'", step=step_id)
            _step_must(attempt and run.step(step_id)["verification"] == AWAITING_REVIEW, step_id, "does not await review")
            now = self.ctx.now()
            run.sql("UPDATE run_attempts SET status = :status, feedback = :feedback, details = :details, updated_at = :now "
                    "WHERE attempt_id = :id", id=attempt["attempt_id"], status="approved" if passed else "rejected", now=now,
                    feedback=feedback or None, details=dumps({
                        **(loads(attempt["details"]) or {}), "reviewed_by": actor, "reviewed_at": now,
                        "review_operation_id": operation_id}))
            run.did("step_reviewed", step_id=step_id, passed=passed, submission_operation_id=attempt["operation_id"])
            if passed:
                run.complete(step_id, attempt["note"], loads(attempt["output"]), "reviewed")
            else:
                run.set_step(step_id, "verification = 'rejected'")
        return self._operate("review_step", run_id, actor, operation_id, work, step_id=step_id, passed=passed,
                             feedback=feedback)

    def skip_step(self, run_id, step_id, actor, operation_id, reason):
        """A check that was cut off is closed with the step as ``blocked`` and never starts its tool afterwards."""
        actor = normalize_actor(actor)
        ensure(_is_text(reason) and reason.strip(), f"reason must be text of 1-{TEXT_LIMIT} characters", field="reason")
        reason = reason.strip()
        with self.ctx.store.reader() as conn:
            checks = conn.execute("SELECT invocation_id FROM run_attempts WHERE run_id = ? AND step_id = ? "
                                  "AND status = 'verifying'", (run_id, step_id)).fetchall()
        for check in checks:
            self._stored_receipt(check[0])  # settles that of a process that is gone

        def work(run):
            verification = run.unfinished(step_id)["verification"]
            # Without a receipt the tool has not started, and ``admit`` in _complete_step keeps it from starting later.
            attempt = run.attempt("step_id = :step AND status = 'verifying'", step=step_id)
            receipt = attempt and self.tools.recorded(run.conn, attempt["invocation_id"])
            _step_must(not receipt or receipt["status"] != "in_flight", step_id,
                       "is being verified; it can be skipped once its check has ended")
            now, withdrawn = self.ctx.now(), verification == AWAITING_REVIEW
            run.sql("UPDATE run_attempts SET status = 'withdrawn', updated_at = :now WHERE run_id = :run AND step_id = :step "
                    "AND status = 'submitted'", now=now, step=step_id)
            run.set_step(step_id, "state = 'skipped', completed_at = :now, completed_by = :actor, completion_note = :reason, "
                         "verification = :verification", now=now, reason=reason,
                         verification="none" if withdrawn else "blocked" if attempt else verification)
            run.did("step_skipped", step_id=step_id, reason=reason, **({"withdrawn": True} if withdrawn else {}),
                    **({"unresolved": True} if run.unresolved(step_id) else {}))
            if attempt:
                self._record_check(
                    _Run(self.ctx, run.conn, run_id, loads(attempt["actor"]), attempt["operation_id"]), step_id, receipt,
                    None if receipt else {"code": "step_skipped", "details": {},
                                          "message": "the step was skipped before its check ran"})
            run.finish(now)
        return self._operate("skip_step", run_id, actor, operation_id, work, step_id=step_id, reason=reason)

    def record_step_data(self, run_id, step_id, actor, operation_id, kind, data):
        actor = normalize_actor(actor)
        ensure(kind in ("context", "hook"), "kind must be one of ['context', 'hook']", field="kind")
        ensure(isinstance(data, dict), "data must be an object", field="data")
        try:
            size = len(dumps(data))
        except (TypeError, ValueError) as exc:
            raise InvalidRequestError(f"data must contain JSON values: {exc}", details={"field": "data"}) from exc
        ensure(size <= STEP_DATA_LIMIT, f"data must serialize to at most {STEP_DATA_LIMIT} characters", field="data")

        def work(run):
            run.data_step(step_id)
            run.did("step_data", step_id=step_id, kind=kind, data=data)
        return self._operate("record_step_data", run_id, actor, operation_id, work, step_id=step_id, data_kind=kind,
                             data=data)

    def set_output(self, run_id, actor, operation_id, output, summary=""):
        actor = normalize_actor(actor)
        ensure(_is_text(summary), f"summary must be text of at most {TEXT_LIMIT} characters", field="summary")

        def work(run):
            run.must_be(("completed",), "; its output is recorded when it is completed")
            ensure(not run.sql("SELECT 1 FROM run_events WHERE run_id = :run AND type = 'output_recorded'").fetchone(),
                   "the output of this run is already recorded", StateConflictError)
            problems = validate_instance(output, run.snapshot["output"]["schema"]) if "output" in run.snapshot else []
            ensure(not problems, f"output does not match the workflow's output schema: {''.join(problems[:1])}",
                   field="output", issues=problems)
            run.did("output_recorded", output=output, summary=summary)
        return self._operate("set_output", run_id, actor, operation_id, work, output=output, summary=summary)

    def _stored_receipt(self, invocation_id, actor=None, selection=None):
        try:
            return self.tools.receipt(invocation_id, actor=actor, selection=selection)["receipt"]
        except NotFoundError:
            return None

    def run_step_tool(self, run_id, step_id, actor, operation_id, where):
        actor = normalize_actor(actor)
        in_context = isinstance(where, dict) and set(where) == {"context"}
        ensure(in_context or isinstance(where, dict) and set(where) == {"hook", "action"} and isinstance(where["hook"], str),
               "where is {context: index} or {hook: event, action: index}", field="where")
        purpose, index = ("context", where["context"]) if in_context else ("hook", where["action"])
        ensure(is_int(index, 0), "an index is a nonnegative integer", field="where")
        fingerprint = _fingerprint("run_step_tool", actor, run_id=run_id, step_id=step_id, where=where)
        with self._writing(run_id, actor, operation_id) as run:
            known = _known(run.conn, run_id, operation_id, fingerprint)
            if known and known["result"]:
                return loads(known["result"])
            step = run.data_step(step_id)
            items = step.get("context", []) if in_context else (step.get("hooks") or {}).get(where["hook"], [])
            ensure(index < len(items) and "tool" in items[index], "where does not name a tool of the step", field="where")
            ref = items[index]["tool"]
            pinned = run.snapshot.get("tools", {}).get(ref)
            ensure(pinned, f"the run holds no pinned tool {ref!r}", StateConflictError, ref=ref)
            given, selection = run.tool_input(step_id, purpose, where.get("hook")), loads(run.row["selection"])
            if not known:
                self._reserve(run.conn, run_id, operation_id, fingerprint)
        invocation_id = "wt-" + json_digest([run_id, operation_id])
        receipt = None
        try:
            # A retry looks for the receipt first: its input may have moved on, but the tool must not run again.
            receipt = self._stored_receipt(invocation_id, actor, selection) or self.tools.invoke(
                ref, given, invocation_id, actor, selection, pinned["revision"], pinned["code_revision"])["receipt"]
            answer = {"value": receipt["output"]} if receipt["status"] == "succeeded" else {
                "error": dict(zip(("code", "message"), _failure(receipt, "tool")))}
        except AgenticError as exc:
            answer = {"error": {"code": exc.code, "message": exc.message}}
        with self._writing(run_id, actor, operation_id) as run:
            if result := _known(run.conn, run_id, operation_id)["result"]:
                return loads(result)
            if receipt and receipt["status"] == "in_flight":  # an identical call is at it and will record it
                return run.unanswered()
            run.data_step(step_id)
            data = {**({"index": index} if in_context else {"event": where["hook"], "action": index}), "tool": ref}
            if len(dumps({**data, **answer})) > STEP_DATA_LIMIT:
                answer = {"error": {"code": "limit_exceeded",
                                    "message": f"the tool's answer exceeds {STEP_DATA_LIMIT} characters"}}
            run.did("step_data", step_id=step_id, kind=purpose, data={**data, **answer})
            return run.answer()

    def complete_step(self, run_id, step_id, actor, operation_id, completion_note="", output=None):
        result = self._complete_step(run_id, step_id, normalize_actor(actor), operation_id, completion_note, output)
        if "error" in result:  # raised only here, when everything has been recorded
            raise VerificationBlockedError(result["error"]["message"], details=result["error"]["details"])
        return result

    def _complete_step(self, run_id, step_id, actor, operation_id, note, output):
        ensure(isinstance(note, str), "completion_note must be a string")
        fingerprint = _fingerprint("complete_step", actor, run_id=run_id, step_id=step_id, completion_note=note,
                                   output=output)
        with self._writing(run_id, actor, operation_id) as run:
            known = _known(run.conn, run_id, operation_id, fingerprint)
            if not known:
                self._open_check(run, step_id, note, output)
                self._reserve(run.conn, run_id, operation_id, fingerprint)
            elif known["result"]:
                return loads(known["result"])
            definition = run.definition(step_id)
            if "verifier" not in definition:
                run.complete(step_id, note, output, "declared")
                return run.answer()
            selection, attempt = loads(run.row["selection"]), run.attempt()
        invocation_id, details = attempt["invocation_id"], loads(attempt["details"])
        self.ctx.hook("after_workflow_attempt_recorded", run_id=run_id, operation_id=operation_id)
        started = False

        def admit(conn):
            """Refuses when the run was controlled, the step skipped or the attempt closed since it was recorded."""
            run = _Run(self.ctx, conn, run_id, op=operation_id)
            ensure(run.row["control"] == "running" and run.generation() == details["control_generation"],
                   "control changed before verifier dispatch", AgenticError, code="control_changed")
            ensure(run.step(step_id)["state"] != "skipped", "the step was skipped before verifier dispatch", AgenticError,
                   code="step_skipped")
            ensure(run.attempt()["status"] == "verifying", "the check was closed before verifier dispatch",
                   StateConflictError, step_id=step_id)

        def start(conn):
            nonlocal started
            admit(conn)
            # A receipt that is there already is that of an identical call, and then this one starts nothing.
            started = self.tools.recorded(conn, invocation_id) is None

        receipt = error = None
        try:
            if known:
                receipt = self._stored_receipt(invocation_id, actor, selection)
            if receipt is None:
                with self.ctx.store.reader() as conn:
                    admit(conn)
                receipt = self.tools.invoke(
                    definition["verifier"], {"run_id": run_id, "step_id": step_id, "arguments": details["arguments"],
                                             "output": output, "completion_note": note}, invocation_id, actor, selection,
                    definition["verifier_revision"], definition["verifier_code_revision"], start)["receipt"]
        except AgenticError as exc:
            error = exc.to_dict()
        with self._writing(run_id, actor, operation_id) as run:
            if result := _known(run.conn, run_id, operation_id)["result"]:
                return loads(result)
            if receipt is None:
                # An identical call may have started the tool meanwhile. Its receipt counts, and while the tool runs the check
                # stays open; only the call that started the tool closes the check over a receipt that is still open.
                found = self.tools.recorded(run.conn, invocation_id)
                if found and found["actor"] == actor and not (started and found["status"] == "in_flight"):
                    receipt, error = found, None
            return self._record_check(run, step_id, receipt, error)

    @staticmethod
    def _open_check(run, step_id, note, output):
        step = run.step(step_id)
        _step_must(not step or step["verification"] != AWAITING_REVIEW or run.row["control"] != "running", step_id,
                   "awaits review; it is completed by its review")
        view = run.ready(step_id)
        _step_must(not run.unresolved(step_id), step_id, "has an earlier check whose outcome is unknown; its receipt needs "
                   "reconciliation before the step can be checked again, or the step is skipped")
        checked = "verifier" in run.definition(step_id)
        invocation_id = "wf-" + json_digest([run.id, run.op]) if checked else None
        run.add_attempt(step_id, note, output, "verifying" if checked else "declared", {
            "control_generation": run.generation(),
            "arguments": {name: item["value"] for name, item in view["arguments"].items()}}, invocation_id)
        run.activate(step_id, "pending" if checked else "declared")
        run.did("completion_attempted", step_id=step_id, invocation_id=invocation_id)

    @staticmethod
    def _record_check(run, step_id, receipt, error):
        if receipt and receipt["status"] == "in_flight":  # an identical call is at it and will record it
            return run.unanswered()
        attempt = run.attempt()
        details, verdict, block = loads(attempt["details"]), None, None
        if error:
            block, feedback, details["error"] = error["code"], error["message"], error
        elif receipt["status"] != "succeeded":
            block, feedback = _failure(receipt, "verifier")
        else:
            answer = receipt["output"] if isinstance(receipt["output"], dict) else {}
            verdict, feedback = answer.get("passed"), answer.get("feedback")
            if type(verdict) is not bool or not isinstance(feedback, str):
                verdict, block = None, "invalid_verdict"
                feedback = "verifier must return {passed: bool, feedback: string}"
        details.update(verdict=verdict, receipt=receipt, verifier_block_reason=block)
        if run.unresolved(step_id):
            details["unresolved"] = True
        control, skipped = run.row["control"], run.step(step_id)["state"] == "skipped"
        if control != "running" or run.generation() != details["control_generation"]:
            block, details["control_state"] = "control_changed", control
        elif skipped:
            block = "step_skipped"
        status = "blocked" if block else "verified" if verdict else "failed"
        run.sql("UPDATE run_attempts SET status = :status, feedback = :feedback, block_reason = :block, details = :details, "
                "updated_at = :now WHERE attempt_id = :id", status=status, feedback=feedback, block=block,
                details=dumps(details), id=attempt["attempt_id"])
        if status == "verified":
            run.complete(step_id, attempt["note"], loads(attempt["output"]), "verified")
        else:
            if not skipped:
                run.set_step(step_id, "verification = :status", status=status)
            run.did("verification_" + status, step_id=step_id, feedback=feedback, block_reason=block)
        return run.answer(blocked=block)


def _failure(receipt, what):
    return (receipt["failure_code"] or receipt["status"],
            (receipt["diagnostics"] or {}).get("message") or f"{what} receipt is {receipt['status']}")
