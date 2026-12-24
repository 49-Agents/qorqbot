"""Explicit, persistent workflow progress; no scheduler, inference or provider calls.

Each run freezes its definition and referenced instruction bodies. SQLite write
transactions serialize progress; verifier execution takes place outside them.
The host remains responsible for authorization and human confirmation.

A plan run has no catalog entry: the host hands over an ordered list of step
instructions (``start_plan``). Its steps run one after another and a step may be
added while it runs (``add_step``). A step of any run may be skipped with a
recorded reason (``skip_step``); a skipped step counts as finished for the order
of the steps and for the end of the run. A plan step may carry host-defined
metadata, which is stored and returned but never read here. A step of any run may
be handed in for review (``submit_step``) and then confirmed or sent back
(``review_step``).

One step model serves saved workflows and plans: a step may carry ``check``,
``notify``, ``context`` and ``hooks`` besides its text. The engine freezes what they
name when the run starts and returns them in the run view; the host acts on them.
It records what it is told about a step (``record_step_data``), runs a package
tool for a step's context or hook (``run_step_tool``) and records the run's
result (``set_output``).
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .catalog import Selection, load_catalog
from .changes import normalize_actor
from .core import LayerContext
from .errors import (AgenticError, InvalidRequestError, NotFoundError,
                     OperationConflictError, StateConflictError, UnavailableError,
                     ValidationFailedError, VerificationBlockedError)
from .files import DiskSource
from .schemas import STEP_FIELD_SCHEMAS, TEXT_REF_KINDS, schema_issues, validate_instance
from .steps import TOOL, ancestors, frozen_ref_uses, step_issues, tool_check, workflow_ref_uses
from .tools import Tools
from .util import check_operation_id, dumps, is_ref, json_digest, loads, new_id, sha256_hex

RUN_STATES = {"waiting_arguments", "running", "paused", "completed", "cancelled"}
# A step that needs no more work: done, or skipped with a recorded reason.
FINISHED_STEP_STATES = ("completed", "skipped")
# The ``workflow_ref`` of a plan run. It has no slash, so it can never name a catalog entry.
PLAN_REF = "task-plan"
PLAN_STEP_LIMIT = 50
PLAN_TEXT_LIMIT = 4000
# The longest serialized metadata object a plan step may carry.
PLAN_META_LIMIT = 2000
# ``run_steps.verification`` of a plan step whose submitted work waits for its reviewer.
AWAITING_REVIEW = "awaiting_review"
# What a host may record against a step, how much of it, and the runs that take it.
STEP_DATA_KINDS = ("context", "hook")
STEP_DATA_LIMIT = 64000
STEP_DATA_RUN_STATES = ("running", "completed")
# The longest summary that goes with a run's output.
OUTPUT_SUMMARY_LIMIT = 4000


class Workflows:
    def __init__(self, ctx: LayerContext, tools: Tools):
        self.ctx = ctx
        self.tools = tools

    def _snapshot(self, ref, selection):
        if not is_ref(ref):
            raise InvalidRequestError("ref must be package-id/entry-id")
        with self.ctx.store.lock(exclusive=False):
            self.ctx.require_no_recovery()
            catalog = load_catalog(DiskSource(self.ctx.tree))
            entry = catalog.get(ref)
            if entry is None:
                raise NotFoundError(f"no valid workflow entry {ref!r}", details={"ref": ref})
            if entry.kind != "workflow":
                raise InvalidRequestError(f"{ref} is not a workflow")
            available, diagnostics = catalog.availability(entry, selection)
            if not available:
                raise UnavailableError(f"workflow {ref} is unavailable", details={"diagnostics": diagnostics})
            definition = loads(dumps(entry.definition))
            self._freeze(catalog, selection, definition)
            return entry.revision, definition

    def _locate_text(self, catalog, ref, selection):
        """The catalog entry a text reference names, which must exist, be a text kind and be available."""
        entry = catalog.get(ref)
        if entry is None:
            raise NotFoundError(f"no valid catalog entry {ref!r}", details={"ref": ref})
        if entry.kind not in TEXT_REF_KINDS:
            raise InvalidRequestError(f"{ref} is a {entry.kind}, not a text entry", details={"ref": ref})
        available, diagnostics = catalog.availability(entry, selection)
        if not available:
            raise UnavailableError(f"{ref} is unavailable: {'; '.join(diagnostics)}",
                                   details={"ref": ref, "diagnostics": diagnostics})
        return entry

    def _read_text(self, catalog, entry):
        data = catalog.source.read(entry.root_path)
        if data is None or sha256_hex(data) != entry.revision:
            raise StateConflictError("instruction changed while taking workflow snapshot")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidRequestError(f"{entry.ref} is not text", details={"ref": entry.ref}) from exc

    def _freeze(self, catalog, selection, snapshot):
        """Freeze, in ``snapshot``, what its steps and its run name.

        A step's instruction text and tool check are frozen on the step itself. The texts its context, hooks and run
        refer to are frozen under ``texts`` with their revisions, and the tools its context and hooks call are pinned
        under ``tools`` with their definition and code revisions. A tool check is kept in both of its spellings
        (``verifier`` and ``check``), so a step reads the same whichever way it was written.
        """
        texts, tools = snapshot.setdefault("texts", {}), snapshot.setdefault("tools", {})
        for step in snapshot["steps"]:
            if "instruction_ref" in step:
                step["instructions"] = self._read_text(catalog, catalog.get(step["instruction_ref"]))
                step["instruction_revision"] = catalog.get(step["instruction_ref"]).revision
            tool = tool_check(step)
            if tool is not None:
                pinned = self.tools.locate(catalog, tool, selection)
                step["verifier"] = tool
                step["check"] = {"kind": "tool", "tool": tool}
                step["verifier_revision"] = pinned.revision
                step["verifier_code_revision"] = pinned.code_revision
        for ref, expected, _ in frozen_ref_uses(snapshot):
            if expected == TOOL:
                if ref not in tools:
                    pinned = self.tools.locate(catalog, ref, selection)
                    tools[ref] = {"revision": pinned.revision, "code_revision": pinned.code_revision}
            elif ref not in texts:
                entry = self._locate_text(catalog, ref, selection)
                texts[ref] = {"revision": entry.revision, "text": self._read_text(catalog, entry)}
        for key in ("texts", "tools"):
            if not snapshot[key]:
                del snapshot[key]

    @staticmethod
    def _run(conn, run_id):
        check_operation_id(run_id, "run_id")
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"no workflow run {run_id!r}")
        return row

    @staticmethod
    def _step(snapshot, step_id):
        for step in snapshot["steps"]:
            if step["id"] == step_id:
                return step
        raise NotFoundError(f"no step {step_id!r}")

    def _event(self, conn, run_id, kind, actor, payload):
        ordinal = conn.execute("SELECT COALESCE(MAX(ordinal), 0) + 1 FROM run_events WHERE run_id = ?",
                               (run_id,)).fetchone()[0]
        conn.execute("INSERT INTO run_events VALUES (?, ?, ?, ?, ?, ?)",
                     (run_id, ordinal, self.ctx.now(), kind, dumps(actor), dumps(payload)))
        conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (self.ctx.now(), run_id))

    @staticmethod
    def _fingerprint(kind, actor, **kwargs):
        try:
            return json_digest({"operation": kind, "actor": actor, **kwargs})
        except (TypeError, ValueError) as exc:
            raise InvalidRequestError(f"request must contain JSON values: {exc}") from exc

    @staticmethod
    def _op(conn, scope, operation_id, fingerprint):
        check_operation_id(operation_id)
        row = conn.execute("SELECT * FROM workflow_ops WHERE scope = ? AND operation_id = ?",
                           (scope, operation_id)).fetchone()
        if row is not None and row["fingerprint"] != fingerprint:
            raise OperationConflictError("operation ID was already used for a different request",
                                         details={"operation_id": operation_id})
        return row

    def _reserve(self, conn, scope, operation_id, fingerprint):
        conn.execute("INSERT INTO workflow_ops(scope, operation_id, fingerprint, created_at) VALUES (?, ?, ?, ?)",
                     (scope, operation_id, fingerprint, self.ctx.now()))

    def _result(self, conn, run_id, scope, operation_id):
        result = {"run": self._view(conn, run_id), "operation_id": operation_id}
        conn.execute("UPDATE workflow_ops SET result = ? WHERE scope = ? AND operation_id = ?",
                     (dumps(result), scope, operation_id))
        return result

    def _view(self, conn, run_id):
        row = self._run(conn, run_id)
        snapshot = loads(row["snapshot"])
        arguments = {}
        for argument in conn.execute("SELECT * FROM run_arguments WHERE run_id = ?", (run_id,)):
            arguments[argument["name"]] = {
                "value": loads(argument["value"]), "source": argument["source"], "note": argument["note"],
                "confirmed": bool(argument["confirmed"]), "locked": bool(argument["locked"]),
                "supplied_by": loads(argument["supplied_by"]), "at": argument["at"]}
        values = {name: item["value"] for name, item in arguments.items()}
        states = {step["step_id"]: dict(step) for step in
                  conn.execute("SELECT * FROM run_steps WHERE run_id = ?", (run_id,))}
        events = [{"ordinal": event["ordinal"], "at": event["at"], "type": event["type"],
                   "actor": loads(event["actor"]), "payload": loads(event["payload"])}
                  for event in conn.execute("SELECT * FROM run_events WHERE run_id = ? ORDER BY ordinal", (run_id,))]
        records: dict[str, list] = {}
        for event in events:
            if event["type"] == "step_data":
                payload = event["payload"]
                records.setdefault(payload["step_id"], []).append(
                    {"kind": payload["kind"], "data": payload["data"], "at": event["at"], "actor": event["actor"]})
        texts = snapshot.get("texts", {})
        # ask_before_start always gates the whole run, even if its field names a step.
        missing_global = [arg for arg in snapshot.get("arguments", []) if arg["name"] not in arguments
                          and ("step" not in arg or arg["acquisition"] == "ask_before_start")]
        requests = []
        for arg in snapshot.get("arguments", []):
            if arg["name"] in arguments:
                continue
            if "step" in arg and arg["acquisition"] != "ask_before_start":
                step = self._step(snapshot, arg["step"])
                if not all(states[dep]["state"] in FINISHED_STEP_STATES for dep in step.get("depends_on", [])):
                    continue
                if missing_global:
                    continue
            request = {"name": arg["name"], "schema": arg["schema"], "prompt": arg["prompt"],
                       "acquisition": arg["acquisition"], "step": arg.get("step")}
            if "default" in arg:
                request["proposed_default"] = arg["default"]
            requests.append(request)
        steps, ready = [], []
        for definition in snapshot["steps"]:
            step = states[definition["id"]]
            step["id"] = step.pop("step_id")
            step.pop("run_id")
            for field in ("started_by", "completed_by", "output"):
                step[field] = loads(step[field])
            step["instructions"] = definition["instructions"]
            for field in ("instruction_ref", "instruction_revision", "verifier", "verifier_revision",
                          "verifier_code_revision"):
                if field in definition:
                    step[field] = definition[field]
            step["depends_on"] = definition.get("depends_on", [])
            if definition.get("added"):
                step["added"] = True
            if snapshot.get("plan") is True and "meta" in definition:
                step["meta"] = definition["meta"]
            # A run started before steps could say ``check`` has only its ``verifier``, which is a tool check.
            step["check"] = definition.get("check") or (
                {"kind": "tool", "tool": definition["verifier"]} if "verifier" in definition else None)
            step["notify"] = definition.get("notify")
            step["context"] = definition.get("context", [])
            step["hooks"] = {event: [{**action, "text": texts[action["text_ref"]]["text"]} if "text_ref" in action
                                  else dict(action) for action in actions]
                          for event, actions in (definition.get("hooks") or {}).items()}
            step["data"] = records.get(step["id"], [])
            step["attempts"] = []
            for attempt in conn.execute("SELECT * FROM run_attempts WHERE run_id = ? AND step_id = ? ORDER BY attempt_id",
                                        (run_id, step["id"])):
                item = dict(attempt)
                for field in ("actor", "output", "details"):
                    item[field] = loads(item[field])
                step["attempts"].append(item)
            dependencies_ready = all(states[dep]["state"] in FINISHED_STEP_STATES
                                     for dep in definition.get("depends_on", []))
            missing_local = any(arg["name"] not in arguments and arg.get("step") == step["id"]
                                for arg in snapshot.get("arguments", []))
            step["ready"] = (row["control"] == "running" and step["state"] not in FINISHED_STEP_STATES
                             and not missing_global and not missing_local and dependencies_ready
                             and step["verification"] != AWAITING_REVIEW
                             and not any(a["status"] == "verifying" for a in step["attempts"]))
            if step["ready"]:
                ready.append({"step_id": step["id"], "instructions": step["instructions"], "arguments": values})
            steps.append(step)
        # Another step's output is read once every step's fields are decoded: a step may come before what it follows.
        by_id = {step["id"]: step for step in steps}
        for item in ready:
            item["context"] = self._context(snapshot, by_id[item["step_id"]], by_id)
        state = row["control"]
        if state == "running" and missing_global:
            state = "waiting_arguments"
        block = snapshot.get("run") or {}
        added = {"add": block["add"]} if "add" in block else (
            {"add": texts[block["add_ref"]]["text"], "add_ref": block["add_ref"]} if "add_ref" in block else {})
        recorded = next((event for event in reversed(events) if event["type"] == "output_recorded"), None)
        return {"run_id": row["run_id"], "workflow_ref": row["workflow_ref"],
                "workflow_revision": row["workflow_revision"], "state": state, "actor": loads(row["actor"]),
                "selection": loads(row["selection"]),
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "completed_at": row["completed_at"], "cancelled_at": row["cancelled_at"],
                "run": {"session": block.get("session", "current"), **added},
                "output_schema": snapshot["output"]["schema"] if "output" in snapshot else None,
                "output_description": snapshot.get("output", {}).get("description"),
                "output": recorded["payload"]["output"] if recorded else None,
                "output_summary": recorded["payload"]["summary"] if recorded else "",
                "arguments": arguments, "steps": steps, "ready_steps": ready,
                "argument_requests": requests if state not in {"completed", "cancelled"} else [],
                "events": events}

    @staticmethod
    def _context(snapshot, step, by_id):
        """A ready step's context as it stands: the frozen text, the finished step's note and output, the tool's record."""
        items = []
        for index, item in enumerate(step["context"]):
            if "ref" in item:
                items.append({"source": "ref", "ref": item["ref"], "text": snapshot["texts"][item["ref"]]["text"]})
            elif "from_step" in item:
                source = by_id[item["from_step"]]
                items.append({"source": "step", "step_id": item["from_step"], "note": source["completion_note"],
                              "output": source["output"]})
            else:
                latest = next((record["data"] for record in reversed(step["data"])
                               if record["kind"] == "context" and record["data"].get("index") == index), None)
                entry = {"source": "tool", "tool": item["tool"], "state": "pending"}
                if latest is not None and "error" in latest:
                    entry.update(state="failed", error=latest["error"])
                elif latest is not None:
                    entry.update(state="recorded", value=latest.get("value"))
                items.append(entry)
        return items

    def get(self, run_id):
        with self.ctx.store.reader() as conn:
            conn.execute("BEGIN")
            return {"run": self._view(conn, run_id)}

    def list(self, state=None, limit=100, offset=0, *, actor=None):
        """List run histories, optionally restricted to their creator before pagination.

        With no actor this preserves the standalone API's unrestricted behavior.
        Hosts derive the optional actor from their authenticated identity.
        """
        if state is not None and (not isinstance(state, str) or state not in RUN_STATES):
            raise InvalidRequestError("unknown workflow state")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise InvalidRequestError("limit must be an integer between 1 and 1000")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise InvalidRequestError("offset must be a nonnegative integer")
        creator = normalize_actor(actor) if actor is not None else None
        with self.ctx.store.reader() as conn:
            conn.execute("BEGIN")
            query = "SELECT run_id FROM runs"
            parameters = ()
            if creator is not None:
                query += " WHERE actor = ?"
                parameters = (dumps(creator),)
            runs = [self._view(conn, row["run_id"]) for row in conn.execute(
                query + " ORDER BY created_at, run_id", parameters)]
            if state is not None:
                runs = [run for run in runs if run["state"] == state]
            return {"runs": runs[offset:offset + limit], "total": len(runs)}

    @staticmethod
    def _argument_records(snapshot, arguments, actor, defaults=False):
        if arguments is None and defaults:
            arguments = {}
        if not isinstance(arguments, dict):
            raise InvalidRequestError("arguments must map names to value/source records")
        definitions = {arg["name"]: arg for arg in snapshot.get("arguments", [])}
        unknown = set(arguments) - set(definitions)
        if unknown:
            raise InvalidRequestError(f"unknown argument names: {sorted(unknown)}")
        records = {}
        for name, arg in definitions.items():
            if name in arguments:
                record = arguments[name]
                if (not isinstance(record, dict) or not {"value", "source"} <= set(record)
                        or set(record) - {"value", "source", "note", "confirmed"}):
                    raise InvalidRequestError(f"argument {name!r} needs value/source and optional note/confirmed")
                record = dict(record)
                if not isinstance(record["source"], str) or not record["source"].strip():
                    raise InvalidRequestError(f"argument {name!r} source must be a nonempty string")
                if "note" in record and not isinstance(record["note"], str):
                    raise InvalidRequestError(f"argument {name!r} note must be a string")
                if "confirmed" in record and not isinstance(record["confirmed"], bool):
                    raise InvalidRequestError(f"argument {name!r} confirmed must be a boolean")
                if arg["acquisition"] == "confirm_default" and record.get("confirmed") is not True:
                    raise ValidationFailedError(f"argument {name!r} requires explicit confirmation")
                if arg["acquisition"] == "derive" and not record.get("note", "").strip():
                    raise ValidationFailedError(f"argument {name!r} requires a derivation note")
                record["supplied_by"] = actor
            elif defaults and arg["acquisition"] == "default":
                record = {"value": arg["default"], "source": "default", "supplied_by": None}
            else:
                continue
            try:
                dumps(record["value"])
            except (TypeError, ValueError) as exc:
                raise InvalidRequestError(f"argument {name!r} is not a JSON value") from exc
            issues = validate_instance(record["value"], arg["schema"])
            if issues:
                raise ValidationFailedError(f"argument {name!r} violates its schema", details={"issues": issues})
            record.setdefault("confirmed", False)
            record.setdefault("note", None)
            records[name] = record
        return records

    def start(self, ref, actor, arguments=None, selection=None, operation_id=None):
        actor = normalize_actor(actor)
        chosen = Selection.from_value(selection)
        operation_id = new_id("op") if operation_id is None else operation_id
        fingerprint = self._fingerprint("start", actor, ref=ref, arguments=arguments,
                                        selection=chosen.to_dict())
        with self.ctx.store.reader() as conn:
            existing = self._op(conn, "start", operation_id, fingerprint)
            if existing is not None:
                return loads(existing["result"])
        revision, snapshot = self._snapshot(ref, chosen)
        records = self._argument_records(snapshot, arguments, actor, defaults=True)
        run_id, now = new_id("run"), self.ctx.now()
        self.ctx.require_no_check_mutation()
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            existing = self._op(conn, "start", operation_id, fingerprint)
            if existing is not None:
                return loads(existing["result"])
            self._reserve(conn, "start", operation_id, fingerprint)
            conn.execute("INSERT INTO runs(run_id, workflow_ref, workflow_revision, created_at, updated_at, actor, "
                         "control, selection, snapshot) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?)",
                         (run_id, ref, revision, now, now, dumps(actor), dumps(chosen.to_dict()), dumps(snapshot)))
            for step in snapshot["steps"]:
                conn.execute("INSERT INTO run_steps(run_id, step_id, state, verification) VALUES (?, ?, 'pending', 'none')",
                             (run_id, step["id"]))
            self._write_arguments(conn, run_id, records)
            self._event(conn, run_id, "started", actor, {"operation_id": operation_id, "arguments": records})
            return self._result(conn, run_id, "start", operation_id)

    # -- plan runs ---------------------------------------------------------------

    @staticmethod
    def _plan_text(value, field):
        if not isinstance(value, str) or not value.strip() or len(value) > PLAN_TEXT_LIMIT:
            raise InvalidRequestError(f"{field} must be text of 1-{PLAN_TEXT_LIMIT} characters", details={"field": field})
        return value.strip()

    @staticmethod
    def _plan_meta(value):
        """A step's metadata as stored, or ``None`` for none. It is the host's own; only its shape and size are checked."""
        if value is None:
            return None
        if not isinstance(value, dict):
            raise InvalidRequestError("meta must be an object", details={"field": "meta"})
        try:
            text = dumps(value)
        except (TypeError, ValueError) as exc:
            raise InvalidRequestError(f"meta must contain JSON values: {exc}", details={"field": "meta"}) from exc
        if len(text) > PLAN_META_LIMIT:
            raise InvalidRequestError(f"meta must serialize to at most {PLAN_META_LIMIT} characters",
                                      details={"field": "meta"})
        return loads(text) or None

    @staticmethod
    def _plan_fields(item):
        """The step fields (``check``, ``notify``, ``context``, ``hooks``) among ``item``'s keys, checked as a workflow step's."""
        fields = {name: item[name] for name in STEP_FIELD_SCHEMAS if name in item}
        problems = schema_issues(fields, {"type": "object", "properties": STEP_FIELD_SCHEMAS})
        if problems:
            raise InvalidRequestError(f"a step's fields are not valid: {problems[0]}",
                                      details={"field": "steps", "issues": problems})
        return fields

    def _plan_item(self, item):
        """One entry of ``start_plan``: the instruction text alone, or an object with the text, ``meta`` and step fields."""
        if isinstance(item, dict):
            if "instructions" not in item or set(item) - {"instructions", "meta", *STEP_FIELD_SCHEMAS}:
                raise InvalidRequestError("a step is text or {instructions, meta, check, notify, context, hooks}",
                                          details={"field": "steps"})
            return self._plan_text(item["instructions"], "steps"), self._plan_meta(item.get("meta")), self._plan_fields(item)
        return self._plan_text(item, "steps"), None, {}

    def _pin_plan(self, snapshot, selection):
        """Freeze what a plan's steps refer to. A plan may name only entries it can use; anything else is invalid."""
        if not workflow_ref_uses(snapshot):
            return
        with self.ctx.store.lock(exclusive=False):
            self.ctx.require_no_recovery()
            catalog = load_catalog(DiskSource(self.ctx.tree))
            try:
                self._freeze(catalog, selection, snapshot)
            except (NotFoundError, UnavailableError) as exc:
                raise InvalidRequestError(exc.message, details=exc.details) from exc

    def plan_template(self, ref, selection=None):
        """A saved workflow as an ordered list of step instructions, for a host that hands it over as a plan.

        Only a workflow that a plan can carry qualifies: it takes no arguments, no step has a verifier, and every
        step's instructions fit a plan step. The steps come in an order that respects their dependencies, keeping the
        authored order wherever it allows. Nothing is started and nothing is written.
        """
        revision, definition = self._snapshot(ref, Selection.from_value(selection))
        if definition.get("arguments"):
            raise InvalidRequestError(f"{ref} takes arguments, which a plan cannot carry", details={"ref": ref})
        pending, done, texts = list(definition["steps"]), set(), []
        while pending:
            step = next((item for item in pending if set(item.get("depends_on", ())) <= done), None)
            if step is None:
                raise InvalidRequestError(f"the steps of {ref} cannot be put in order", details={"ref": ref})
            if "verifier" in step:
                raise InvalidRequestError(f"step {step['id']} of {ref} has a verifier, which a plan cannot run",
                                          details={"ref": ref, "step_id": step["id"]})
            pending.remove(step)
            done.add(step["id"])
            texts.append(self._plan_text(step.get("instructions"), f"step {step['id']} of {ref}"))
        if len(texts) > PLAN_STEP_LIMIT:
            raise InvalidRequestError(f"{ref} has more than {PLAN_STEP_LIMIT} steps", details={"ref": ref})
        return {"ref": ref, "revision": revision, "steps": texts}

    def _plan_parts(self, steps):
        """What a list of plan step items says, checked: their texts, their metadata, their fields and the steps as a
        plan run stores them (ids ``s1``, ``s2``, ..., each depending on the one before)."""
        items = [self._plan_item(item) for item in steps]
        texts, metas, fields = [item[0] for item in items], [item[1] for item in items], [item[2] for item in items]
        for number, declared in enumerate(fields, 1):
            problems = step_issues(f"s{number}", declared, {f"s{before}" for before in range(1, number)})
            if problems:
                raise InvalidRequestError(problems[0], details={"field": "steps"})
        definition = [
            {"id": f"s{number}", "instructions": text, **({"depends_on": [f"s{number - 1}"]} if number > 1 else {}),
             **({"meta": meta} if meta else {}), **declared}
            for number, (text, meta, declared) in enumerate(items, 1)]
        return texts, metas, fields, definition

    def check_plan(self, steps, selection=None):
        """Check a list of plan step items as ``start_plan`` would, and start nothing.

        The items are validated and the entries they name are looked up in the catalog under ``selection``, with the
        same rules and the same refusals as ``start_plan``: an item that is not valid, or a reference that is missing,
        of the wrong kind or outside the selection, is an ``invalid_request``. Nothing is written or frozen. A host
        uses it to refuse a plan when it is written, rather than when its first step is worked.
        """
        if not isinstance(steps, list) or not 1 <= len(steps) <= PLAN_STEP_LIMIT:
            raise InvalidRequestError(f"a plan holds 1-{PLAN_STEP_LIMIT} steps", details={"field": "steps"})
        chosen = Selection.from_value(selection)
        self._pin_plan({"plan": True, "steps": self._plan_parts(steps)[3]}, chosen)

    def start_plan(self, steps, actor, origin, operation_id, selection=None):
        """Start a run from an ordered list of step instructions; each step waits for the one before it.

        A step is its instruction text, or ``{"instructions": text, "meta": object}`` to carry host-defined metadata.
        It may also carry ``check``, ``notify``, ``context`` and ``hooks``, written as in a saved workflow; the entries
        they name are looked up in the catalog under ``selection`` and frozen, and a plan that names an entry it cannot
        use is an invalid request. ``origin`` names what the plan belongs to (the host's record) and is only stored.
        The operation ID is the host's key for the run: a repeated call with the same steps returns the same run.
        """
        actor = normalize_actor(actor)
        check_operation_id(operation_id)
        if not isinstance(origin, str) or not 1 <= len(origin) <= 500:
            raise InvalidRequestError("origin must be a string of 1-500 characters", details={"field": "origin"})
        if not isinstance(steps, list) or not 1 <= len(steps) <= PLAN_STEP_LIMIT:
            raise InvalidRequestError(f"a plan holds 1-{PLAN_STEP_LIMIT} steps", details={"field": "steps"})
        chosen = Selection.from_value(selection)
        texts, metas, fields, steps_definition = self._plan_parts(steps)
        definition = {"plan": True, "origin": origin, "steps": steps_definition}
        # A plan of text and metadata alone keeps the fingerprint and revision it had before steps had fields.
        fingerprint = self._fingerprint("start_plan", actor, origin=origin, steps=texts,
                                        **({"meta": metas} if any(metas) else {}),
                                        **({"step_fields": fields} if any(fields) else {}),
                                        **({"selection": chosen.to_dict()} if selection is not None else {}))
        with self.ctx.store.reader() as conn:
            existing = self._op(conn, "start", operation_id, fingerprint)
            if existing is not None:
                return loads(existing["result"])
        self._pin_plan(definition, chosen)
        run_id, now = new_id("run"), self.ctx.now()
        self.ctx.require_no_check_mutation()
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            existing = self._op(conn, "start", operation_id, fingerprint)
            if existing is not None:
                return loads(existing["result"])
            self._reserve(conn, "start", operation_id, fingerprint)
            conn.execute("INSERT INTO runs(run_id, workflow_ref, workflow_revision, created_at, updated_at, actor, "
                         "control, selection, snapshot) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?)",
                         (run_id, PLAN_REF, json_digest(definition), now, now, dumps(actor),
                          dumps(chosen.to_dict()), dumps(definition)))
            for step in definition["steps"]:
                conn.execute("INSERT INTO run_steps(run_id, step_id, state, verification) VALUES (?, ?, 'pending', 'none')",
                             (run_id, step["id"]))
            self._event(conn, run_id, "started", actor, {"operation_id": operation_id, "origin": origin})
            return self._result(conn, run_id, "start", operation_id)

    def plan_run(self, operation_id):
        """The current state of the plan run started under this operation ID, or ``None`` before it was started."""
        check_operation_id(operation_id)
        with self.ctx.store.reader() as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT result FROM workflow_ops WHERE scope = 'start' AND operation_id = ?",
                               (operation_id,)).fetchone()
            if row is None or row["result"] is None:
                return None
            return {"run": self._view(conn, loads(row["result"])["run"]["run_id"])}

    @staticmethod
    def _plan_snapshot(run):
        snapshot = loads(run["snapshot"])
        if snapshot.get("plan") is not True:
            raise StateConflictError("only a plan run takes added steps")
        return snapshot

    def add_step(self, run_id, instructions, actor, operation_id, after=None, meta=None, *, check=None, notify=None,
                 context=None, hooks=None, selection=None):
        """Add one step to a running plan, right after ``after`` (default: after the last step).

        The step that followed ``after`` now follows the new one, so it must not have started yet. ``meta`` is the
        step's host-defined metadata, and ``check``, ``notify``, ``context`` and ``hooks`` its fields, as in
        ``start_plan``. What they name is looked up in the catalog under ``selection``, or under the run's own
        selection when none is given; ``context`` may take a step the new one comes after.
        """
        actor = normalize_actor(actor)
        text = self._plan_text(instructions, "instructions")
        if after is not None and not isinstance(after, str):
            raise InvalidRequestError("after must name a step", details={"field": "after"})
        meta = self._plan_meta(meta)
        given = {"check": check, "notify": notify, "context": context, "hooks": hooks}
        fields = self._plan_fields({name: value for name, value in given.items() if value is not None})
        chosen = Selection.from_value(selection) if selection is not None else None
        fingerprint = self._fingerprint("add_step", actor, run_id=run_id, instructions=text, after=after,
                                        **({"meta": meta} if meta else {}), **({"step_fields": fields} if fields else {}),
                                        **({"selection": chosen.to_dict()} if chosen is not None else {}))
        body = {**({"meta": meta} if meta else {}), **fields}
        pins = {"steps": [body]}
        if workflow_ref_uses(pins):
            with self.ctx.store.reader() as conn:
                conn.execute("BEGIN")
                run = self._run(conn, run_id)
                existing = self._op(conn, run_id, operation_id, fingerprint)
            if existing is not None:
                return loads(existing["result"])
            self._pin_plan(pins, chosen if chosen is not None else Selection.from_value(loads(run["selection"])))
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id)
            run = self._run(conn, run_id)
            op = self._op(conn, run_id, operation_id, fingerprint)
            if op is not None:
                return loads(op["result"])
            self._progress_allowed(run)
            snapshot = self._plan_snapshot(run)
            steps = snapshot["steps"]
            if len(steps) >= PLAN_STEP_LIMIT:
                raise StateConflictError(f"a plan holds at most {PLAN_STEP_LIMIT} steps")
            ids = [step["id"] for step in steps]
            anchor = ids[-1] if after is None else after
            if anchor not in ids:
                raise NotFoundError(f"no step {anchor!r}")
            index = ids.index(anchor)
            follower = steps[index + 1] if index + 1 < len(steps) else None
            if follower is not None:
                state = conn.execute("SELECT state FROM run_steps WHERE run_id = ? AND step_id = ?",
                                     (run_id, follower["id"])).fetchone()["state"]
                if state != "pending":
                    raise StateConflictError("a step can only be added before work that has not started",
                                             details={"step_id": follower["id"]})
            # Step IDs are never reused: the next number is one more than every step the run has ever held.
            new = {"id": f"s{len(steps) + 1}", "instructions": text, "depends_on": [anchor], "added": True, **body}
            graph = {step["id"]: list(step.get("depends_on", [])) for step in steps}
            problems = step_issues(new["id"], fields, {anchor} | ancestors(graph, anchor))
            if problems:
                raise InvalidRequestError(problems[0], details={"field": "context"})
            if follower is not None:
                follower["depends_on"] = [new["id"]]
            steps.insert(index + 1, new)
            for key in ("texts", "tools"):
                for ref, frozen in pins.get(key, {}).items():
                    snapshot.setdefault(key, {}).setdefault(ref, frozen)
            self._reserve(conn, run_id, operation_id, fingerprint)
            conn.execute("UPDATE runs SET snapshot = ? WHERE run_id = ?", (dumps(snapshot), run_id))
            conn.execute("INSERT INTO run_steps(run_id, step_id, state, verification) VALUES (?, ?, 'pending', 'none')",
                         (run_id, new["id"]))
            self._event(conn, run_id, "step_added", actor,
                        {"operation_id": operation_id, "step_id": new["id"], "after": anchor})
            return self._result(conn, run_id, run_id, operation_id)

    def skip_step(self, run_id, step_id, actor, operation_id, reason):
        """Close one unfinished step of a running run without doing it; the reason and who decided are recorded.

        A skip is refused while the step's check tool runs, as long as nobody has settled its receipt and the process that
        started it is alive or nobody can tell whether it is. Once that process is gone, the skip is accepted and says
        that the tool may have run. After a hard stop of Qorqut the tool itself may still be running, with no time limit,
        so look at its work before you go on.

        A refused skip changes nothing, and the same request may be repeated once the check has ended. A check that was cut
        short is closed with the skip: its attempt is ``blocked`` with the reason ``step_skipped``, or ``control_changed``
        when the run was paused since. It keeps what its receipt says and never starts the tool afterwards.
        """
        actor = normalize_actor(actor)
        text = self._plan_text(reason, "reason")
        fingerprint = self._fingerprint("skip_step", actor, run_id=run_id, step_id=step_id, reason=text)
        with self.ctx.store.reader() as conn:
            checks = [row[0] for row in conn.execute("SELECT invocation_id FROM run_attempts WHERE run_id = ? AND step_id = ? "
                                                     "AND status = 'verifying'", (run_id, step_id))]
        for invocation_id in checks:
            try:
                # Reading a receipt settles it when its process is known to be gone. Else it stays ``in_flight``.
                self.tools.receipt(invocation_id)
            except NotFoundError:
                pass
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id)
            run = self._run(conn, run_id)
            op = self._op(conn, run_id, operation_id, fingerprint)
            if op is not None:
                return loads(op["result"])
            self._progress_allowed(run)
            self._step(loads(run["snapshot"]), step_id)
            state, verification = conn.execute("SELECT state, verification FROM run_steps WHERE run_id = ? AND step_id = ?",
                                               (run_id, step_id)).fetchone()
            if state in FINISHED_STEP_STATES:
                raise StateConflictError(f"step {step_id!r} is already {state}", details={"step_id": step_id})
            # An attempt stays ``verifying`` until its outcome is recorded. Without a receipt its tool has not started, and
            # ``_admit`` keeps it from starting once this transaction has committed.
            attempt = conn.execute("SELECT * FROM run_attempts WHERE run_id = ? AND step_id = ? AND status = 'verifying'",
                                   (run_id, step_id)).fetchone()
            receipt = attempt and self.tools.recorded(conn, attempt["invocation_id"])
            if receipt is not None and receipt["status"] == "in_flight":
                raise StateConflictError(f"step {step_id!r} is being verified; it can be skipped once its check has ended",
                                         details={"step_id": step_id})
            self._reserve(conn, run_id, operation_id, fingerprint)
            now = self.ctx.now()
            # Work that waited for review is withdrawn with the step; nothing is left to review.
            conn.execute("UPDATE run_attempts SET status = 'withdrawn', updated_at = ? "
                         "WHERE run_id = ? AND step_id = ? AND status = 'submitted'", (now, run_id, step_id))
            conn.execute("UPDATE run_steps SET state = 'skipped', completed_at = ?, completed_by = ?, completion_note = ?, "
                         "verification = ? WHERE run_id = ? AND step_id = ?",
                         (now, dumps(actor), text, "none" if verification == AWAITING_REVIEW else
                          "blocked" if attempt is not None else verification, run_id, step_id))
            # ``withdrawn`` is recorded only for a step that waited for review, so its submitter can be told; ``unresolved``
            # only when a check of the step may have run its tool and nobody has established what came of it.
            self._event(conn, run_id, "step_skipped", actor,
                        {"operation_id": operation_id, "step_id": step_id, "reason": text,
                         **({"withdrawn": True} if verification == AWAITING_REVIEW else {}),
                         **({"unresolved": True} if self._unresolved(conn, run_id, step_id) else {})})
            if attempt is not None:
                self._record_verification(conn, run_id, step_id, loads(attempt["actor"]), attempt["operation_id"], receipt,
                                          None if receipt else {"code": "step_skipped", "details": {},
                                                                "message": "the step was skipped before its check ran"})
            self._finish_if_done(conn, run_id, actor, now)
            return self._result(conn, run_id, run_id, operation_id)

    def submit_step(self, run_id, step_id, actor, operation_id, note="", output=None):
        """Hand in one step of a running run for review. The step stays unfinished until ``review_step`` passes it.

        The note and output are kept on an attempt with status ``submitted``; who may submit is the host's decision.
        """
        actor = normalize_actor(actor)
        if not isinstance(note, str):
            raise InvalidRequestError("note must be a string", details={"field": "note"})
        fingerprint = self._fingerprint("submit_step", actor, run_id=run_id, step_id=step_id, note=note, output=output)
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id)
            run = self._run(conn, run_id)
            op = self._op(conn, run_id, operation_id, fingerprint)
            if op is not None:
                return loads(op["result"])
            self._progress_allowed(run)
            self._step(loads(run["snapshot"]), step_id)
            step = conn.execute("SELECT state, verification FROM run_steps WHERE run_id = ? AND step_id = ?",
                                (run_id, step_id)).fetchone()
            if step["state"] in FINISHED_STEP_STATES:
                raise StateConflictError(f"step {step_id!r} is already {step['state']}", details={"step_id": step_id})
            if step["verification"] == AWAITING_REVIEW:
                raise StateConflictError(f"step {step_id!r} already awaits review", details={"step_id": step_id})
            self._ready_step(conn, run_id, step_id)
            self._reserve(conn, run_id, operation_id, fingerprint)
            now = self.ctx.now()
            conn.execute("INSERT INTO run_attempts(run_id, step_id, operation_id, at, updated_at, actor, note, "
                         "output, status, details) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'submitted', ?)",
                         (run_id, step_id, operation_id, now, now, dumps(actor), note, dumps(output), dumps({})))
            conn.execute("UPDATE run_steps SET state = 'active', started_at = COALESCE(started_at, ?), "
                         "started_by = COALESCE(started_by, ?), verification = ? WHERE run_id = ? AND step_id = ?",
                         (now, dumps(actor), AWAITING_REVIEW, run_id, step_id))
            self._event(conn, run_id, "step_submitted", actor, {"operation_id": operation_id, "step_id": step_id})
            return self._result(conn, run_id, run_id, operation_id)

    def review_step(self, run_id, step_id, actor, operation_id, passed, feedback=""):
        """Decide on a submitted step: pass it, which completes it, or send it back with feedback.

        A passed step is completed with the submitted note and output, by the reviewer; the submitter stays on the
        attempt. A step sent back is unfinished and ready again. Who may review is the host's decision.
        """
        actor = normalize_actor(actor)
        if type(passed) is not bool:
            raise InvalidRequestError("passed must be true or false", details={"field": "passed"})
        if not isinstance(feedback, str) or len(feedback) > PLAN_TEXT_LIMIT:
            raise InvalidRequestError(f"feedback must be text of at most {PLAN_TEXT_LIMIT} characters",
                                      details={"field": "feedback"})
        feedback = feedback.strip()
        if not passed and not feedback:
            raise InvalidRequestError("a step is sent back with feedback", details={"field": "feedback"})
        fingerprint = self._fingerprint("review_step", actor, run_id=run_id, step_id=step_id, passed=passed,
                                        feedback=feedback)
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id)
            run = self._run(conn, run_id)
            op = self._op(conn, run_id, operation_id, fingerprint)
            if op is not None:
                return loads(op["result"])
            self._progress_allowed(run)
            self._step(loads(run["snapshot"]), step_id)
            attempt = conn.execute("SELECT * FROM run_attempts WHERE run_id = ? AND step_id = ? AND status = 'submitted' "
                                   "ORDER BY attempt_id DESC LIMIT 1", (run_id, step_id)).fetchone()
            verification = conn.execute("SELECT verification FROM run_steps WHERE run_id = ? AND step_id = ?",
                                        (run_id, step_id)).fetchone()["verification"]
            if verification != AWAITING_REVIEW or attempt is None:
                raise StateConflictError(f"step {step_id!r} does not await review", details={"step_id": step_id})
            self._reserve(conn, run_id, operation_id, fingerprint)
            now = self.ctx.now()
            details = {**(loads(attempt["details"]) or {}), "reviewed_by": actor, "reviewed_at": now,
                       "review_operation_id": operation_id}
            conn.execute("UPDATE run_attempts SET status = ?, feedback = ?, details = ?, updated_at = ? "
                         "WHERE attempt_id = ?",
                         ("approved" if passed else "rejected", feedback or None, dumps(details), now,
                          attempt["attempt_id"]))
            self._event(conn, run_id, "step_reviewed", actor,
                        {"operation_id": operation_id, "step_id": step_id, "passed": passed,
                         "submission_operation_id": attempt["operation_id"]})
            if passed:
                self._complete(conn, run_id, step_id, actor, attempt["note"], loads(attempt["output"]), "reviewed",
                               operation_id)
            else:
                conn.execute("UPDATE run_steps SET verification = 'rejected' WHERE run_id = ? AND step_id = ?",
                             (run_id, step_id))
            return self._result(conn, run_id, run_id, operation_id)

    # -- step data, tools run for a step, and the run's output -----------------------

    @staticmethod
    def _data_allowed(run):
        if run["control"] not in STEP_DATA_RUN_STATES:
            raise StateConflictError(f"run is {run['control']}; nothing is recorded for its steps")

    def record_step_data(self, run_id, step_id, actor, operation_id, kind, data):
        """Record what the host did or learned for a step: its ``context`` or one of its ``hook`` actions.

        ``data`` is a JSON object of at most 64,000 serialized characters. It is appended as the event ``step_data``
        and returned with the step, in order. Any step may take data, finished or not, while the run is running or
        completed. The step's own state never changes.
        """
        actor = normalize_actor(actor)
        if kind not in STEP_DATA_KINDS:
            raise InvalidRequestError(f"kind must be one of {list(STEP_DATA_KINDS)}", details={"field": "kind"})
        if not isinstance(data, dict):
            raise InvalidRequestError("data must be an object", details={"field": "data"})
        try:
            text = dumps(data)
        except (TypeError, ValueError) as exc:
            raise InvalidRequestError(f"data must contain JSON values: {exc}", details={"field": "data"}) from exc
        if len(text) > STEP_DATA_LIMIT:
            raise InvalidRequestError(f"data must serialize to at most {STEP_DATA_LIMIT} characters",
                                      details={"field": "data"})
        fingerprint = self._fingerprint("record_step_data", actor, run_id=run_id, step_id=step_id, data_kind=kind,
                                        data=data)
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id)
            run = self._run(conn, run_id)
            op = self._op(conn, run_id, operation_id, fingerprint)
            if op is not None:
                return loads(op["result"])
            self._data_allowed(run)
            self._step(loads(run["snapshot"]), step_id)
            self._reserve(conn, run_id, operation_id, fingerprint)
            self._event(conn, run_id, "step_data", actor,
                        {"operation_id": operation_id, "step_id": step_id, "kind": kind, "data": data})
            return self._result(conn, run_id, run_id, operation_id)

    @staticmethod
    def _tool_place(where):
        """Where a step names the tool to run: ``{"context": index}`` or ``{"hook": event, "action": index}``."""
        def index(value):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise InvalidRequestError("an index is a nonnegative integer", details={"field": "where"})
            return value
        if isinstance(where, dict) and set(where) == {"context"}:
            return {"context": index(where["context"])}
        if isinstance(where, dict) and set(where) == {"hook", "action"} and isinstance(where["hook"], str):
            return {"hook": where["hook"], "action": index(where["action"])}
        raise InvalidRequestError("where is {context: index} or {hook: event, action: index}", details={"field": "where"})

    @staticmethod
    def _tool_named(definition, where):
        """The tool a step's context source or hook action names, and why it is called."""
        if "context" in where:
            items = definition.get("context", [])
            item = items[where["context"]] if where["context"] < len(items) else {}
            purpose = "context"
        else:
            actions = (definition.get("hooks") or {}).get(where["hook"], [])
            item = actions[where["action"]] if where["action"] < len(actions) else {}
            purpose = "hook"
        if "tool" not in item:
            raise InvalidRequestError("where does not name a tool of the step", details={"field": "where"})
        return item["tool"], purpose

    def _tool_input(self, conn, run_id, snapshot, definition, purpose, event):
        """What a tool is handed for a step: the run's arguments, this step's output and every finished step's before it."""
        rows = {row["step_id"]: row for row in conn.execute("SELECT * FROM run_steps WHERE run_id = ?", (run_id,))}
        graph = {step["id"]: list(step.get("depends_on", [])) for step in snapshot["steps"]}
        before = ancestors(graph, definition["id"])
        given = {"run_id": run_id, "step_id": definition["id"], "purpose": purpose,
                 **({"event": event} if event is not None else {}),
                 "arguments": {row["name"]: loads(row["value"]) for row in conn.execute(
                     "SELECT name, value FROM run_arguments WHERE run_id = ? ORDER BY name", (run_id,))}}
        own = rows[definition["id"]]
        output = loads(own["output"]) if own["state"] == "completed" else None
        if output is None:
            attempt = conn.execute("SELECT output FROM run_attempts WHERE run_id = ? AND step_id = ? "
                                   "ORDER BY attempt_id DESC LIMIT 1", (run_id, definition["id"])).fetchone()
            output = loads(attempt["output"]) if attempt is not None else None
        if output is not None:
            given["output"] = output
        given["outputs"] = {step["id"]: loads(rows[step["id"]]["output"]) for step in snapshot["steps"]
                            if step["id"] in before and rows[step["id"]]["state"] in FINISHED_STEP_STATES}
        return given

    def run_step_tool(self, run_id, step_id, actor, operation_id, where):
        """Run a package tool a step names, for its context or one of its hooks, and record what it answered.

        ``where`` is ``{"context": index}`` or ``{"hook": event, "action": index}`` and must name a tool of the step. The
        tool is the one pinned when the run started. It is handed the run's arguments, the step's output when it has
        one and the output of each finished step before it (see ``_tool_input``). What it answered, or how it failed, is
        recorded with ``step_data``; a failing tool never raises and never changes a step's state. A repeated call under
        the same operation ID returns the stored result and does not run the tool again.
        """
        actor = normalize_actor(actor)
        where = self._tool_place(where)
        fingerprint = self._fingerprint("run_step_tool", actor, run_id=run_id, step_id=step_id, where=where)
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id)
            run = self._run(conn, run_id)
            op = self._op(conn, run_id, operation_id, fingerprint)
            if op is not None and op["result"] is not None:
                return loads(op["result"])
            self._data_allowed(run)
            snapshot = loads(run["snapshot"])
            definition = self._step(snapshot, step_id)
            ref, purpose = self._tool_named(definition, where)
            pinned = snapshot.get("tools", {}).get(ref)
            if pinned is None:
                raise StateConflictError(f"the run holds no pinned tool {ref!r}", details={"ref": ref})
            event = where.get("hook")
            tool_input = self._tool_input(conn, run_id, snapshot, definition, purpose, event)
            selection = loads(run["selection"])
            if op is None:
                self._reserve(conn, run_id, operation_id, fingerprint)
        invocation_id = "wt-" + json_digest([run_id, operation_id])
        receipt, error = None, None
        try:
            try:
                # A retry reads the receipt first: the input may have moved on since, and the tool must not run again.
                receipt = self.tools.receipt(invocation_id, actor=actor, selection=selection)["receipt"]
            except NotFoundError:
                receipt = self.tools.invoke(ref, tool_input, invocation_id, actor, selection,
                                            expected_definition_revision=pinned["revision"],
                                            expected_code_revision=pinned["code_revision"])["receipt"]
        except AgenticError as exc:
            error = {"code": exc.code, "message": exc.message}
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id)
            run = self._run(conn, run_id)
            op = conn.execute("SELECT * FROM workflow_ops WHERE scope = ? AND operation_id = ?",
                              (run_id, operation_id)).fetchone()
            if op["result"] is not None:
                return loads(op["result"])
            if receipt is not None and receipt["status"] == "in_flight":
                # Another call still owns this invocation; keep the reservation.
                return {"run": self._view(conn, run_id), "operation_id": operation_id}
            self._data_allowed(run)
            if error is None and receipt["status"] == "succeeded":
                answer = {"value": receipt["output"]}
            elif error is None:
                message = (receipt.get("diagnostics") or {}).get("message") or f"tool receipt is {receipt['status']}"
                answer = {"error": {"code": receipt["failure_code"] or receipt["status"], "message": message}}
            else:
                answer = {"error": error}
            where_record = {"index": where["context"]} if "context" in where else {"event": where["hook"],
                                                                                      "action": where["action"]}
            data = {**where_record, "tool": ref, **answer}
            if len(dumps(data)) > STEP_DATA_LIMIT:
                data = {**where_record, "tool": ref, "error": {
                    "code": "limit_exceeded", "message": f"the tool's answer exceeds {STEP_DATA_LIMIT} characters"}}
            self._event(conn, run_id, "step_data", actor,
                        {"operation_id": operation_id, "step_id": step_id, "kind": purpose, "data": data})
            return self._result(conn, run_id, run_id, operation_id)

    def set_output(self, run_id, actor, operation_id, output, summary=""):
        """Record the result of a finished run, once. It must match the workflow's output schema, when it has one.

        ``summary`` is plain text of at most 4000 characters that goes with it. The run must be completed: every step
        completed or skipped. A plan run has no schema and takes any JSON value.
        """
        actor = normalize_actor(actor)
        if not isinstance(summary, str) or len(summary) > OUTPUT_SUMMARY_LIMIT:
            raise InvalidRequestError(f"summary must be text of at most {OUTPUT_SUMMARY_LIMIT} characters",
                                      details={"field": "summary"})
        fingerprint = self._fingerprint("set_output", actor, run_id=run_id, output=output, summary=summary)
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id)
            run = self._run(conn, run_id)
            op = self._op(conn, run_id, operation_id, fingerprint)
            if op is not None:
                return loads(op["result"])
            if run["control"] != "completed":
                raise StateConflictError(f"run is {run['control']}; its output is recorded when it is completed")
            if conn.execute("SELECT 1 FROM run_events WHERE run_id = ? AND type = 'output_recorded'",
                            (run_id,)).fetchone() is not None:
                raise StateConflictError("the output of this run is already recorded")
            snapshot = loads(run["snapshot"])
            if "output" in snapshot:
                problems = validate_instance(output, snapshot["output"]["schema"])
                if problems:
                    raise InvalidRequestError(f"output does not match the workflow's output schema: {problems[0]}",
                                              details={"field": "output", "issues": problems})
            self._reserve(conn, run_id, operation_id, fingerprint)
            self._event(conn, run_id, "output_recorded", actor,
                        {"operation_id": operation_id, "output": output, "summary": summary})
            return self._result(conn, run_id, run_id, operation_id)

    def _write_arguments(self, conn, run_id, records):
        for name, record in records.items():
            conn.execute("INSERT INTO run_arguments(run_id, name, value, source, note, confirmed, supplied_by, at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(run_id, name) DO UPDATE SET "
                         "value=excluded.value, source=excluded.source, note=excluded.note, "
                         "confirmed=excluded.confirmed, supplied_by=excluded.supplied_by, at=excluded.at",
                         (run_id, name, dumps(record["value"]), record["source"], record["note"],
                          record["confirmed"], dumps(record["supplied_by"]), self.ctx.now()))

    @staticmethod
    def _progress_allowed(run):
        if run["control"] != "running":
            raise StateConflictError(f"run is {run['control']}; progress is not allowed")

    def _control(self, run_id, actor, operation_id, action):
        actor = normalize_actor(actor)
        fingerprint = self._fingerprint(action, actor, run_id=run_id)
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id, allow_uncertain_control=True)
            run = self._run(conn, run_id)
            op = self._op(conn, run_id, operation_id, fingerprint)
            if op is not None:
                return loads(op["result"])
            allowed = {"pause": {"running"}, "resume": {"paused"}, "cancel": {"running", "paused"}}
            if run["control"] not in allowed[action]:
                raise StateConflictError(f"cannot {action} a {run['control']} run")
            self._reserve(conn, run_id, operation_id, fingerprint)
            target = {"pause": "paused", "resume": "running", "cancel": "cancelled"}[action]
            conn.execute("UPDATE runs SET control = ?, cancelled_at = ? WHERE run_id = ?",
                         (target, self.ctx.now() if action == "cancel" else None, run_id))
            self._event(conn, run_id, action, actor, {"operation_id": operation_id})
            return self._result(conn, run_id, run_id, operation_id)

    def pause(self, run_id, actor, operation_id):
        return self._control(run_id, actor, operation_id, "pause")

    def resume(self, run_id, actor, operation_id):
        return self._control(run_id, actor, operation_id, "resume")

    def cancel(self, run_id, actor, operation_id):
        return self._control(run_id, actor, operation_id, "cancel")

    def supply_arguments(self, run_id, arguments, actor, operation_id):
        actor = normalize_actor(actor)
        fingerprint = self._fingerprint("supply_arguments", actor, run_id=run_id, arguments=arguments)
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id)
            run = self._run(conn, run_id)
            op = self._op(conn, run_id, operation_id, fingerprint)
            if op is not None:
                return loads(op["result"])
            self._progress_allowed(run)
            records = self._argument_records(loads(run["snapshot"]), arguments, actor)
            for name, record in list(records.items()):
                existing = conn.execute("SELECT * FROM run_arguments WHERE run_id = ? AND name = ?",
                                        (run_id, name)).fetchone()
                if existing is not None and existing["locked"]:
                    if json_digest(loads(existing["value"])) != json_digest(record["value"]):
                        raise StateConflictError(f"argument {name!r} has already been consumed and is locked")
                    del records[name]  # identical values keep the original provenance
            self._reserve(conn, run_id, operation_id, fingerprint)
            self._write_arguments(conn, run_id, records)
            self._event(conn, run_id, "arguments_supplied", actor,
                        {"operation_id": operation_id, "arguments": records})
            return self._result(conn, run_id, run_id, operation_id)

    @staticmethod
    def _lock_arguments(conn, run_id, step_id, snapshot):
        for arg in snapshot.get("arguments", []):
            if "step" not in arg or arg["step"] == step_id:
                conn.execute("UPDATE run_arguments SET locked = 1 WHERE run_id = ? AND name = ?",
                             (run_id, arg["name"]))

    def _ready_step(self, conn, run_id, step_id):
        run = self._run(conn, run_id)
        self._progress_allowed(run)
        snapshot = loads(run["snapshot"])
        definition = self._step(snapshot, step_id)
        view = self._view(conn, run_id)
        if not any(s["step_id"] == step_id for s in view["ready_steps"]):
            raise StateConflictError(f"step {step_id!r} is not ready", details={"step_id": step_id})
        self._lock_arguments(conn, run_id, step_id, snapshot)
        return run, definition, view

    def start_step(self, run_id, step_id, actor, operation_id):
        actor = normalize_actor(actor)
        fingerprint = self._fingerprint("start_step", actor, run_id=run_id, step_id=step_id)
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id)
            self._run(conn, run_id)
            op = self._op(conn, run_id, operation_id, fingerprint)
            if op is not None:
                return loads(op["result"])
            self._ready_step(conn, run_id, step_id)
            step = conn.execute("SELECT state FROM run_steps WHERE run_id = ? AND step_id = ?",
                                (run_id, step_id)).fetchone()
            if step["state"] != "pending":
                raise StateConflictError("step has already started")
            self._reserve(conn, run_id, operation_id, fingerprint)
            conn.execute("UPDATE run_steps SET state = 'active', started_at = ?, started_by = ? "
                         "WHERE run_id = ? AND step_id = ?", (self.ctx.now(), dumps(actor), run_id, step_id))
            self._event(conn, run_id, "step_started", actor,
                        {"operation_id": operation_id, "step_id": step_id})
            return self._result(conn, run_id, run_id, operation_id)

    @staticmethod
    def _control_generation(conn, run_id):
        return conn.execute("SELECT COALESCE(MAX(ordinal), 0) FROM run_events "
                            "WHERE run_id = ? AND type IN ('pause', 'resume', 'cancel')", (run_id,)).fetchone()[0]

    def complete_step(self, run_id, step_id, actor, operation_id, completion_note="", output=None):
        # All transactions have committed before surfacing a blocked outcome.
        result = self._complete_step(run_id, step_id, actor, operation_id, completion_note, output)
        if "error" in result:
            error = result["error"]
            raise VerificationBlockedError(error["message"], details=error["details"])
        return result

    def _complete_step(self, run_id, step_id, actor, operation_id, completion_note, output):
        actor = normalize_actor(actor)
        if not isinstance(completion_note, str):
            raise InvalidRequestError("completion_note must be a string")
        fingerprint = self._fingerprint("complete_step", actor, run_id=run_id, step_id=step_id,
                                        completion_note=completion_note, output=output)
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id)
            run = self._run(conn, run_id)
            op = self._op(conn, run_id, operation_id, fingerprint)
            if op is not None:
                if op["result"] is not None:
                    return loads(op["result"])
                # A reserved verifier is resumed from its receipt, never redispatched
                # while the original owner may still be executing it.
                attempt = conn.execute("SELECT * FROM run_attempts WHERE run_id = ? AND operation_id = ?",
                                       (run_id, operation_id)).fetchone()
                definition = self._step(loads(run["snapshot"]), step_id)
                retry = True
            else:
                waiting = conn.execute("SELECT 1 FROM run_steps WHERE run_id = ? AND step_id = ? AND verification = ?",
                                       (run_id, step_id, AWAITING_REVIEW)).fetchone()
                if waiting is not None and run["control"] == "running":
                    raise StateConflictError(f"step {step_id!r} awaits review; it is completed by its review",
                                             details={"step_id": step_id})
                run, definition, view = self._ready_step(conn, run_id, step_id)
                # The tool may have had its effect while its receipt is unresolved, so no new operation runs it again.
                if self._unresolved(conn, run_id, step_id):
                    raise StateConflictError(f"step {step_id!r} has an earlier check whose outcome is unknown; its receipt "
                                             "needs reconciliation before the step can be checked again, or the step is skipped",
                                             details={"step_id": step_id})
                self._reserve(conn, run_id, operation_id, fingerprint)
                invocation_id = ("wf-" + json_digest([run_id, operation_id])) if "verifier" in definition else None
                details = {"control_generation": self._control_generation(conn, run_id),
                           "arguments": {name: record["value"] for name, record in view["arguments"].items()}}
                now = self.ctx.now()
                conn.execute("INSERT INTO run_attempts(run_id, step_id, operation_id, at, updated_at, actor, note, "
                             "output, status, invocation_id, details) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (run_id, step_id, operation_id, now, now, dumps(actor), completion_note, dumps(output),
                              "verifying" if invocation_id else "declared", invocation_id, dumps(details)))
                conn.execute("UPDATE run_steps SET state = 'active', started_at = COALESCE(started_at, ?), "
                             "started_by = COALESCE(started_by, ?), verification = ? WHERE run_id = ? AND step_id = ?",
                             (now, dumps(actor), "pending" if invocation_id else "declared", run_id, step_id))
                self._event(conn, run_id, "completion_attempted", actor,
                            {"operation_id": operation_id, "step_id": step_id, "invocation_id": invocation_id})
                attempt = conn.execute("SELECT * FROM run_attempts WHERE run_id = ? AND operation_id = ?",
                                       (run_id, operation_id)).fetchone()
                retry = False
            if "verifier" not in definition:
                self._complete(conn, run_id, step_id, actor, completion_note, output, "declared", operation_id)
                return self._result(conn, run_id, run_id, operation_id)
            selection = loads(run["selection"])
            details = loads(attempt["details"])
        self.ctx.hook("after_workflow_attempt_recorded", run_id=run_id, operation_id=operation_id)
        verifier_input = {"run_id": run_id, "step_id": step_id, "arguments": details["arguments"],
                          "output": output, "completion_note": completion_note}
        receipt, error, started = None, None, False
        try:
            if retry:
                try:
                    receipt = self.tools.receipt(attempt["invocation_id"], actor=actor,
                                                 selection=selection)["receipt"]
                except NotFoundError:
                    # There is no receipt: no runtime effect has been dispatched.
                    receipt = None
            if receipt is None:
                def admit(conn):
                    self._admit(conn, run_id, step_id, operation_id, details["control_generation"])

                def start(conn):
                    nonlocal started
                    admit(conn)
                    # A receipt that is there already belongs to an identical call; then this one starts nothing.
                    started = self.tools.recorded(conn, attempt["invocation_id"]) is None
                with self.ctx.store.reader() as conn:
                    admit(conn)
                # Asked again in the transaction that saves the receipt: a pause, a skip or the end of an identical call comes
                # before it or after it.
                receipt = self.tools.invoke(definition["verifier"], verifier_input, attempt["invocation_id"],
                                            actor, selection,
                                            expected_definition_revision=definition["verifier_revision"],
                                            expected_code_revision=definition["verifier_code_revision"],
                                            admit=start)["receipt"]
        except AgenticError as exc:
            error = exc.to_dict()
        return self._finish_verification(run_id, step_id, actor, operation_id, receipt, error, started)

    def _complete(self, conn, run_id, step_id, actor, note, output, verification, operation_id):
        now = self.ctx.now()
        conn.execute("UPDATE run_steps SET state = 'completed', verification = ?, completed_at = ?, completed_by = ?, "
                     "completion_note = ?, output = ? WHERE run_id = ? AND step_id = ?",
                     (verification, now, dumps(actor), note, dumps(output), run_id, step_id))
        self._event(conn, run_id, "step_completed", actor,
                    {"operation_id": operation_id, "step_id": step_id, "verification": verification})
        self._finish_if_done(conn, run_id, actor, now)

    def _finish_if_done(self, conn, run_id, actor, now):
        incomplete = conn.execute("SELECT 1 FROM run_steps WHERE run_id = ? AND state NOT IN ('completed', 'skipped')",
                                  (run_id,)).fetchone()
        if incomplete is None:
            conn.execute("UPDATE runs SET control = 'completed', completed_at = ? WHERE run_id = ?", (now, run_id))
            self._event(conn, run_id, "completed", actor, {})

    def _admit(self, conn, run_id, step_id, operation_id, generation):
        """Refuse to start a check when its run was paused or cancelled, its step skipped, or its attempt closed by an
        identical call, since it was recorded."""
        if self._run(conn, run_id)["control"] != "running" or self._control_generation(conn, run_id) != generation:
            raise AgenticError("control changed before verifier dispatch", code="control_changed")
        if self._skipped(conn, run_id, step_id):
            raise AgenticError("the step was skipped before verifier dispatch", code="step_skipped")
        if conn.execute("SELECT 1 FROM run_attempts WHERE run_id = ? AND operation_id = ? AND status = 'verifying'",
                        (run_id, operation_id)).fetchone() is None:
            raise StateConflictError("the check was closed before verifier dispatch", details={"step_id": step_id})

    @staticmethod
    def _unresolved(conn, run_id, step_id):
        """Whether a check of the step may have run its tool without anybody knowing what came of it."""
        return conn.execute("SELECT 1 FROM run_attempts a JOIN invocations i ON i.invocation_id = a.invocation_id "
                            "WHERE a.run_id = ? AND a.step_id = ? AND i.status IN ('in_flight', 'indeterminate')",
                            (run_id, step_id)).fetchone() is not None

    @staticmethod
    def _skipped(conn, run_id, step_id):
        return conn.execute("SELECT 1 FROM run_steps WHERE run_id = ? AND step_id = ? AND state = 'skipped'",
                            (run_id, step_id)).fetchone() is not None

    def _finish_verification(self, run_id, step_id, actor, operation_id, receipt, error, started):
        """Record what came of a check. ``started`` says whether this very call started the tool."""
        with self.ctx.store.lock(exclusive=True), self.ctx.store.transaction() as conn:
            self.ctx.guard_overseer_admission(conn, run_id=run_id)
            op = conn.execute("SELECT * FROM workflow_ops WHERE scope = ? AND operation_id = ?",
                              (run_id, operation_id)).fetchone()
            if op["result"] is not None:
                return loads(op["result"])
            if receipt is None:
                # An identical call may have started the tool since this one looked: its receipt says what came of it, and
                # while the tool runs the check stays open. The call that started the tool has ended it, so it closes the check.
                invocation_id, = conn.execute("SELECT invocation_id FROM run_attempts WHERE run_id = ? AND operation_id = ?",
                                              (run_id, operation_id)).fetchone()
                found = self.tools.recorded(conn, invocation_id)
                if found is not None and found["actor"] == actor and not (started and found["status"] == "in_flight"):
                    receipt, error = found, None
            return self._record_verification(conn, run_id, step_id, actor, operation_id, receipt, error)

    def _record_verification(self, conn, run_id, step_id, actor, operation_id, receipt, error):
        """Record what came of a check on its attempt and step, and store it as the answer of its operation."""
        run = self._run(conn, run_id)
        attempt = conn.execute("SELECT * FROM run_attempts WHERE run_id = ? AND operation_id = ?",
                               (run_id, operation_id)).fetchone()
        details = loads(attempt["details"])
        if receipt is not None and receipt["status"] == "in_flight":
            # Another completion call still owns this invocation; keep its reservation.
            return {"run": self._view(conn, run_id), "operation_id": operation_id}
        verdict = None
        feedback, block = None, None
        if error:
            block = error["code"]
            feedback = error["message"]
            details["error"] = error
        elif receipt["status"] == "succeeded":
            output = receipt["output"]
            if (not isinstance(output, dict) or type(output.get("passed")) is not bool
                    or not isinstance(output.get("feedback"), str)):
                block, feedback = "invalid_verdict", "verifier must return {passed: bool, feedback: string}"
            else:
                verdict, feedback = output["passed"], output["feedback"]
        else:
            block = receipt["failure_code"] or receipt["status"]
            feedback = (receipt.get("diagnostics") or {}).get("message") or f"verifier receipt is {receipt['status']}"
        details["verdict"] = verdict
        details["receipt"] = receipt
        details["verifier_block_reason"] = block
        if self._unresolved(conn, run_id, step_id):
            details["unresolved"] = True
        if (run["control"] != "running"
                or self._control_generation(conn, run_id) != details["control_generation"]):
            block = "control_changed"
            details["control_state"] = run["control"]
        elif self._skipped(conn, run_id, step_id):
            # The recorded skip stands; the late outcome is kept on the attempt only.
            block = "step_skipped"
        status = "blocked" if block else ("verified" if verdict else "failed")
        conn.execute("UPDATE run_attempts SET status = ?, feedback = ?, block_reason = ?, details = ?, updated_at = ? "
                     "WHERE run_id = ? AND operation_id = ?",
                     (status, feedback, block, dumps(details), self.ctx.now(), run_id, operation_id))
        if status == "verified":
            self._complete(conn, run_id, step_id, actor, attempt["note"], loads(attempt["output"]), "verified", operation_id)
        else:
            conn.execute("UPDATE run_steps SET verification = ? WHERE run_id = ? AND step_id = ? AND state != 'skipped'",
                         (status, run_id, step_id))
            self._event(conn, run_id, "verification_" + status, actor,
                        {"operation_id": operation_id, "step_id": step_id, "feedback": feedback, "block_reason": block})
        result = self._result(conn, run_id, run_id, operation_id)
        if status == "blocked":
            result = {"error": {
                "code": "verification_blocked", "message": f"verification blocked: {block}",
                "details": {**result, "reason": block, "attempt_recorded": True},
            }}
            conn.execute("UPDATE workflow_ops SET result = ? WHERE scope = ? AND operation_id = ?",
                         (dumps(result), run_id, operation_id))
        return result
