"""Unified schedule operations: session scheduling, pause/resume, removal and reads."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
import json
from zoneinfo import ZoneInfo

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import (
    PlanBuilder,
    TEXT,
    apply_records,
    page,
    require_revision,
    ref,
    schema,
    timestamp,
    utc_clock,
)
from qorqut_operations.background.schedule import RoutineError, instant, parse_cron, stamp, zone
from qorqut_operations.contracts import (
    DomainError,
    FieldChange,
    PreviewResource,
    StructuredPreview,
    new_id,
    plain,
)
from qorqut_operations.local_time import shown as shown_time
from qorqut_operations.records.locate import LOCATED, Family, RecordLookup
from qorqut_operations.records.references import KINDS, Ref, References
from qorqut_operations.signoffs.lookup import reference_kind
from qorqut_operations.storage.repositories import decode_row

from qorqut.agents.global_scope import active_global
from qorqut.agents.roles import SESSION_ROLE, WATCHER_REFUSAL, is_watcher
from qorqut.schedules import script_adapter
from qorqut.schedules.cards import CARD_KINDS, create_state_card
from qorqut.schedules.handlers.session import FIRST_SLOT_GRACE
from qorqut.schedules.schema import ACTION_KINDS, FIRINGS, SCHEDULES, STATUSES
from qorqut.schedules.timing import first_slot_with_grace, interval_period, next_non_fold_slot
from qorqut.workflow_runs import access
from qorqut.management.identity import configured_ordubashy, is_active_installation_owner
from qorqut_operations.project_lifecycle import is_archived_project
from qorqut.sessions import public_acts, store as session_store, task_context, types as session_types
from qorqut.workflow_runs.engine import Engine
from qorqut.workflow_runs.runs import WorkflowRuns

GLOBAL = {"scope": {"const": "global"}}
# The shared message tools take either scope; Global is the default. The selected project (``ctx.project_id``) is the project.
SCOPE = {"scope": {"enum": ["global", "project"]}}
IDENTITY = {"type": "string", "minLength": 1, "maxLength": 100}
WORKFLOW = {
    "type": "string",
    "minLength": 3,
    "maxLength": 200,
    "pattern": "/",
    "description": "The saved workflow as package-id/entry-id.",
}
ARGUMENTS = {
    "type": "object",
    "maxProperties": 50,
    "description": "The values the workflow takes, by argument name. Each is the value itself, or a record {value, note?, confirmed?}.",
}
TASK_IDS = {"type": "array", "maxItems": 20, "items": IDENTITY}
# The saved start: the arguments of ``sessions_start`` a schedule keeps.
START_FIELDS = ("title", "brief", "type", "workflow", "arguments", "toolkits", "client", "model", "effort", "public_act", "task_ids")
START_PROPERTIES = {
    "title": {"type": "string", "minLength": 1, "maxLength": 120},
    "brief": {"type": "string", "minLength": 1, "maxLength": 20000},
    "type": {"type": "string", "minLength": 2, "maxLength": 40},
    "workflow": WORKFLOW,
    "arguments": ARGUMENTS,
    "toolkits": {"type": "array", "maxItems": 30, "items": IDENTITY},
    "model": {"type": "string", "maxLength": 100},
    "client": {"enum": ["claude", "codex"]},
    "effort": {"enum": list(session_types.EFFORTS)},
    "public_act": public_acts.SCHEDULE_FIELD,
    "task_ids": TASK_IDS,
}
WHEN = {
    "type": "object",
    "properties": {
        "kind": {"enum": ["cron", "interval", "once"]},
        "cron": {"type": "string", "minLength": 9, "maxLength": 100},
        "every": {"type": "integer", "minimum": 1, "maximum": 525600},
        "unit": {"enum": ["minutes", "hours", "days"]},
        "at": {"type": "string", "format": "date-time"},
        "timezone": {"type": "string", "minLength": 1, "maxLength": 100},
        "max_occurrences": {"type": "integer", "minimum": 1, "maximum": 100000},
    },
    "required": ["kind"],
    "additionalProperties": False,
}
LINK = {"anyOf": [schema({"type": IDENTITY, "id": IDENTITY, "project_id": {"anyOf": [{"type": "string", "minLength": 1, "maxLength": 100},
                                                                              {"type": "null"}]}}, ("type", "id")),
                  {"type": "null"}]}
SHAPES = ("broadcast", "reminder")
SCRIPT_FIELDS = ("name", "program", "arguments", "target", "timeout_seconds", "why")
SCRIPT_TARGETS = {"root": "Global workspace", "each-project": "Each authorized project", "project": "This project"}
SCRIPT_PROPERTIES = {
    "name": {"type": "string", "minLength": 1, "maxLength": 80},
    "program": {"type": "string", "minLength": 1, "maxLength": 100,
                "description": "A registered background program (its id, such as metrics.sync); never a shell command."},
    "arguments": {"type": "object", "description": "The program's typed arguments, checked against its input schema."},
    "target": {"enum": list(SCRIPT_TARGETS), "description": "root (one Global run), project (the selected project) or each-project."},
    "timeout_seconds": {"type": "integer", "minimum": 60, "maximum": 7200},
    "why": TEXT,
}
GLOBAL_SCRIPTS = "manage_global_routines"
PREVIEW_COUNT = 5
SINCE = {"anyOf": [{"type": "string", "format": "date-time"}, {"type": "string", "pattern": "^[0-9]{4}-(0[1-9]|1[0-2])$"}]}
REMINDER_FIELDS = ("target", "recipient_id", "text", "time_critical", "linked_item")
BROADCAST_FIELDS = ("message", "recipients", "send_now", "max_occurrences")
LIMIT = {"type": "integer", "minimum": 1, "maximum": 200}
CURSOR = {"type": "string", "maxLength": 2000}

DESCRIPTIONS = {
    "schedules_session_set": (
        "Create or replace a schedule whose runs are sessions. The saved start is what sessions_start takes: title, a brief or a "
        "workflow with its arguments (a run of a saved workflow), type (default general), toolkits (only what you hold), client "
        "or model, effort, task_ids (the Tasks its runs work for; left out on an edit, the links stay). Each run is a new "
        "session, started with no Signoff; a run is skipped while the schedule's previous "
        "session has not ended. Trigger kind is cron, interval or once; timezone defaults to the owner's operational timezone. "
        "Edits name schedule_id and expected_revision. For Ordubashy, creates an owner approval card that shows the type, the "
        "brief or workflow, its inputs, Tasks, toolkits, model and when."
    ),
    "schedules_tasks_set": (
        "Set the Tasks a session schedule is linked to: the full list, [] for none, naming expected_revision. No card; it changes "
        "nothing else of the schedule."
    ),
    "schedules_message_set": (
        "Create or edit a message schedule; shape says which (default broadcast). shape broadcast: an inbox message to 1-500 agents (message, "
        "recipients, name, when, max_occurrences, send_now). shape reminder: one reminder for the owner or one agent "
        "(target owner|agent, recipient_id for an agent, text 1-240 characters, time_critical, linked_item, when: once at, or "
        "cron with timezone). Edits name schedule_id and expected_revision. Only Ordubashy and the owner call it; no card. "
        "A session never receives a scheduled message."
    ),
    "schedules_message_snooze": (
        "Snooze a reminder until a later time (until, with a timezone offset). The recipient, Ordubashy and the owner may. "
        "The reminder fires again at that time. Pass occurrence_id (the occurrence you saw) to refuse a stale snooze."
    ),
    "schedules_message_dismiss": (
        "Dismiss the due occurrence of a reminder. A one-off reminder ends; a repeating one keeps its next time. Pass occurrence_id "
        "(the occurrence you saw) to refuse a stale dismissal. The recipient, Ordubashy and the owner may."
    ),
    "schedules_script_set": (
        "Create or edit a script schedule: a registered background program run on a cron (a routine). Give name, program, arguments, "
        "target (root, project or each-project; default root, or project inside a project), timeout_seconds 60-7200, why, and when "
        "{kind: cron, cron, timezone}. Edits name schedule_id and expected_revision and may leave out what does not change. A new or "
        "changed time never fires at once. For Ordubashy, creates an owner approval card showing the program, arguments, target and "
        "time. A Global script needs the manage_global_routines capability (the owner)."
    ),
    "schedules_script_stop": (
        "Ask a running or queued job of a script schedule to stop (schedule_id, job_id, target_project_id for an each-project "
        "run). Refused once the job has prepared outputs or begun an external dispatch."
    ),
    "schedules_script_costs": (
        "USD cost and run count of script schedules: all of them in the scope, or one (schedule_id), since a time or a month "
        "(YYYY-MM), by schedule and by project. Changes nothing."
    ),
    "schedules_preview": (
        "Preview the next five run times of a when (cron, interval or once) without saving anything: UTC and local. Changes nothing."
    ),
    "schedules_pause": (
        "Pause (paused true) or resume (paused false) a schedule. Takes effect at once; when Ordubashy acts on a "
        "session or script schedule, sends the owner a to-read card."
    ),
    "schedules_remove": (
        "End/remove a schedule (status becomes ended; firing history is kept). Takes effect at once; when Ordubashy acts "
        "on a workflow or script schedule, sends the owner a to-read card."
    ),
    "schedules_list": ("List schedules with optional kind, status, type (agent type), shape (broadcast or reminder) and "
                       "recipient_id filters, and due true for reminders that are due now. A reminder schedule carries its reminder payload. Changes nothing."),
    "schedules_get": "Read one schedule definition and its recent firings. Changes nothing.",
    "schedules_history": ("List firing rows from schedule_firings with the state of the session each one started; a script firing "
                         "shows its runs and USD cost. With runs true, list the run records of script schedules instead (schedule_id "
                         "for one; view recent or hourly; since). Changes nothing."),
}


def _zone_or_error(name: str) -> ZoneInfo:
    try:
        return zone(name)
    except RoutineError:
        raise DomainError("validation_error", f"{name} is not an IANA time zone name, such as Europe/Berlin") from None


def normalize_when(raw: dict, now: datetime, default_zone: str) -> dict:
    """Validate and normalize a trigger dict for ``schedules.when_json``."""
    kind = raw["kind"]
    tz_raw = raw.get("timezone")
    tz = tz_raw.strip() if isinstance(tz_raw, str) and tz_raw.strip() else default_zone
    _zone_or_error(tz)
    max_occurrences = raw.get("max_occurrences")

    if kind == "cron":
        extra = set(raw) - {"kind", "cron", "timezone", "max_occurrences"}
        if extra or not raw.get("cron"):
            raise DomainError("validation_error", "A cron trigger requires cron and takes no interval or at fields")
        try:
            parse_cron(raw["cron"])
        except RoutineError as error:
            raise DomainError("validation_error", f"The cron is not five fields (minute hour day month weekday): {error}") from None
        result = {"kind": "cron", "cron": raw["cron"], "timezone": tz}
        if max_occurrences is not None:
            result["max_occurrences"] = max_occurrences
        return result

    if kind == "interval":
        extra = set(raw) - {"kind", "every", "unit", "at", "timezone", "max_occurrences"}
        if extra or raw.get("every") is None or not raw.get("unit"):
            raise DomainError("validation_error", "An interval trigger requires every and unit")
        result = {"kind": "interval", "every": raw["every"], "unit": raw["unit"], "timezone": tz}
        if raw.get("at") is not None:
            try:
                result["at"] = stamp(instant(raw["at"]))
            except (RoutineError, ValueError) as error:
                raise DomainError("validation_error", f"Invalid interval anchor time: {error}") from None
        if max_occurrences is not None:
            result["max_occurrences"] = max_occurrences
        return result

    if kind == "once":
        extra = set(raw) - {"kind", "at", "timezone"}
        if extra or not raw.get("at"):
            raise DomainError("validation_error", "A once trigger requires at and takes no repeating fields")
        try:
            target = instant(raw["at"])
        except (RoutineError, ValueError) as error:
            raise DomainError("validation_error", f"Invalid once time: {error}") from None
        if target <= now:
            raise DomainError("validation_error", "time has passed: once trigger must be in the future")
        return {"kind": "once", "at": stamp(target), "timezone": tz}

    raise DomainError("validation_error", f"Unknown schedule trigger kind: {kind}")


def preview_schedule(
    when: dict,
    now: datetime,
    default_zone: str,
    *,
    count: int = 3,
) -> tuple[bool, datetime | None, list[datetime]]:
    """Compute ``(fires_at_once, first_next_at, future_slots)`` using ``timing.py`` rules."""
    effective = when if when.get("timezone") else {**when, "timezone": default_zone}
    try:
        decision = first_slot_with_grace(effective, now, FIRST_SLOT_GRACE)
    except RoutineError:
        return False, None, []
    if decision.invalid_detail is not None:
        return False, None, []
    fires_now = decision.fire_slot is not None
    limit = min(count, effective.get("max_occurrences") or count)
    if limit <= 0:
        return False, decision.next_at, []
    future: list[datetime] = []
    remaining = limit - 1 if fires_now else limit
    cursor = decision.next_at
    if cursor is not None and remaining > 0:
        future.append(cursor)
        kind = effective.get("kind")
        if kind == "interval":
            period = interval_period(effective)
            for _ in range(remaining - 1):
                cursor = cursor + period
                future.append(cursor)
        elif kind == "cron":
            tz_name = effective["timezone"]
            for _ in range(remaining - 1):
                try:
                    cursor = next_non_fold_slot(effective["cron"], cursor, tz_name)
                except RoutineError:
                    break
                future.append(cursor)
    return fires_now, decision.next_at, future


def preview_slots(
    when: dict,
    now: datetime,
    owner_zone: str,
    *,
    count: int = 3,
    immediate_text: str = "right after approval",
) -> list[str]:
    """Compute human-readable preview entries in ``owner_zone`` for cards (never persisted)."""
    display_tz = _zone_or_error(owner_zone)
    fires_now, _, future = preview_schedule(when, now, owner_zone, count=count)
    labels = [immediate_text] if fires_now else []
    labels.extend(slot.astimezone(display_tz).strftime("%Y-%m-%d %H:%M %Z") for slot in future)
    return labels


def _when_in_words(when: dict) -> str:
    kind = when["kind"]
    tz = when["timezone"]
    limit = f", up to {when['max_occurrences']} runs" if when.get("max_occurrences") else ""
    if kind == "once":
        return f"once at {shown_time(when['at'])} ({tz})"
    if kind == "interval":
        anchor = f", starting {shown_time(when['at'])}" if when.get("at") else ""
        return f"every {when['every']} {when['unit']} ({tz}{anchor}{limit})"
    return f"cron '{when['cron']}' ({tz}{limit})"


def _start_words(action: dict) -> str:
    """What a run of the schedule does, in a line: the workflow or the brief, and the agent type."""
    kind = action.get("type") or session_types.GENERAL
    if action.get("workflow"):
        return f"{kind} session running {action['workflow']}"
    brief = " ".join(str(action.get("brief") or "").split())
    return f"{kind} session: {brief[:200]}{'…' if len(brief) > 200 else ''}"


def _schedule_summary(name: str, action: dict, when: dict) -> str:
    args_text = json.dumps(action.get("arguments"), sort_keys=True) if action.get("arguments") else "none"
    tasks = f", Tasks {', '.join(action['task_ids'])}" if action.get("task_ids") else ""
    return f"{name}: {_start_words(action)}, {_when_in_words(when)}, inputs {args_text}{tasks}"


def _task_words(tasks: list[dict]) -> list[str]:
    """Linked Tasks on a card: id and title, and that one is closed."""
    words = []
    for item in tasks:
        text = f"{item['id']} · {item['title']}" if item.get("title") else item["id"]
        closed = item.get("status") in (*task_context.CLOSED, "archived")
        words.append(f"{text} ({item['status']})" if closed else text)
    return words


def _preview_effects(*, name: str, action: dict, composed: dict, description: str, when: dict, now: datetime,
                     owner_zone: str, before: dict | None, tasks: list[str]) -> list[str]:
    slots = preview_slots(when, now, owner_zone)
    slots_text = ", ".join(slots) if slots else "none scheduled"
    args_text = json.dumps(action.get("arguments"), sort_keys=True) if action.get("arguments") else "none"
    if action.get("workflow"):
        what = f"What: run the workflow {action['workflow']}" + (f" — {description}" if description else "")
        if action.get("brief"):
            what += f"; note to each run: {action['brief']}"
    else:
        what = f"What: {action['brief']}"
    effects = [
        f"Agent type: {composed['type']}",
        what,
        f"Inputs: {args_text}",
        "Toolkits: " + (", ".join(composed["toolkits"]) or "none"),
        f"Model: {composed['model']} on {composed['client']}" + (f", effort {composed['effort']}" if composed["effort"] else ""),
        f"When: {_when_in_words(when)}; next in {owner_zone}: {slots_text}",
        "Each run starts a new session with no further approval; a run is skipped while the previous session of this schedule has not ended.",
    ]
    if composed["missing_tools"]:
        effects.append("The workflow uses tools its sessions are not given: " + "; ".join(composed["missing_tools"]))
    act = action.get("public_act")
    if act:
        yes = "as you already approved" if act.get("approval") else "approving this schedule allows it"
        effects.append(f"Each run may do in your name: {act['what']} ({yes})")
    if tasks:
        effects.append("Tasks: " + ", ".join(tasks))
    if before is not None:
        effects.append(f"Change: {_schedule_summary(before['name'], before['action_ref_json'], before['when_json'])} -> "
                       f"{_schedule_summary(name, action, when)}")
    return effects


def _approval_from_uow(uow, plan, schedule_id: str) -> dict | None:
    """Resolve the approving Signoff metadata during an active Signoff apply, or None on direct calls."""
    claim = uow.connection.execute(
        "SELECT r.signoff_id FROM resource_claims c "
        "JOIN apply_receipts r ON r.id = c.apply_id "
        "WHERE c.target_namespace = ? AND c.resource_type = ? AND c.resource_id = ? "
        "AND r.state = 'applying' AND r.signoff_id IS NOT NULL",
        (plan.target_namespace, SCHEDULES, schedule_id),
    ).fetchone()
    if not claim:
        return None
    signoff_id = claim["signoff_id"]
    signoff = uow.repository("signoffs", project_id=plan.review_project_id).get(signoff_id)
    decision = (signoff or {}).get("decision_json") or {}
    return {
        "signoff_id": signoff_id,
        "approved_at": decision.get("at"),
        "approved_by": decision.get("by"),
    }


def _script_approval(uow) -> dict | None:
    """The approving Signoff of the ``schedules_script_set`` being applied right now (writes are serialized), or None on a direct call.
    A script's rows are written by the script service, so there is no resource claim to find it by."""
    receipt = uow.connection.execute(
        "SELECT signoff_id FROM apply_receipts WHERE state = 'applying' AND signoff_id IS NOT NULL "
        "AND operation_name = 'schedules_script_set'").fetchone()
    if not receipt:
        return None
    signoff = uow.repository("signoffs", project_id=None).get(receipt["signoff_id"])
    decision = (signoff or {}).get("decision_json") or {}
    return {"signoff_id": receipt["signoff_id"], "approved_at": decision.get("at"), "approved_by": decision.get("by")}


