from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.plans import PAGE, UUID, PlanBuilder, apply_records, ref, schema, utc_clock
from qorqut_operations.application.registry import CatalogEntry, OperationDescriptor
from qorqut_operations.contracts import new_id, plain

from .outcomes import TerminalOutcomes, require_outcomes
from .queue import (OPERATIONS, STATES, detail, general_arguments, general_values, input_view, list_inputs, lookup,
                    no_executions, pending_control, public_payload, require)

QUEUE_ENTRIES = (*(CatalogEntry(name, False, "read") for name in ("context_queue_list", "context_queue_get")),
                 *(CatalogEntry("context_queue_" + name, True, "records") for name in ("submit", "retry", "discard")))
_INTENTS = {"retry": "operations-ask-for-another-attempt-at-the-blocked-head",
            "discard": "operations-discard-this-namespace-s-blocked-head-or-an"}


def _type(*names):
    return {"type": names[0] if len(names) == 1 else list(names)}


def closed(**properties):
    """An object schema that requires all of its properties."""
    return schema(properties, tuple(properties))


_STRING, _INTEGER, _OBJECT = _type("string"), _type("integer"), _type("object")
_MAYBE_TEXT, _MAYBE_OBJECT = _type("string", "null"), _type("object", "null")
_STATE, _INTENT, _OPERATION = ({"enum": list(names)} for names in (STATES, _INTENTS, OPERATIONS))
_FILLED = {**_STRING, "minLength": 1}
_RATIONALE = {**_FILLED, "maxLength": 2000}


def _list(items):
    return {"type": "array", "items": items}


EXECUTION_FACTS = closed(kind={"const": "deterministic_graph_edit"}, plan_digest=_STRING, expected_revision=_STRING,
                          reserved_event_id=_STRING)
_INPUT = {
    "id": _STRING, "sequence": _INTEGER, "input_kind": {"enum": ["general", "action"]}, "operation": _OPERATION,
    "item_id": _MAYBE_TEXT, "revision": _type("integer", "null"), "submitted_by": _STRING, "created_at": _STRING,
    "state": _STATE, "context_event_id": _MAYBE_TEXT, "attempt": _INTEGER,
    "scope": {"oneOf": [closed(kind={"const": "global"}), closed(kind={"const": "project"}, project_id=_STRING)]},
    "result": _MAYBE_OBJECT, "error": _MAYBE_OBJECT, "summary": _OBJECT,
    "execution": {"oneOf": [_type("null"), EXECUTION_FACTS]}}
INPUT_OUTPUT = closed(**_INPUT)
_ATTEMPT = closed(
    attempt=_INTEGER, context_event_id=_MAYBE_TEXT, cause={"enum": ["queue", "retry"]}, control_id=_MAYBE_TEXT,
    started_at=_STRING, outcome={"enum": ["published", "blocked", None]}, finished_at=_MAYBE_TEXT,
    result=_MAYBE_OBJECT, error=_MAYBE_OBJECT)
_CONTROL = closed(
    id=_STRING, intent=_INTENT, expected_state=_STATE, requested_by=_STRING, requested_at=_STRING,
    status={"enum": ["pending", "applied", "rejected"]}, resolved_at=_MAYBE_TEXT, result=_MAYBE_OBJECT)


def queue_namespace(ctx, arguments):
    return "project:" + ctx.project_id if ctx.project_id else "global"


def decide(uow, row, intent: str, expected_state: str) -> tuple[str, str, dict | None]:
    """The control's status, the input's next state and its resolution, from the input's current state."""
    state = row["state"]
    require(state == expected_state, "The input is not in the expected state", "state_conflict",
            details={"current_state": state})
    require(not pending_control(uow, row["id"]), "A control request for this input is already pending", "control_pending")
    if state == "blocked":
        return "pending", "blocked" if intent == "retry" else "discard_requested", None
    require(intent != "retry", "Only a blocked input can be retried", "invalid_transition")
    require(state == "queued" and row["attempt"] == 0 and row["context_event_id"] is None,
            "Only a blocked input or an unstarted queued input can be discarded", "invalid_transition")
    return "applied", "discarded", {"outcome": "discarded", "reason": "never_started", "mechanical": False}


def _planned(plan, table):
    change = next(change for change in plan.changes if change.resource.resource_type == table)
    return plain(change.values), change.resource.project_id