def schedule_detail_view(row: dict) -> dict:
    return {
        "id": row["id"],
        "revision": row["revision"],
        "scope": row["scope"],
        "project_id": row["project_id"],
        "name": row["name"],
        "kind": row["action_kind"],
        "when": row["when_json"],
        "action": row["action_ref_json"],
        "status": row["status"],
        "paused_reason": row["paused_reason"],
        "paused_by": row["paused_by"],
        "occurrence_count": row["occurrence_count"],
        "next_at": row["next_at"],
        "last_slot": row["last_slot"],
        "approval": row["approval_json"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }


def _firing_view(firing: dict, connection) -> dict:
    produced = firing["produced_ref_json"]
    session_id = produced.get("session_id") if isinstance(produced, dict) else None
    row = session_store.get(connection, session_id) if session_id else None
    view = {
        "id": firing["id"],
        "schedule_id": firing["schedule_id"],
        "schedule_revision": firing["schedule_revision"],
        "slot": firing["slot"],
        "wall_slot": firing["wall_slot"],
        "fired_at": firing["fired_at"],
        "claim_outcome": firing["claim_outcome"],
        "skipped_count": firing["skipped_count"],
        "produced_ref": produced,
        "detail": firing["detail"],
    }
    run_ids = produced.get("routine_run_ids") if isinstance(produced, dict) else None
    if run_ids:
        marks = ",".join("?" for _ in run_ids)
        runs = [decode_row(item) for item in connection.execute(
            f"SELECT id,project_id,state,started_at,finished_at,cost_json FROM routine_runs WHERE id IN ({marks}) ORDER BY started_at,id",
            list(run_ids))]
        states = {item["state"] for item in runs}
        view["runs"] = [{"id": item["id"], "project_id": item["project_id"], "state": item["state"],
                         "started_at": item["started_at"], "finished_at": item["finished_at"],
                         "usd": (item["cost_json"] or {}).get("usd", 0)} for item in runs]
        view["usd"] = round(sum(item["usd"] for item in view["runs"]), 8)
        view["run_state"] = ("running" if states & {"queued", "running", "applying", "waiting_signoff", "cancel_requested"}
                             else "failed" if "failed" in states else "cancelled" if "cancelled" in states else "succeeded") if runs else None
    if row is not None:
        last = session_store.last_update(connection, row["id"])
        view["session"] = {
            "id": row["id"],
            "state": row["state"],
            "type": row["type"],
            "workflow": row["workflow_ref"],
            "title": row["title"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "end_reason": row["end_reason"],
            "last_update": None if last is None else {"kind": last["kind"], "text": last["text"][:500],
                                                      "created_at": last["created_at"]},
        }
    return view


class ScheduleOperations:
    """Host operations for the unified ``schedules`` store (session set, pause, remove, reads)."""

    def __init__(self, runtime, *, clock=utc_clock, runs: WorkflowRuns | None = None):
        self.runtime = runtime
        self.app = runtime.application
        self.clock = clock
        self.runs = runs or getattr(runtime, "workflow_runs", None) or WorkflowRuns(runtime, clock=clock)
        self.engine: Engine = self.runs.engine

    def register(self) -> ScheduleOperations:
        base = dict(
            scope_kinds=frozenset({"global"}),
            global_capability="read_global_context",
            resolve_namespace=lambda ctx, args: "global",
            exposure=frozenset({"mcp", "dashboard"}),
        )
        registry = self.runtime.registry
        # The shared tools (message set, snooze, dismiss, run now, pause, remove and the reads) also work in a project.
        shared = dict(base, scope_kinds=frozenset({"global", "project"}), resolve_namespace=self.namespace_of)
        # A schedule or reminder named by its id alone is found in its own project when the caller selected none.
        by_schedule = dict(locate_scope=RecordLookup(Family("schedules", "schedule_id", "schedules_get", "Schedule",
                                                            scope_argument=None, refuses_elsewhere=False)))
        by_reminder = dict(locate_scope=RecordLookup(Family("reminders", "reminder_id", "schedules_get", "Reminder",
                                                            scope_argument=None, refuses_elsewhere=False)))
        registry.register(OperationDescriptor(
            "schedules_session_set",
            schema({
                **GLOBAL,
                "schedule_id": IDENTITY,
                "expected_revision": {"type": "integer", "minimum": 1},
                "name": {"type": "string", "minLength": 1, "maxLength": 120},
                **START_PROPERTIES,
                "when": WHEN,
            }, ("title", "when")),
            description=DESCRIPTIONS["schedules_session_set"],
            effect_kind="records",
            supports_signoff=True,
            prepare=self.session_set_prepare,
            apply=self.session_set_apply,
            validate_targets=self.session_set_validate_targets,
            **base,
        ))
        registry.register(OperationDescriptor(
            "schedules_tasks_set",
            schema({**GLOBAL, "schedule_id": IDENTITY, "task_ids": TASK_IDS,
                    "expected_revision": {"type": "integer", "minimum": 1}}, ("schedule_id", "task_ids")),
            description=DESCRIPTIONS["schedules_tasks_set"], effect_kind="records", supports_signoff=False,
            prepare=self.tasks_set_prepare, apply=self.tasks_set_apply, **base,
        ))
        registry.register(OperationDescriptor(
            "schedules_message_set",
            schema({**SCOPE, "shape": {"enum": list(SHAPES)}, "schedule_id": IDENTITY,
                    "expected_revision": {"type": "integer", "minimum": 1},
                    "name": {"type": "string", "minLength": 1, "maxLength": 120},
                    "message": {"type": "string", "minLength": 1, "maxLength": 16000},
                    "recipients": {"type": "array", "minItems": 1, "maxItems": 500, "uniqueItems": True, "items": IDENTITY},
                    "target": {"enum": ["owner", "agent"]}, "recipient_id": IDENTITY,
                    "text": {"type": "string", "minLength": 1, "maxLength": 240},
                    "time_critical": {"type": "boolean"}, "linked_item": LINK,
                    "when": WHEN, "max_occurrences": {"type": "integer", "minimum": 1, "maximum": 100000},
                    "send_now": {"type": "boolean"}}, ()),
            description=DESCRIPTIONS["schedules_message_set"] + " " + LOCATED, effect_kind="records", supports_signoff=False,
            prepare=self.message_set_prepare, apply=self.message_set_apply,
            # A linked item names its record by type and id; its project is found from the id.
            complete_references=References(Ref(("linked_item",)), kinds={**KINDS, "signoff": reference_kind(self.app.signoffs)}),
            **shared, **by_schedule,
        ))
        registry.register(OperationDescriptor(
            "schedules_message_snooze",
            schema({**SCOPE, "reminder_id": IDENTITY, "until": {"type": "string", "format": "date-time"},
                    "occurrence_id": IDENTITY}, ("reminder_id", "until")),
            description=DESCRIPTIONS["schedules_message_snooze"], effect_kind="records", supports_signoff=False,
            prepare=self.snooze_prepare, apply=self.snooze_apply, **shared, **by_reminder,
        ))
        registry.register(OperationDescriptor(
            "schedules_message_dismiss",
            schema({**SCOPE, "reminder_id": IDENTITY, "occurrence_id": IDENTITY}, ("reminder_id",)),
            description=DESCRIPTIONS["schedules_message_dismiss"], effect_kind="records", supports_signoff=False,
            prepare=self.dismiss_prepare, apply=self.dismiss_apply, **shared, **by_reminder,
        ))
        registry.register(OperationDescriptor(
            "schedules_run_now", schema({**SCOPE, "schedule_id": IDENTITY}, ("schedule_id",)),
            description="Send a message schedule, or run a script schedule, now without changing its scheduled cursor (a script that "
                        "is running or queued is busy).", effect_kind="records",
            supports_signoff=False, prepare=self.run_now_prepare, apply=self.run_now_apply, **shared, **by_schedule,
        ))
        registry.register(OperationDescriptor(
            "schedules_script_set",
            schema({**SCOPE, "schedule_id": IDENTITY, "expected_revision": {"type": "integer", "minimum": 1},
                    **SCRIPT_PROPERTIES, "when": WHEN}, ()),
            description=DESCRIPTIONS["schedules_script_set"], effect_kind="records", supports_signoff=True,
            prepare=self.script_set_prepare, apply=self.script_set_apply, **shared, **by_schedule,
        ))
        registry.register(OperationDescriptor(
            "schedules_script_stop",
            schema({**SCOPE, "schedule_id": IDENTITY, "job_id": IDENTITY, "target_project_id": IDENTITY}, ("schedule_id", "job_id")),
            description=DESCRIPTIONS["schedules_script_stop"], effect_kind="records", supports_signoff=False,
            prepare=self.script_stop_prepare, apply=self.script_stop_apply, **shared, **by_schedule,
        ))
        registry.register(OperationDescriptor(
            "schedules_script_costs",
            schema({**SCOPE, "schedule_id": IDENTITY, "since": SINCE}),
            description=DESCRIPTIONS["schedules_script_costs"], effect_kind="read", supports_signoff=False,
            read=self.script_costs, **shared, **by_schedule,
        ))
        registry.register(OperationDescriptor(
            "schedules_preview",
            schema({**SCOPE, "when": WHEN, "after": {"type": "string", "format": "date-time"}}, ("when",)),
            description=DESCRIPTIONS["schedules_preview"], effect_kind="read", supports_signoff=False,
            read=self.preview, **shared,
        ))
        registry.register(OperationDescriptor(
            "schedules_pause",
            schema({
                **SCOPE,
                "schedule_id": IDENTITY,
                "paused": {"type": "boolean"},
                "reason": {"type": "string", "minLength": 1, "maxLength": 500},
            }, ("schedule_id", "paused")),
            description=DESCRIPTIONS["schedules_pause"],
            owner_reaches_archived=True,
            effect_kind="records",
            supports_signoff=False,
            prepare=self.pause_prepare,
            apply=self.pause_apply,
            **shared, **by_schedule,
        ))
        registry.register(OperationDescriptor(
            "schedules_remove",
            schema({
                **SCOPE,
                "schedule_id": IDENTITY,
                "reason": {"type": "string", "minLength": 1, "maxLength": 500},
            }, ("schedule_id",)),
            description=DESCRIPTIONS["schedules_remove"],
            owner_reaches_archived=True,
            effect_kind="records",
            supports_signoff=False,
            prepare=self.remove_prepare,
            apply=self.remove_apply,
            **shared, **by_schedule,
        ))
        registry.register(OperationDescriptor(
            "schedules_list",
            schema({
                **SCOPE,
                "kind": {"enum": list(ACTION_KINDS)},
                "status": {"enum": list(STATUSES)},
                "type": {"type": "string", "minLength": 2, "maxLength": 40},
                "shape": {"enum": list(SHAPES)},
                "recipient_id": IDENTITY,
                "due": {"type": "boolean"},
                "limit": LIMIT,
                "cursor": CURSOR,
            }),
            description=DESCRIPTIONS["schedules_list"],
            effect_kind="read",
            supports_signoff=False,
            read=self.list_schedules,
            **shared, **by_schedule,
        ))
        registry.register(OperationDescriptor(
            "schedules_get",
            schema({**SCOPE, "schedule_id": IDENTITY}, ("schedule_id",)),
            description=DESCRIPTIONS["schedules_get"],
            effect_kind="read",
            supports_signoff=False,
            read=self.get_schedule,
            **shared, **by_schedule,
        ))
        registry.register(OperationDescriptor(
            "schedules_history",
            schema({**SCOPE, "schedule_id": IDENTITY, "limit": LIMIT, "cursor": CURSOR, "runs": {"type": "boolean"},
                    "view": {"enum": ["recent", "hourly"]}, "since": SINCE}),
            description=DESCRIPTIONS["schedules_history"],
            effect_kind="read",
            supports_signoff=False,
            read=self.history,
            **shared, **by_schedule,
        ))
        return self

    def builder(self, ctx, name, args, title, *, scoped: bool = False) -> PlanBuilder:
        if scoped:  # the shared tools: the namespace and the affected scope are the selected project, or Global
            return PlanBuilder(ctx, name, args, title, clock=self.clock)
        return PlanBuilder(ctx, name, args, title, clock=self.clock, namespace="global", affected_scope={"kind": "global"})

    @staticmethod
    def namespace_of(ctx, args) -> str:
        return "project:" + ctx.project_id if ctx.project_id else "global"

    def now(self) -> str:
        return timestamp(self.clock)

    def watcher_reader(self, ctx, uow, args, *, reads: str):
        """The Watcher reads open reminders (its BRIEF checks that a promise is held): ``schedules_list`` with shape reminder and
        ``schedules_get`` on a reminder schedule, at Global, nothing more (no session schedules, broadcasts, scripts or history). Returns the refreshed context, or None when the caller
        is not the Watcher."""
        if ctx.principal_kind != "agent" or not is_watcher(uow.connection, ctx.principal_id):
            return None
        if ctx.project_id is not None or args.get("scope") == "project":
            raise DomainError("forbidden", "The Watcher reads reminders at Global only")
        ctx = access.at_global(self.app, ctx, uow)
        if reads == "list":
            if not (args.get("shape") == "reminder" and args.get("kind") in (None, "message")):
                raise DomainError("forbidden", "The Watcher reads reminder schedules only; name shape reminder")
        else:
            row = self.schedule(uow, args["schedule_id"])
            if row["action_kind"] != "message" or self.reminder_id_of(row) is None:
                raise DomainError("forbidden", "The Watcher reads reminder schedules only")
        return ctx

    def requester(self, ctx, uow, args=None):
        """The owner or Ordubashy in person at the scope of the call: Global, or the selected project (which the caller must
        reach). Returns the refreshed context and which of the two it is."""
        if args is not None:
            if args.get("scope") == "project" and ctx.project_id is None:
                raise DomainError("scope_required", "A project-scoped call requires a selected project")
        if ctx.project_id is None:
            return access.requester(self.app, ctx, uow)
        current = self.app.current_context(ctx, uow)
        self._reach(current)
        if is_active_installation_owner(uow, current.principal_id, current.principal_kind):
            return current, access.OWNER
        if current.principal_kind == "agent" and current.principal_id == configured_ordubashy(uow):
            return current, access.COORDINATOR
        raise DomainError("forbidden", "Schedules are managed by the owner and by Ordubashy")

    @staticmethod
    def _reach(ctx) -> None:
        if ctx.project_id is not None and ctx.project_id not in ctx.allowed_project_ids:
            raise DomainError("forbidden", "That project is not reachable by this caller")

    @staticmethod
    def schedule(uow, identity: str, *, action_kind: str | None = None, include_ended: bool = True) -> dict:
        # A lookup by id finds the row whatever its scope (migrated project-scoped rows included).
        scoped = uow.connection.execute(f"SELECT project_id FROM {SCHEDULES} WHERE id=?", (identity,)).fetchone()
        found = uow.repository(SCHEDULES, project_id=scoped["project_id"] if scoped else None).get(identity)
        if found is None or (action_kind is not None and found["action_kind"] != action_kind):
            raise DomainError("not_found", "No schedule has this id")
        if not include_ended and found["status"] == "ended":
            raise DomainError("not_found", "No schedule has this id")
        return found

    def row(self, ctx, uow, identity: str, *, action_kind: str | None = None, include_ended: bool = True,
            same_project: bool = True) -> dict:
        """One schedule by id, whatever its scope. From a project the call may name a message or script schedule (a session schedule
        is Global and never reached from a project), and a write may only name one of that project's. A Global script is the
        owner's (``manage_global_routines``) wherever it is named from."""
        found = self.schedule(uow, identity, action_kind=None if ctx.project_id is not None else action_kind,
                              include_ended=include_ended)
        self.script_gate(ctx, found, uow)
        if ctx.project_id is not None:
            if found["action_kind"] not in ("message", "script"):
                raise DomainError("validation_error", "Session schedules are Global; use the root route")
            if action_kind is not None and found["action_kind"] != action_kind:
                raise DomainError("not_found", "No schedule has this id")
            if same_project and found["project_id"] != ctx.project_id:
                raise DomainError("not_found", "No schedule has this id")
        return found

    @staticmethod
    def script_gate(ctx, row: dict, uow=None) -> None:
        """A Global script is kept by whoever holds ``manage_global_routines`` (today the owner); a project script is reached
        like a message schedule of that project."""
        if row["action_kind"] != "script":
            return
        if row["project_id"] is None:
            if GLOBAL_SCRIPTS not in ctx.global_capabilities:
                raise DomainError("forbidden", "Global script schedules need the manage_global_routines capability")
        elif row["project_id"] not in ctx.allowed_project_ids:
            # The installation owner still keeps and releases a script whose project is archived (an archived project is not in
            # anyone's allowed set); nobody else reaches it.
            if not (uow is not None and is_archived_project(uow.connection, row["project_id"])
                    and is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind)):
                raise DomainError("forbidden", "That project is not reachable by this caller")

    @staticmethod
    def archived_only_from_global(ctx, row: dict, uow) -> None:
        """From Global the owner reaches a project's schedule to change it only while that project is archived (the one case the
        engine lets through); a schedule of an active project is refused as it always was."""
        if ctx.project_id is None and row["project_id"] is not None and not is_archived_project(uow.connection, row["project_id"]):
            raise DomainError("invalid_plan", "Project content requires a separate project-owned proposal")

    def script_writer(self, ctx, uow, args=None):
        """The owner or Ordubashy at the call's scope; a Global script also needs ``manage_global_routines``."""
        ctx, kind = self.requester(ctx, uow, args)
        if ctx.project_id is None and GLOBAL_SCRIPTS not in ctx.global_capabilities:
            raise DomainError("forbidden", "Global script schedules need the manage_global_routines capability")
        return ctx, kind

    # ----- schedules_script_set ---------------------------------------------------------------------------------------

    @staticmethod
    def _script_target_text(target: str) -> str:
        return SCRIPT_TARGETS.get(target, target)

    def _script_inputs(self, ctx, args, options, uow):
        """Validate a script create or edit; returns ``(before, definition, when)``. Runs at prepare and again at apply."""
        before = view = None
        if args.get("schedule_id"):
            before = self.row(ctx, uow, args["schedule_id"], action_kind="script")
            if before["status"] == "ended":
                raise DomainError("invalid_transition", "An ended script schedule cannot be changed")
            expected = args["expected_revision"] if args.get("expected_revision") is not None else options.expected_revision
            require_revision(before, expected)
            view = script_adapter.routine_view(self.runtime, uow, ctx, before)
        else:
            if is_archived_project(uow.connection, ctx.project_id) if ctx.project_id else False:
                raise DomainError("validation_error", "An archived project takes no new schedules")
            for key in ("name", "program", "when"):
                if not args.get(key):
                    raise DomainError("validation_error", f"A new script schedule requires {key}")
        definition = {}
        if view is not None:
            definition.update(name=before["name"], program=view.get("program"), arguments=view.get("arguments_json", view.get("arguments")),
                              target=view.get("target"), timeout_seconds=view.get("timeout_seconds"), why=view.get("why", ""))
        definition.update({key: args[key] for key in SCRIPT_FIELDS if args.get(key) is not None})
        definition.setdefault("arguments", {})
        definition.setdefault("target", "project" if ctx.project_id else "root")
        if definition.get("timeout_seconds") is None:
            definition.pop("timeout_seconds", None)
        when = None
        if args.get("when") is not None:
            raw = dict(args["when"])
            if raw.get("kind") != "cron":
                raise DomainError("validation_error", "A script schedule runs on a cron: when.kind must be cron")
            stored = (before or {}).get("when_json") or {}
            if before is not None and raw.get("cron") == stored.get("cron") and (raw.get("timezone") or stored.get("timezone")) == stored.get("timezone"):
                when = None  # the time is unchanged: no retime, so the cursor stays
            else:
                if stored.get("timezone") and not raw.get("timezone"):
                    raw["timezone"] = stored["timezone"]
                when = normalize_when(raw, self.clock(), str(self.runs.zone))
                if when.get("max_occurrences") is not None:
                    raise DomainError("validation_error", "A script schedule takes no max_occurrences")
        script_adapter.check(self.runtime, uow, ctx, definition, when, before["id"] if before else None)
        return before, definition, when

    def script_set_prepare(self, ctx, args, options, uow):
        ctx, _ = self.script_writer(ctx, uow, args)
        before, definition, when = self._script_inputs(ctx, args, options, uow)
        shown = when or (before or {}).get("when_json") or {}
        name = definition["name"]
        builder = self.builder(ctx, "schedules_script_set", args, f"{'Replace' if before else 'Create'} script schedule: {name}",
                               scoped=True)
        owner_zone = str(self.runs.zone)
        slots = preview_slots(shown, self.clock(), owner_zone, immediate_text="") if shown else []
        slots = [slot for slot in slots if slot]
        builder.effects.extend([
            f"Program: {definition['program']} (a registered background program, never a shell command)",
            f"Arguments: {json.dumps(definition.get('arguments') or {}, sort_keys=True)}",
            f"Target: {self._script_target_text(definition['target'])}",
            f"When: {_when_in_words(shown)}; next in {owner_zone}: {', '.join(slots) if slots else 'none scheduled'}",
            "A new or changed time never runs at once; each run is a background job with its own cost.",
        ])
        if definition.get("why"):
            builder.effects.append(f"Why: {definition['why']}")
        if before is not None:
            builder.expect(ref(SCHEDULES, before["id"], before["project_id"], tables=builder.tables), before)
        return builder.build()

    def script_set_apply(self, ctx, plan, uow):
        ctx, _ = self.script_writer(ctx, uow)
        args = plain(plan.arguments)
        from qorqut_operations.contracts import InvocationOptions
        before, definition, when = self._script_inputs(ctx, args, InvocationOptions(), uow) if not args.get("schedule_id") else \
            self._script_inputs(ctx, args, InvocationOptions(expected_revision=self._current_revision(uow, args["schedule_id"])), uow)
        approval = _script_approval(uow)
        now = self.clock()
        if before is not None:
            script_adapter.edit(self.runtime, uow, ctx, before["id"], definition, when, before["revision"], now=now)
            identity = before["id"]
        else:
            identity = script_adapter.create(self.runtime, uow, ctx, definition, when, now=now)
        row = self.schedule(uow, identity, action_kind="script")
        row = uow.repository(SCHEDULES, project_id=row["project_id"]).update(
            identity, {"approval_json": approval, "updated_by": ctx.principal_id, "updated_at": self.now()},
            expected_revision=row["revision"])
        return {"schedule": self.detail(uow, row, ctx)}

    def _current_revision(self, uow, identity: str) -> int:
        return self.schedule(uow, identity, action_kind="script")["revision"]

    # ----- schedules_script_stop and costs ----------------------------------------------------------------------------

    def script_stop_prepare(self, ctx, args, options, uow):
        ctx, _ = self.script_writer(ctx, uow, args)
        row = self.row(ctx, uow, args["schedule_id"], action_kind="script")
        builder = self.builder(ctx, "schedules_script_stop", args, f"Stop a run of: {row['name']}", scoped=True)
        builder.expect(ref(SCHEDULES, row["id"], row["project_id"], tables=builder.tables), row)
        return builder.build()

    def script_stop_apply(self, ctx, plan, uow):
        ctx, _ = self.script_writer(ctx, uow)
        args = plain(plan.arguments)
        row = self.row(ctx, uow, args["schedule_id"], action_kind="script")
        result = script_adapter.stop(self.runtime, uow, ctx, row["id"], args["job_id"], args.get("target_project_id"))
        return {"schedule": self.detail(uow, row, ctx), **(result if isinstance(result, dict) else {})}

    def script_costs(self, ctx, args, options, uow):
        ctx, _ = self.script_writer(ctx, uow, args)
        scope = "global" if ctx.project_id is None else "project"
        if args.get("schedule_id"):
            self.row(ctx, uow, args["schedule_id"], action_kind="script", same_project=False)
        call = {"scope": scope, **{key: args[key] for key in ("since",) if args.get(key)}}
        if args.get("schedule_id"):
            call["routine_id"] = args["schedule_id"]
        return script_adapter.costs(self.runtime, uow, ctx, call)

    # ----- schedules_preview ------------------------------------------------------------------------------------------

    def preview(self, ctx, args, options, uow):
        ctx, _ = self.requester(ctx, uow, {})
        now = self.clock()
        try:
            after = instant(args["after"]) if args.get("after") else now
        except (RoutineError, ValueError) as error:
            raise DomainError("validation_error", str(error)) from None
        raw = dict(args["when"])
        if raw.get("kind") == "once":
            when = normalize_when(raw, after, str(self.runs.zone))
        else:
            when = normalize_when(raw, now, str(self.runs.zone))
        tz_name = when["timezone"]
        display = _zone_or_error(tz_name)
        found: list[datetime] = []
        kind = when["kind"]
        try:
            if kind == "once":
                found = [instant(when["at"])]
            elif kind == "cron":
                cursor = after
                for _ in range(PREVIEW_COUNT):
                    cursor = next_non_fold_slot(when["cron"], cursor, tz_name)
                    found.append(cursor)
            else:
                period = interval_period(when)
                cursor = instant(when["at"]) if when.get("at") else after + period
                while cursor <= after:
                    cursor += period
                for _ in range(PREVIEW_COUNT):
                    found.append(cursor)
                    cursor += period
        except RoutineError as error:
            raise DomainError("validation_error", str(error)) from None
        return {"slots": [{"utc": stamp(slot), "local": slot.astimezone(display).isoformat()} for slot in found], "timezone": tz_name}

    # ----- schedules_session_set --------------------------------------------------------------------------------------

    def _manager(self, uow) -> str:
        manager = configured_ordubashy(uow)
        if not manager:
            raise DomainError("validation_error", "There is no Ordubashy to manage the sessions of this schedule")
        return manager

    @staticmethod
    def _start_of(args: dict) -> dict:
        """The saved start: the ``sessions_start`` arguments the call gave, nothing else."""
        return {key: args[key] for key in START_FIELDS if args.get(key) is not None}

    def _compose(self, uow, action: dict, *, check_workflow: bool) -> dict:
        sessions = getattr(self.runtime, "sessions", None)
        if sessions is None:
            raise DomainError("operation_unavailable", "Sessions are not available")
        manager = self._manager(uow)
        selection = sessions.manager_selection(uow.connection, manager) if check_workflow else False
        # ``compose`` validates the profile's ``agent_id`` as a UUID when a resolver is present; this preview id is never saved.
        return sessions.compose(uow.connection, manager, action, new_id(), workflow_selection=selection)

    def session_set_prepare(self, ctx, args, options, uow):
        ctx, _ = access.requester(self.app, ctx, uow)
        owner_zone = str(self.runs.zone)
        now_dt = self.clock()
        when = normalize_when(args["when"], now_dt, owner_zone)

        before = None
        if args.get("schedule_id"):
            before = self.schedule(uow, args["schedule_id"], action_kind="session", include_ended=False)
            expected = (args["expected_revision"] if args.get("expected_revision") is not None else options.expected_revision)
            require_revision(before, expected)
        identity = before["id"] if before else new_id()
        action = self._start_of(args)
        if action.get("public_act"):
            action["public_act"] = self.runtime.sessions.acts.saved_start(ctx, action["public_act"], uow)
        linked = (before["action_ref_json"].get("task_ids") or []) if before else []
        task_ids = list(dict.fromkeys(action.pop("task_ids", linked)))
        if task_ids:
            action["task_ids"] = task_ids

        # ``prepare`` runs inside a WAL read unit (no SQLite write lock held), so taking the catalog's shared
        # authoring lock here does not block catalog writers or invert write-transaction lock order.
        composed = self._compose(uow, action, check_workflow=True)
        tasks = _task_words(self._linkable(ctx, uow, task_ids, linked))
        description = ""
        if action.get("workflow"):
            selection = self.runtime.sessions.manager_selection(uow.connection, self._manager(uow))
            description = (self.engine.definition(action["workflow"], selection).get("description") or "").strip()

        name = (args.get("name") or "").strip() or (before["name"] if before else action["title"])
        now_iso = self.now()
        title = f"{'Replace' if before else 'Create'} session schedule: {name}"
        builder = self.builder(ctx, "schedules_session_set", args, title)
        values = {
            "name": name,
            "when_json": when,
            # Timing belongs to the engine: leave next_at and last_slot NULL until the engine schedules the first slot.
            "next_at": None,
            "last_slot": None,
            "action_ref_json": action,
            "status": "active",
            "paused_reason": None,
            "paused_by": None,
            "approval_json": None,
            "updated_by": ctx.principal_id,
            "updated_at": now_iso,
        }
        if before is None:
            values.update(
                id=identity,
                scope="global",
                project_id=None,
                created_by=ctx.principal_id,
                created_at=now_iso,
                occurrence_count=0,
                action_kind="session",
                legacy_ref=None,
            )
        builder.effects.extend(_preview_effects(name=name, action=action, composed=composed, description=description, when=when,
                                                now=now_dt, owner_zone=owner_zone, before=before, tasks=tasks))
        builder.record(SCHEDULES, identity, before, values, label=f"Session schedule: {name}",
                       project_id=before["project_id"] if before else None)
        if before is None:
            # Show a clean creation summary instead of raw DB columns (and keep random identity out of preview_json).
            resource = PreviewResource("session_schedule", "new", "Session schedule")
            raw_fields = (
                ("workflow", action.get("workflow")),
                ("type", composed["type"]),
                ("toolkits", composed["toolkits"]),
                ("client", composed["client"]),
                ("model", composed["model"]),
                ("effort", composed["effort"]),
                ("arguments", action.get("arguments")),
                ("tasks", tasks),
                ("when", _when_in_words(when)),
                ("public_act", (action.get("public_act") or {}).get("what")),
                ("brief", action.get("brief") or ""),
            )
            builder.resources[-1] = resource
            builder.previews[-1] = StructuredPreview(
                resource, tuple(FieldChange(path, None, value) for path, value in raw_fields if value))
        return builder.build()

    def session_set_validate_targets(self, ctx, plan, uow):
        """Re-check DB-visible targets at approval inside Signoff's write transaction (no catalog lock)."""
        change = plan.changes[0]
        values = plain(change.values)
        when = values["when_json"]
        self._compose(uow, values["action_ref_json"], check_workflow=False)
        if when["kind"] == "once" and instant(when["at"]) <= self.clock():
            raise DomainError("revision_conflict", "time has passed")
        if change.action == "update":
            current = uow.repository(SCHEDULES, project_id=None).get(change.resource.resource_id)
            if current is None or current["status"] == "ended":
                raise DomainError("revision_conflict", "Schedule no longer exists or has ended")

    def session_set_apply(self, ctx, plan, uow):
        reader, _ = access.requester(self.app, ctx, uow)
        change = plan.changes[0]
        approval = _approval_from_uow(uow, plan, change.resource.resource_id)
        updated_plan = replace(
            plan,
            changes=(replace(change, values={**plain(change.values), "approval_json": approval}),),
        )
        return {"schedule": self.detail(uow, apply_records(ctx, updated_plan, uow)[0], reader)}

    # ----- schedules_tasks_set ----------------------------------------------------------------------------------------

    def _linkable(self, ctx, uow, task_ids: list, linked: list) -> list[dict]:
        """``task_ids`` as the caller may see them. A newly linked one must be a Task the caller can read; the ones already linked
        stay, whatever became of them."""
        shown = task_context.named(self.runtime, ctx, uow, task_ids)
        for item in shown:
            if item.get("readable") is False and item["id"] not in linked:
                raise DomainError("validation_error", f"No Task {item['id']}")
        return shown

    def tasks_set_prepare(self, ctx, args, options, uow):
        """Only the links: the saved start, the timing, the status and the approval stay as they are."""
        ctx, _ = access.requester(self.app, ctx, uow)
        before = self.schedule(uow, args["schedule_id"], action_kind="session", include_ended=False)
        require_revision(before, args["expected_revision"] if args.get("expected_revision") is not None else options.expected_revision)
        task_ids = list(dict.fromkeys(args["task_ids"]))
        self._linkable(ctx, uow, task_ids, before["action_ref_json"].get("task_ids") or [])
        action = {key: value for key, value in before["action_ref_json"].items() if key != "task_ids"}
        if task_ids:
            action["task_ids"] = task_ids
        builder = self.builder(ctx, "schedules_tasks_set", args, f"Set the Tasks of session schedule: {before['name']}")
        builder.record(SCHEDULES, before["id"], before,
                       {"action_ref_json": action, "updated_by": ctx.principal_id, "updated_at": builder.at},
                       label=f"Session schedule: {before['name']}", project_id=before["project_id"])
        return builder.build()

    def tasks_set_apply(self, ctx, plan, uow):
        reader, _ = access.requester(self.app, ctx, uow)
        return {"schedule": self.detail(uow, apply_records(ctx, plan, uow)[0], reader)}

    def _broadcast_prepare(self, ctx, args, options, uow):
        ctx, _ = self.requester(ctx, uow, args)
        owner_zone = str(self.runs.zone)
        broadcasts = self.runtime.broadcasts
        broadcasts._current_sender(ctx, uow)
        if not args["name"].strip() or not args["message"].strip():
            raise DomainError("validation_error", "Enter a message and name")
        before = None
        if args.get("schedule_id"):
            before = self.row(ctx, uow, args["schedule_id"], action_kind="message")
            if before["status"] == "ended":
                raise DomainError("invalid_transition", "Ended schedules cannot be changed or sent")
            require_revision(before, args.get("expected_revision") if args.get("expected_revision") is not None else options.expected_revision)
        project = before["project_id"] if before else ctx.project_id
        if project is not None and not before and is_archived_project(uow.connection, project):
            raise DomainError("validation_error", "An archived project takes no new schedules")
        recipients = []
        for identity in args["recipients"]:
            if broadcasts._role(identity, uow) == "session":
                raise DomainError("validation_error", "Sessions cannot receive scheduled messages")
            recipients.append(broadcasts._authorized_recipient(ctx, identity, project, uow))
        if len({r["agent_id"] for r in recipients}) != len(recipients):
            raise DomainError("validation_error", "Recipients must be unique")
        raw = dict(args["when"])
        maximum = args.get("max_occurrences", raw.get("max_occurrences"))
        if maximum is not None and before and maximum < before["occurrence_count"]:
            raise DomainError("validation_error", "max occurrences cannot be below completed scheduled occurrences")
        if maximum is not None and raw.get("kind") != "once":
            raw["max_occurrences"] = maximum
        # The broadcast contract permits an already-past once time; it fires on the next engine pass.
        if raw.get("kind") == "once":
            raw.pop("max_occurrences", None)
            try:
                at = instant(raw["at"])
                when = normalize_when(raw, min(self.clock(), at.replace(microsecond=0)) - timedelta(seconds=1), owner_zone)
            except (KeyError, RoutineError, ValueError) as error:
                raise DomainError("validation_error", f"Invalid once time: {error}") from None
        else:
            when = normalize_when(raw, self.clock(), owner_zone)
        if maximum is not None and raw.get("kind") == "once":
            when["max_occurrences"] = maximum
        identity = before["id"] if before else new_id()
        builder = self.builder(ctx, "schedules_message_set", args, f"Message schedule: {args['name']}", scoped=True)
        values = {"name": args["name"], "when_json": when, "next_at": None, "last_slot": None,
                  "action_ref_json": {"broadcast_id": identity}, "updated_by": ctx.principal_id, "updated_at": builder.at}
        if not before:
            values.update(id=identity, scope="project" if project else "global", project_id=project, created_by=ctx.principal_id,
                          created_at=builder.at,
                          occurrence_count=0, action_kind="message", legacy_ref=None, status="active",
                          paused_reason=None, paused_by=None, approval_json=None)
        builder.record(SCHEDULES, identity, before, values, project_id=project)
        # Payload is written in the same unit by apply; the schedule record binds the edit revision.
        return builder.build()

    def _broadcast_apply(self, ctx, plan, uow):
        ctx, _ = self.requester(ctx, uow)
        args = plain(plan.arguments)
        broadcasts = self.runtime.broadcasts
        broadcasts._current_sender(ctx, uow)
        row = apply_records(ctx, plan, uow)[0]
        recipients = []
        for identity in args["recipients"]:
            if broadcasts._role(identity, uow) == "session":
                raise DomainError("validation_error", "Sessions cannot receive scheduled messages")
            recipients.append(broadcasts._authorized_recipient(ctx, identity, row["project_id"], uow))
        uow.connection.execute(
            "INSERT INTO broadcasts(id,project_id,sender_id,created_by,delivery,message,recipients_json,created_at) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET sender_id=excluded.sender_id, delivery=excluded.delivery, "
            "message=excluded.message, recipients_json=excluded.recipients_json",
            (row["id"], row["project_id"], ctx.principal_id, row["created_by"], "inbox", args["message"], json.dumps(recipients), row["created_at"]))
        if args.get("send_now"):
            self._manual_firing(row, uow)
        return {"schedule": self.detail(uow, row)}

    # ----- schedules_message_set: one tool, two shapes ----------------------------------------------------------------

    def message_set_prepare(self, ctx, args, options, uow):
        if args.get("shape", "broadcast") == "reminder":
            return self._reminder_prepare(ctx, args, options, uow)
        self._shape_fields(args, "broadcast", REMINDER_FIELDS)
        if not isinstance(args.get("when"), dict):
            raise DomainError("validation_error", "A broadcast message schedule requires when")
        for key in ("name", "message", "recipients"):
            if args.get(key) in (None, "", []):
                raise DomainError("validation_error", f"A broadcast message schedule requires {key}")
        return self._broadcast_prepare(ctx, args, options, uow)

    def message_set_apply(self, ctx, plan, uow):
        if plain(plan.arguments).get("shape", "broadcast") == "reminder":
            return self._reminder_apply(ctx, plan, uow)
        return self._broadcast_apply(ctx, plan, uow)

    @staticmethod
    def _shape_fields(args: dict, shape: str, foreign: tuple) -> None:
        extra = [key for key in foreign if args.get(key) is not None]
        if extra:
            raise DomainError("validation_error", f"shape {shape} does not take {', '.join(extra)}")

    def reminders(self):
        """The reminder service (``runtime.reminders``): create, edit, snooze, dismiss, cancel, called inside the caller's write unit."""
        return self.runtime.reminders

    @staticmethod
    def reminder_id_of(row: dict) -> str | None:
        ref = row.get("action_ref_json")
        return ref.get("reminder_id") if isinstance(ref, dict) else None

    def _reminder_recipient(self, uow, identity: str) -> None:
        data = active_global(uow.connection, identity)
        if data and data["role"]["id"] == SESSION_ROLE:
            raise DomainError("validation_error", "Sessions cannot receive scheduled messages")
        if is_watcher(uow.connection, identity):
            raise DomainError("validation_error", WATCHER_REFUSAL)

    def _reminder_when(self, raw: dict) -> dict:
        if raw.get("kind") not in ("once", "cron") or raw.get("max_occurrences") is not None:
            raise DomainError("validation_error", "A reminder repeats by cron or happens once at a time; it takes no interval or max_occurrences")
        return normalize_when(dict(raw), self.clock(), str(self.runs.zone))

    def _reminder_checks(self, ctx, args, uow, before):
        """Validate a reminder create or edit; returns ``(payload, when)`` for the service. Runs at prepare and again at apply."""
        self._shape_fields(args, "reminder", BROADCAST_FIELDS)
        target = args.get("target") or (before["action_ref_json"].get("target") if before else None)
        if target not in ("owner", "agent"):
            raise DomainError("validation_error", "A reminder requires target: owner or agent")
        if before is None and not (args.get("text") or "").strip():
            raise DomainError("validation_error", "A reminder requires text")
        payload = {}
        for key in ("text", "time_critical", "linked_item"):
            if key in args:
                payload[key] = args[key].strip() if key == "text" else args[key]
        if target == "owner":
            if args.get("recipient_id"):
                raise DomainError("validation_error", "A reminder for the owner takes no recipient_id")
            installation = uow.connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
            if installation is None:
                raise DomainError("validation_error", "This installation has no owner to remind")
            payload["recipient_id"] = installation["owner_principal_id"]
        else:
            recipient = args.get("recipient_id")
            if recipient is None and before is None:
                # A new reminder for an agent that names no one is for the calling agent itself (Ordubashy cannot know his own id
                # in a prompt); the owner is not an agent and must name one. The recipient checks below still apply.
                if ctx.principal_kind != "agent":
                    raise DomainError("validation_error", "A reminder for an agent requires recipient_id")
                recipient = ctx.principal_id
            if recipient is not None:
                self._reminder_recipient(uow, recipient)
                payload["recipient_id"] = recipient
        raw = args.get("when")
        if raw is None:
            if before is None:
                raise DomainError("validation_error", "A new reminder requires when")
            return payload, None  # an edit that keeps its time
        stored = (before or {}).get("when_json") or {}
        if (before is not None and raw.get("kind") == "once" and stored.get("kind") == "once" and isinstance(raw.get("at"), str)
                and self._same_instant(raw["at"], stored.get("at"))):
            return payload, {"kind": "once", "at": raw["at"]}  # the stored time again: no retime, so no future check
        return payload, self._reminder_when(raw)

    @staticmethod
    def _same_instant(left, right) -> bool:
        try:
            return instant(left) == instant(right)
        except (RoutineError, ValueError, TypeError):
            return False

    def _reminder_prepare(self, ctx, args, options, uow):
        ctx, _ = self.requester(ctx, uow, args)
        before = None
        if args.get("schedule_id"):
            before = self.row(ctx, uow, args["schedule_id"], action_kind="message")
            if self.reminder_id_of(before) is None:
                raise DomainError("validation_error", "This schedule is a broadcast; use shape broadcast to edit it")
            if before["status"] == "ended":
                raise DomainError("invalid_transition", "Ended reminders cannot be changed")
            expected = args.get("expected_revision") if args.get("expected_revision") is not None else options.expected_revision
            require_revision(before, expected)
        if before is None and ctx.project_id is not None and is_archived_project(uow.connection, ctx.project_id):
            raise DomainError("validation_error", "An archived project takes no new schedules")
        self._reminder_checks(ctx, args, uow, before)
        text = (args.get("text") or "").strip()
        return self.builder(ctx, "schedules_message_set", args, f"Reminder: {text[:80] or (before or {}).get('name', '')}", scoped=True).build()

    def _reminder_apply(self, ctx, plan, uow):
        ctx, _ = self.requester(ctx, uow)
        args = plain(plan.arguments)
        service = self.reminders()
        if args.get("schedule_id"):
            before = self.row(ctx, uow, args["schedule_id"], action_kind="message")
            reminder_id = self.reminder_id_of(before)
            if reminder_id is None or before["status"] == "ended":
                raise DomainError("invalid_transition", "This reminder cannot be changed")
            payload, when = self._reminder_checks(ctx, args, uow, before)
            expected = args.get("expected_revision") if args.get("expected_revision") is not None else before["revision"]
            service.edit(uow, ctx, reminder_id, payload, when, expected)
        else:
            payload, when = self._reminder_checks(ctx, args, uow, None)
            reminder_id = service.create(uow, ctx, {**payload, "id": new_id()}, when)
        return {"schedule": self.detail(uow, self.schedule(uow, reminder_id, action_kind="message"))}

    # ----- snooze and dismiss ---------------------------------------------------------------------------------------

    def _reminder_actor(self, ctx, uow, reminder_id: str):
        """The refreshed caller and the schedule row: the recipient, Ordubashy or the owner; nobody else sees it."""
        ctx = self.app.current_context(ctx, uow)
        self._reach(ctx)
        row = self.row(ctx, uow, reminder_id, action_kind="message")
        if self.reminder_id_of(row) is None:
            raise DomainError("not_found", "No such reminder")
        owner = is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind)
        coordinator = ctx.principal_kind == "agent" and ctx.principal_id == configured_ordubashy(uow)
        if not (owner or coordinator):
            stored = uow.connection.execute("SELECT recipient_id FROM reminders WHERE id=?", (reminder_id,)).fetchone()
            if ctx.principal_kind != "agent" or stored is None or stored["recipient_id"] != ctx.principal_id:
                raise DomainError("not_found", "No such reminder")
            data = active_global(uow.connection, ctx.principal_id)
            if (data and data["role"]["id"] == SESSION_ROLE) or is_watcher(uow.connection, ctx.principal_id):
                raise DomainError("forbidden", "Sessions and the Watcher do not receive reminders")
        if row["status"] == "ended":
            raise DomainError("invalid_transition", "This reminder is already finished")
        return ctx, row

    def _until(self, raw: str) -> str:
        try:
            target = instant(raw)
        except (RoutineError, ValueError) as error:
            raise DomainError("validation_error", f"Invalid snooze time: {error}") from None
        if target <= self.clock():
            raise DomainError("validation_error", "Choose a time in the future")
        return stamp(target)

    def snooze_prepare(self, ctx, args, options, uow):
        ctx, row = self._reminder_actor(ctx, uow, args["reminder_id"])
        self._until(args["until"])
        return self.builder(ctx, "schedules_message_snooze", args, f"Snooze reminder: {row['name']}", scoped=True).build()

    def snooze_apply(self, ctx, plan, uow):
        args = plain(plan.arguments)
        ctx, row = self._reminder_actor(ctx, uow, args["reminder_id"])
        self.reminders().snooze(uow, ctx, args["reminder_id"], self._until(args["until"]),
                              occurrence_id=args.get("occurrence_id"))
        return {"schedule": self.detail(uow, self.schedule(uow, args["reminder_id"], action_kind="message"))}

    def dismiss_prepare(self, ctx, args, options, uow):
        ctx, row = self._reminder_actor(ctx, uow, args["reminder_id"])
        return self.builder(ctx, "schedules_message_dismiss", args, f"Dismiss reminder: {row['name']}", scoped=True).build()

    def dismiss_apply(self, ctx, plan, uow):
        args = plain(plan.arguments)
        ctx, row = self._reminder_actor(ctx, uow, args["reminder_id"])
        self.reminders().dismiss(uow, ctx, args["reminder_id"], occurrence_id=args.get("occurrence_id"))
        return {"schedule": self.detail(uow, self.schedule(uow, args["reminder_id"], action_kind="message"))}

    def detail(self, uow, row: dict, ctx=None, memo=None) -> dict:
        """The schedule view; a reminder schedule also carries its reminder payload. Its ``state`` is the reminder service's own
        derivation (scheduled, due, paused, dismissed, cancelled). With the reading caller's ``ctx`` the linked item is shown, with its
        label, only while that caller can read it now; otherwise ``linked_item`` is null and ``link_available`` false."""
        view = schedule_detail_view(row)
        if row["action_kind"] == "session" and ctx is not None and row["action_ref_json"].get("task_ids"):
            view["tasks"] = task_context.named(self.runtime, ctx, uow, row["action_ref_json"]["task_ids"])
        if row["action_kind"] == "script" and ctx is not None:
            view["routine"] = script_adapter.routine_view(self.runtime, uow, ctx, row)
        reminder_id = self.reminder_id_of(row) if row["action_kind"] == "message" else None
        if reminder_id is not None:
            stored = uow.connection.execute(
                "SELECT recipient_id,creator_id,project_id,text,time_critical,linked_item_json,due_at,current_occurrence_id "
                "FROM reminders WHERE id=?", (reminder_id,)).fetchone()
            if stored is not None:
                view["reminder"] = {
                    "reminder_id": reminder_id, "target": row["action_ref_json"].get("target"),
                    "recipient_id": stored["recipient_id"], "creator_id": stored["creator_id"],
                    "project_id": stored["project_id"], "text": stored["text"], "time_critical": bool(stored["time_critical"]),
                    "linked_item": json.loads(stored["linked_item_json"]) if stored["linked_item_json"] else None,
                    "due": stored["current_occurrence_id"] is not None, "due_at": stored["due_at"],
                    "occurrence_id": stored["current_occurrence_id"]}
                loaded = self.reminders().load(uow, reminder_id)
                if loaded is not None:
                    view["reminder"]["state"] = loaded["state"]
                    if ctx is not None:
                        seen = self.reminders().view(ctx, loaded, uow, memo if memo is not None else self.reminders().memo())
                        view["reminder"]["linked_item"] = seen["linked_item"]
                        view["reminder"]["link_available"] = seen["link_available"]
                # What the owner needs to know about a reminder that cannot reach its recipient (as the reminder view said before).
                if row["status"] != "ended":
                    installation = uow.connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
                    selection = getattr(self.runtime, "selection", None)
                    if (installation and stored["recipient_id"] == installation["owner_principal_id"] and selection is not None
                            and selection.owner_transport() is None):
                        view["reminder"]["notification_delivery"] = {"state": "unavailable", "reason": "owner_transport_not_installed"}
                    if is_watcher(uow.connection, stored["recipient_id"]):
                        view["reminder"]["notification_delivery"] = {"state": "undelivered", "reason": WATCHER_REFUSAL}
        return view

    @staticmethod
    def _refuse_removed_input(uow, row):
        found = uow.connection.execute("SELECT delivery FROM broadcasts WHERE id=?", (row["id"],)).fetchone()
        if found is not None and found["delivery"] == "input":
            raise DomainError("validation_error", "scheduled terminal input was removed; this schedule can no longer run")

    def _manual_firing(self, row, uow):
        from qorqut_operations.inbox.dispatch import insert_pending_deliveries
        payload = decode_row(uow.connection.execute("SELECT * FROM broadcasts WHERE id=?", (row["id"],)).fetchone())
        if payload["delivery"] == "input":
            raise DomainError("validation_error", "scheduled terminal input was removed; this schedule can no longer run")
        now = self.now()
        occurrence = insert_pending_deliveries(uow.connection, broadcast_id=row["id"], sender_id=payload["sender_id"],
            delivery=payload["delivery"], message=payload["message"], project_id=payload["project_id"],
            recipients=payload["recipients_json"], trigger="manual", scheduled_at=now, created_at=now)
        uow.connection.execute("INSERT INTO schedule_firings(id,schedule_id,schedule_revision,slot,wall_slot,fired_at,claim_outcome,skipped_count,produced_ref_json,detail) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (new_id(), row["id"], row["revision"], now, None, now, "claimed", 0,
             json.dumps({"broadcast_id": row["id"], "occurrence": occurrence}), "manual"))
        return occurrence

    def run_now_prepare(self, ctx, args, options, uow):
        ctx, _ = self.requester(ctx, uow, args)
        found = self.row(ctx, uow, args["schedule_id"])
        if found["action_kind"] == "script":
            return self._script_run_now_prepare(ctx, args, found)
        self.runtime.broadcasts._current_sender(ctx, uow)
        row = self.row(ctx, uow, args["schedule_id"], action_kind="message")
        if self.reminder_id_of(row) is not None:
            raise DomainError("validation_error", "A reminder cannot be sent now; snooze or edit it instead")
        if row["status"] == "ended":
            raise DomainError("invalid_transition", "Ended schedules cannot be changed or sent")
        self._refuse_removed_input(uow, row)
        builder = self.builder(ctx, "schedules_run_now", args, f"Send now: {row['name']}", scoped=True)
        builder.expect(ref(SCHEDULES, row['id'], row['project_id'], tables=builder.tables), row)
        return builder.build()

    def _script_run_now_prepare(self, ctx, args, row):
        if row["status"] == "ended":
            raise DomainError("invalid_transition", "Ended schedules cannot be changed or run")
        builder = self.builder(ctx, "schedules_run_now", args, f"Run now: {row['name']}", scoped=True)
        builder.expect(ref(SCHEDULES, row["id"], row["project_id"], tables=builder.tables), row)
        return builder.build()

    def run_now_apply(self, ctx, plan, uow):
        ctx, _ = self.requester(ctx, uow)
        found = self.row(ctx, uow, plain(plan.arguments)["schedule_id"])
        if found["action_kind"] == "script":
            if found["status"] == "ended":
                raise DomainError("invalid_transition", "Ended schedules cannot be changed or run")
            produced = script_adapter.manual_run(self.runtime, uow, ctx, found["id"])
            return {"schedule": self.detail(uow, found, ctx), "produced_ref": produced}
        self.runtime.broadcasts._current_sender(ctx, uow)
        row = self.row(ctx, uow, plain(plan.arguments)["schedule_id"], action_kind="message")
        if row["status"] == "ended":
            raise DomainError("invalid_transition", "Ended schedules cannot be changed or sent")
        return {"schedule": self.detail(uow, row), "occurrence": self._manual_firing(row, uow)}

    # ----- schedules_pause --------------------------------------------------------------------------------------------

    def pause_prepare(self, ctx, args, options, uow):
        ctx, kind = self.requester(ctx, uow, args)
        before = self.row(ctx, uow, args["schedule_id"], include_ended=False)
        self.archived_only_from_global(ctx, before, uow)
        if before["status"] == "ended":
            raise DomainError("invalid_transition", "An ended schedule cannot be paused or resumed")
        paused = args["paused"]
        reason = (args.get("reason") or "").strip()
        keeps_cursor = self._keeps_cursor(before["action_kind"])
        if paused:
            paused_reason = reason or f'Paused by {"the owner" if kind == access.OWNER else "Ordubashy"}'
            values = {
                "status": "paused",
                "paused_reason": paused_reason,
                "paused_by": ctx.principal_id,
            }
            if not keeps_cursor:
                values["next_at"] = None
        else:
            if before["action_kind"] == "message":
                when = before["when_json"]
                maximum = when.get("max_occurrences")
                if maximum is not None and before["occurrence_count"] >= maximum:
                    raise DomainError("limit_reached", "Increase or remove max occurrences before resuming")
                if when["kind"] == "once" and instant(when["at"]) <= self.clock():
                    raise DomainError("invalid_transition", "This schedule has completed; update it with a future time before resuming")
            if before["action_kind"] == "script":
                if before["project_id"] is not None and is_archived_project(uow.connection, before["project_id"]):
                    raise DomainError("validation_error", "This schedule cannot be resumed: Its project is archived")
                if script_adapter.program_view(self.runtime, uow, ctx, before["id"]).get("available") is False:
                    raise DomainError("validation_error", "This schedule cannot be resumed: program not available")
            if before["action_kind"] == "session":
                try:
                    self._compose(uow, before["action_ref_json"], check_workflow=False)
                except DomainError as error:
                    raise DomainError("validation_error", f"This schedule cannot be resumed: {error.message}") from None
            values = {
                "status": "active",
                "paused_reason": None,
                "paused_by": None,
            }
            if not keeps_cursor:
                # Timing belongs to the engine: leave next_at and last_slot NULL on resume. A kind that keeps its
                # cursor (message) resumes where it was: a due slot fires once at once, an interval keeps its phase.
                values.update(last_slot=None, next_at=None)
        builder = self.builder(ctx, "schedules_pause", args,
                               f"{'Pause' if paused else 'Resume'} schedule: {before['name']}", scoped=True)
        builder.record(
            SCHEDULES,
            before["id"],
            before,
            {**values, "updated_by": ctx.principal_id, "updated_at": builder.at},
            project_id=before["project_id"],
            label=f"Schedule: {before['name']}",
        )
        return builder.build()

    def _keeps_cursor(self, action_kind) -> bool:
        """Per-kind choice read from the handler: message schedules keep next_at and last_slot across pause and resume."""
        handlers = getattr(getattr(self.runtime, "schedule_engine", None), "handlers", None)
        handler = handlers.get(action_kind) if handlers is not None else None
        return bool(getattr(handler, "keeps_cursor_on_pause", False))

    def pause_apply(self, ctx, plan, uow):
        self.requester(ctx, uow)
        args = plain(plan.arguments)
        row = apply_records(ctx, plan, uow)[0]
        if row["action_kind"] == "message" and args["paused"]:
            uow.connection.execute("UPDATE broadcast_deliveries SET state='denied',detail='Broadcast paused or cancelled',finished_at=? WHERE broadcast_id=? AND state='pending'", (self.now(), row["id"]))
        if row["action_kind"] in CARD_KINDS:
            paused = args["paused"]
            reason = (args.get("reason") or "").strip() or (row["paused_reason"] or "Resumed by Ordubashy")
            if paused:
                next_run = "paused (no runs until resumed)"
            else:
                slots = preview_slots(
                    row["when_json"], self.clock(), str(self.runs.zone), count=1, immediate_text="right away",
                )
                next_run = slots[0] if slots else "per schedule trigger"
            create_state_card(self.app, ctx, uow, {
                "id": row["id"],
                "name": row["name"],
                "kind": row["action_kind"],
                "state": "Paused" if paused else "Resumed",
                "reason": reason,
                "next_run": next_run,
            })
        return {"schedule": self.detail(uow, row, ctx)}

    # ----- schedules_remove -------------------------------------------------------------------------------------------

    def remove_prepare(self, ctx, args, options, uow):
        ctx, _ = self.requester(ctx, uow, args)
        before = self.row(ctx, uow, args["schedule_id"])
        self.archived_only_from_global(ctx, before, uow)
        if before["status"] == "ended":
            raise DomainError("invalid_transition", "Schedule is already removed")
        builder = self.builder(ctx, "schedules_remove", args, f"Remove schedule: {before['name']}", scoped=True)
        if before["action_kind"] == "message" and self.reminder_id_of(before) is not None:
            # A reminder is cancelled by the reminder service, which ends the schedule and closes the open occurrence.
            return builder.build()
        builder.record(
            SCHEDULES,
            before["id"],
            before,
            {
                "status": "ended",
                "next_at": None,
                "updated_by": ctx.principal_id,
                "updated_at": builder.at,
            },
            project_id=before["project_id"],
            label=f"Schedule: {before['name']}",
        )
        return builder.build()

    def _removed_row(self, ctx, plan, uow) -> dict:
        self.requester(ctx, uow)
        args = plain(plan.arguments)
        current = self.row(ctx, uow, args["schedule_id"], include_ended=True)
        if current["action_kind"] == "message" and self.reminder_id_of(current) is not None:
            if current["status"] == "ended":
                raise DomainError("invalid_transition", "Schedule is already removed")
            self.reminders().cancel(uow, ctx, current["id"])
            return self.schedule(uow, current["id"])
        row = apply_records(ctx, plan, uow)[0]
        if row["action_kind"] == "message":
            uow.connection.execute("UPDATE broadcast_deliveries SET state='denied',detail='Broadcast paused or cancelled',finished_at=? WHERE broadcast_id=? AND state='pending'", (self.now(), row["id"]))
        if row["action_kind"] == "script":
            # Nothing is deleted: the routine keeps its program, runs and cost, and carries the retirement marker as before.
            uow.connection.execute("UPDATE routines SET metadata_json=json_set(metadata_json,'$.retired',json('true')) WHERE id=?",
                                   (row["id"],))
        if row["action_kind"] in CARD_KINDS:
            reason = (args.get("reason") or "").strip() or "Removed by Ordubashy"
            create_state_card(self.app, ctx, uow, {
                "id": row["id"],
                "name": row["name"],
                "kind": row["action_kind"],
                "state": "Removed",
                "reason": reason,
                "next_run": "none (removed)",
            })
        return row

    def remove_apply(self, ctx, plan, uow):
        row = self._removed_row(ctx, plan, uow)
        return {"removed": row["id"], "schedule": self.detail(uow, row, ctx)}

    # ----- reads ------------------------------------------------------------------------------------------------------

    def list_schedules(self, ctx, args, options, uow):
        ctx = self.watcher_reader(ctx, uow, args, reads="list") or self.requester(ctx, uow, args)[0]
        clauses, params = [], []
        if ctx.project_id is not None:
            # From a project: that project's message and script schedules only; session schedules are Global.
            clauses.append("action_kind IN ('message', 'script') AND project_id = ?")
            params.append(ctx.project_id)
            if args.get("kind") not in (None, "message", "script"):
                raise DomainError("validation_error", "Only message and script schedules are listed in a project")
        elif GLOBAL_SCRIPTS not in ctx.global_capabilities:
            clauses.append("NOT (action_kind = 'script' AND project_id IS NULL)")
        if args.get("kind"):
            clauses.append("action_kind = ?")
            params.append(args["kind"])
        if args.get("status"):
            clauses.append("status = ?")
            params.append(args["status"])
        if args.get("shape") == "reminder":
            clauses.append("action_kind = 'message' AND json_extract(action_ref_json, '$.reminder_id') IS NOT NULL")
        elif args.get("shape") == "broadcast":
            clauses.append("action_kind = 'message' AND json_extract(action_ref_json, '$.broadcast_id') IS NOT NULL")
        if args.get("due"):
            # Reminders with an open occurrence on a schedule that has not ended (the owner's due list).
            clauses.append("status != 'ended' AND id IN (SELECT id FROM reminders WHERE current_occurrence_id IS NOT NULL)")
        if args.get("recipient_id"):
            clauses.append("id IN (SELECT id FROM reminders WHERE recipient_id = ?)")
            params.append(args["recipient_id"])
        if args.get("type"):
            clauses.append("COALESCE(json_extract(action_ref_json, '$.type'), ?) = ?")
            params.extend([session_types.GENERAL, args["type"]])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = [
            self.schedule(uow, row["id"])
            for row in uow.connection.execute(f"SELECT id FROM {SCHEDULES}{where} ORDER BY created_at DESC, id DESC", params)
        ]
        memo = self.reminders().memo()
        items, cursor = page(rows, args, self.namespace_of(ctx, args), "schedules_list", key=lambda r: (r["created_at"], r["id"]), reverse=True)
        return {
            "schedules": [self.detail(uow, item, ctx, memo) for item in items],
            "next_cursor": cursor,
            "time_zone": str(self.runs.zone),
        }

    def get_schedule(self, ctx, args, options, uow):
        ctx = self.watcher_reader(ctx, uow, args, reads="get") or self.requester(ctx, uow, args)[0]
        row = self.row(ctx, uow, args["schedule_id"], include_ended=True, same_project=False)
        firings = [
            decode_row(item)
            for item in uow.connection.execute(
                f"SELECT * FROM {FIRINGS} WHERE schedule_id = ? ORDER BY fired_at DESC, id DESC LIMIT 20",
                (row["id"],),
            )
        ]
        return {
            "schedule": self.detail(uow, row, ctx),
            "recent_firings": [_firing_view(firing, uow.connection) for firing in firings],
        }

    def script_runs(self, ctx, args, uow):
        """The run records of script schedules (``routine_runs``), for the dashboard and for an agent that asks for them."""
        if args.get("scope") == "global" and ctx.project_id is not None:
            ctx, _ = access.requester(self.app, ctx, uow)  # a project view reads the Global runs too, when it may
        else:
            ctx, _ = self.requester(ctx, uow, args)
        if ctx.project_id is None and GLOBAL_SCRIPTS not in ctx.global_capabilities:
            raise DomainError("forbidden", "Global script schedules need the manage_global_routines capability")
        call = {"scope": "global" if ctx.project_id is None else "project",
                **{key: args[key] for key in ("since", "view", "limit", "cursor") if args.get(key) is not None}}
        if args.get("schedule_id"):
            self.row(ctx, uow, args["schedule_id"], action_kind="script", same_project=False)
            call["routine_id"] = args["schedule_id"]
        found = script_adapter.runs(self.runtime, uow, ctx, call)
        return {"runs": found["items"], "next_cursor": found.get("next_cursor")}

    def history(self, ctx, args, options, uow):
        if args.get("runs"):
            return self.script_runs(ctx, args, uow)
        ctx, _ = self.requester(ctx, uow, args)
        clauses, params = [], []
        if args.get("schedule_id"):
            self.row(ctx, uow, args["schedule_id"], same_project=False)
            clauses.append("schedule_id = ?")
            params.append(args["schedule_id"])
        if ctx.project_id is not None:
            clauses.append(f"schedule_id IN (SELECT id FROM {SCHEDULES} WHERE action_kind IN ('message', 'script') AND project_id = ?)")
            params.append(ctx.project_id)
        elif GLOBAL_SCRIPTS not in ctx.global_capabilities:
            clauses.append(f"schedule_id NOT IN (SELECT id FROM {SCHEDULES} WHERE action_kind = 'script' AND project_id IS NULL)")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        firings = [
            decode_row(item)
            for item in uow.connection.execute(f"SELECT * FROM {FIRINGS}{where} ORDER BY fired_at DESC, id DESC", params)
        ]
        items, cursor = page(firings, args, self.namespace_of(ctx, args), "schedules_history", key=lambda r: (r["fired_at"], r["id"]), reverse=True)
        return {
            "firings": [_firing_view(firing, uow.connection) for firing in items],
            "next_cursor": cursor,
        }


def register(runtime, *, clock=utc_clock, runs: WorkflowRuns | None = None) -> ScheduleOperations:
    """Register the unified ``schedules_*`` operations and attach ``runtime.schedules``."""
    service = ScheduleOperations(runtime, clock=clock, runs=runs).register()
    runtime.schedules = service
    return service