class ContextQueueOperations:
    def __init__(self, *, outcomes: TerminalOutcomes, max_content_bytes: int | None = None, clock=utc_clock,
                 executions=None):
        """``executions(uow, row)`` gives the execution facts of a controlled input, ``None`` for an ordinary one."""
        if max_content_bytes is not None and (type(max_content_bytes) is not int or max_content_bytes < 1):
            raise ValueError("The Context input limit is a positive number of bytes")
        self.outcomes, self.max_content_bytes, self.clock = require_outcomes(outcomes), max_content_bytes, clock
        if executions is not None and not callable(executions):
            raise TypeError("The queue's execution contribution is a callable over a transaction and a stored input")
        self.executions = executions or no_executions

    def contribution(self) -> CatalogContribution:
        return CatalogContribution("context-queue", QUEUE_ENTRIES, self.descriptors())

    def descriptors(self):
        def operation(name, arguments, output, help_id, **options):
            return OperationDescriptor(
                "context_queue_" + name, arguments, output, description=instruction_text(help_id), **options,
                scope_kinds=frozenset({"project", "global"}), global_capability="read_global_context",
                resolve_namespace=queue_namespace)

        reading = {"effect_kind": "read", "supports_signoff": False}
        change = {"operation": _OPERATION, "path": {**_FILLED, "maxLength": 500}, "content": _FILLED,
                  "metadata": schema(dict.fromkeys(("kind", "title", "origin", "origin_ref", "created_at"), _FILLED)),
                  "rationale": _RATIONALE}
        control = schema({"input_id": UUID, "expected_state": _STATE, "rationale": _RATIONALE},
                         ("input_id", "expected_state"))
        controlled = closed(result=closed(input_id=_STRING, control_id=_STRING, intent=_INTENT,
                                            status={"enum": ["pending", "applied"]}, state=_STATE))
        return (
            operation("list", schema({**PAGE, "state": _STATE}),
                      closed(items=_list(INPUT_OUTPUT), next_cursor=_MAYBE_TEXT, queue_blocked=_type("boolean"),
                              blocked_input_id=_MAYBE_TEXT),
                      "operations-list-this-namespace-s-context-inputs-in-queue", read=self.list_inputs, **reading),
            operation("get", closed(input_id=UUID),
                      closed(input=closed(**_INPUT, payload=_OBJECT, attempts=_list(_ATTEMPT), controls=_list(_CONTROL))),
                      "operations-read-one-of-this-namespace-s-context-inputs", read=self.get_input, **reading),
            operation("submit", schema(change, ("operation", "path")), closed(input=INPUT_OUTPUT),
                      "operations-queue-one-context-source-change-add-edit-or", prepare=self.prepare_submit,
                      apply=self.apply_submit),
            *(operation(intent, control, controlled, help_id, apply=self.apply_control, validate_targets=self.validate_control,
                        prepare=lambda *args, intent=intent: self.prepare_control(intent, *args))
              for intent, help_id in _INTENTS.items()))

    def list_inputs(self, ctx, arguments, options, uow):
        return list_inputs(uow, ctx.project_id, arguments, "context_queue_list", ctx.principal_id, self.executions)

    def get_input(self, ctx, arguments, options, uow):
        view = detail(uow, lookup(uow, ctx.project_id, arguments["input_id"]), self.executions)
        return {"input": {**view, "payload": public_payload(view["payload"])}}

    def prepare_submit(self, ctx, arguments, options, uow):
        change = general_arguments(*map(arguments.get, ("operation", "path", "content", "metadata")),
                                   self.max_content_bytes)
        builder = PlanBuilder(ctx, "context_queue_submit", arguments,
                              f"Queue Context source {change['operation']} {change['path']}", clock=self.clock)
        input_id, project = new_id(), {"project_id": ctx.project_id}
        builder.record("context_inputs", input_id, None, {
            **general_values(input_id, change, ctx.principal_id, builder.at), **project}, label=change["path"], **project)
        builder.effects.append("Queues this source change in the shared Context order. Nothing is published until the "
                               "backend driver processes it; it cannot be edited afterwards.")
        return builder.build()

    def apply_submit(self, ctx, plan, uow):
        apply_records(ctx, plan, uow)
        values, project_id = _planned(plan, "context_inputs")
        row = lookup(uow, project_id, values["id"])
        return {"input": input_view(row, execution=self.executions(uow, row))}

    def prepare_control(self, intent, ctx, arguments, options, uow):
        row = lookup(uow, ctx.project_id, arguments["input_id"])
        status, state, resolution = decide(uow, row, intent, arguments["expected_state"])
        builder = PlanBuilder(ctx, "context_queue_" + intent, arguments, f"Request {intent} of Context input {row['id']}",
                              clock=self.clock)
        control_id, project, done = new_id(), {"project_id": row["project_id"]}, status == "applied"
        builder.record("context_input_controls", control_id, None, {
            "id": control_id, **project, "input_id": row["id"], "intent": intent, "expected_state": row["state"],
            "requested_by": ctx.principal_id, "requested_at": builder.at, "status": status,
            "resolved_at": builder.at if done else None, "result_json": resolution}, label=intent, **project)
        if state == row["state"]:
            builder.expect(ref("context_inputs", row["id"], row["project_id"]), dict(row))
        else:
            builder.record("context_inputs", row["id"], dict(row),
                           {"state": state, **({"result_json": resolution} if done else {})}, label=row["id"], **project)
        builder.effects.append(
            "Records the request; the backend driver starts the next attempt." if intent == "retry" else
            "Discards the input before any Context work exists: it stays in the history and is never published." if done
            else "Records the request; the input is discarded once Context confirms the mechanical discard.")
        return builder.build()

    def validate_control(self, ctx, plan, uow):
        values, project_id = _planned(plan, "context_input_controls")
        row = lookup(uow, project_id, values["input_id"])
        status, state, _ = decide(uow, row, values["intent"], values["expected_state"])
        planned = [plain(change.values)["state"] for change in plan.changes
                   if change.resource.resource_type == "context_inputs" and change.action == "update"]
        require(status == values["status"] and planned[:1] == ([] if state == row["state"] else [state]),
                "The input changed since this request was prepared", "revision_conflict")

    def apply_control(self, ctx, plan, uow):
        apply_records(ctx, plan, uow)
        values, project_id = _planned(plan, "context_input_controls")
        row = lookup(uow, project_id, values["input_id"])
        if row["state"] == "discarded":
            self.outcomes.record(uow, row)
        return {"result": {"input_id": row["id"], "control_id": values["id"], "intent": values["intent"],
                           "status": values["status"], "state": row["state"]}}
