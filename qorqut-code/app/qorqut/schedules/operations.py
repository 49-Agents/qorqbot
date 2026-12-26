from __future__ import annotations

from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import islice
import json

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import (PlanBuilder, TEXT, apply_records, page, require_revision, ref, schema,
                                                 timestamp, utc_clock)
from qorqut_operations.background.schedule import RoutineError, instant, parse_cron, stamp, zone
from qorqut_operations.contracts import (DomainError, FieldChange, InvocationOptions, PreviewResource, StructuredPreview,
                                         new_id, plain)
from qorqut_operations.local_time import shown as shown_time
from qorqut_operations.project_lifecycle import is_archived_project
from qorqut_operations.records.locate import LOCATED, Family, RecordLookup
from qorqut_operations.records.references import KINDS, Ref, References
from qorqut_operations.signoffs.lookup import reference_kind
from qorqut_operations.storage.repositories import decode_row

from qorqut.agents.global_scope import active_global
from qorqut.agents.roles import SESSION_ROLE, WATCHER_REFUSAL, is_watcher
from qorqut.management.identity import configured_ordubashy, installation_owner, is_active_installation_owner
from qorqut.schedules import script_adapter
from qorqut.schedules.cards import CARD_KINDS, create_state_card
from qorqut.schedules.handlers.session import FIRST_SLOT_GRACE
from qorqut.schedules.schema import ACTION_KINDS, FIRINGS, SCHEDULES, STATUSES
from qorqut.schedules.scripts import ARCHIVED_REASON, GLOBAL_CAPABILITY, UNAVAILABLE_REASON
from qorqut.schedules.timing import first_slot_with_grace, interval_period, next_non_fold_slot
from qorqut.sessions import public_acts, store as session_store, task_context, types as session_types
from qorqut.workflow_runs import access
from qorqut.workflow_runs.runs import WorkflowRuns

PREVIEW_COUNT = 5


def _string(low, high, **extra):
    return {"type": "string", "minLength": low, "maxLength": high, **extra}


def _integer(low, high):
    return {"type": "integer", "minimum": low, "maximum": high}


_DATE_TIME = {"type": "string", "format": "date-time"}
_BOOLEAN = {"type": "boolean"}
_ID = _string(1, 100)
_NAME = _string(1, 120)
_REASON = _string(1, 500)
_REVISION = {"type": "integer", "minimum": 1}
_GLOBAL = {"scope": {"const": "global"}}
_SCOPE = {"scope": {"enum": ["global", "project"]}}  # Global is the default; "project" means ctx.project_id
_TASK_IDS = {"type": "array", "maxItems": 20, "items": _ID}
_LIMIT = _integer(1, 200)
_CURSOR = {"type": "string", "maxLength": 2000}
_SINCE = {"anyOf": [_DATE_TIME, {"type": "string", "pattern": "^[0-9]{4}-(0[1-9]|1[0-2])$"}]}
# The arguments of sessions_start that a session schedule saves.
_START = {
    "title": _NAME,
    "brief": _string(1, 20000),
    "type": _string(2, 40),
    "workflow": _string(3, 200, pattern="/", description="The saved workflow as package-id/entry-id."),
    "arguments": {"type": "object", "maxProperties": 50,
                  "description": "The values the workflow takes, by argument name. Each is the value itself, or a record "
                                 "{value, note?, confirmed?}."},
    "toolkits": {"type": "array", "maxItems": 30, "items": _ID},
    "model": {"type": "string", "maxLength": 100},
    "client": {"enum": ["claude", "codex"]},
    "effort": {"enum": list(session_types.EFFORTS)},
    "public_act": public_acts.SCHEDULE_FIELD,
    "task_ids": _TASK_IDS,
}
_WHEN = {
    "type": "object",
    "properties": {"kind": {"enum": ["cron", "interval", "once"]}, "cron": _string(9, 100), "every": _integer(1, 525600),
                   "unit": {"enum": ["minutes", "hours", "days"]}, "at": _DATE_TIME, "timezone": _string(1, 100),
                   "max_occurrences": _integer(1, 100000)},
    "required": ["kind"],
    "additionalProperties": False,
}
_LINK = {"anyOf": [schema({"type": _ID, "id": _ID, "project_id": {"anyOf": [_ID, {"type": "null"}]}}, ("type", "id")),
                   {"type": "null"}]}
_SHAPES = ("broadcast", "reminder")
_REMINDER_FIELDS = ("target", "recipient_id", "text", "time_critical", "linked_item")
_BROADCAST_FIELDS = ("message", "recipients", "send_now", "max_occurrences")
_SCRIPT_TARGETS = {"root": "Global workspace", "each-project": "Each authorized project", "project": "This project"}
_SCRIPT = {
    "name": _string(1, 80),
    "program": _string(1, 100, description="A registered background program (its id, such as metrics.sync); never a shell command."),
    "arguments": {"type": "object", "description": "The program's typed arguments, checked against its input schema."},
    "target": {"enum": list(_SCRIPT_TARGETS), "description": "root (one Global run), project (the selected project) or each-project."},
    "timeout_seconds": _integer(60, 7200),
    "why": TEXT,
}
_ACTIVE = {"status": "active", "paused_reason": None, "paused_by": None}
_WHEN_FIELDS = {"cron": {"cron", "max_occurrences"}, "interval": {"every", "unit", "at", "max_occurrences"}, "once": {"at"}}


def _invalid(message):
    return DomainError("validation_error", message)


def _require(condition, message, code="validation_error"):
    if not condition:
        raise DomainError(code, message)


def _require_open(row, message):
    _require(row["status"] != "ended", message, "invalid_transition")


def _require_open_project(uow, project_id):
    _require(project_id is None or not is_archived_project(uow.connection, project_id), "An archived project takes no new schedules")


def _require_global_scripts(ctx):
    _require(GLOBAL_CAPABILITY in ctx.global_capabilities, "Global script schedules need the manage_global_routines capability",
             "forbidden")


def _require_revision(row, args, fallback):
    given = args.get("expected_revision")
    require_revision(row, fallback if given is None else given)


def _zone(name):
    try:
        return zone(name)
    except RoutineError:
        raise _invalid(f"{name} is not an IANA time zone name, such as Europe/Berlin") from None


def _moment(value, label):
    try:
        return instant(value)
    except (RoutineError, ValueError) as error:
        raise _invalid(f"Invalid {label}: {error}") from None


def _same_instant(left, right):
    try:
        return instant(left) == instant(right)
    except (RoutineError, ValueError, TypeError):
        return False


def _normalize_when(raw: dict, now: datetime, default_zone: str) -> dict:
    """A validated trigger in the shape of ``schedules.when_json``."""
    kind, tz = raw["kind"], raw.get("timezone")
    tz = tz.strip() if isinstance(tz, str) and tz.strip() else default_zone
    _zone(tz)
    _require(kind in _WHEN_FIELDS, f"Unknown schedule trigger kind: {kind}")
    extra = set(raw) - {"kind", "timezone"} - _WHEN_FIELDS[kind]
    if kind == "cron":
        _require(not extra and raw.get("cron"), "A cron trigger requires cron and takes no interval or at fields")
        try:
            parse_cron(raw["cron"])
        except RoutineError as error:
            raise _invalid(f"The cron is not five fields (minute hour day month weekday): {error}") from None
        result = {"kind": kind, "cron": raw["cron"], "timezone": tz}
    elif kind == "interval":
        _require(not extra and raw.get("every") is not None and raw.get("unit"), "An interval trigger requires every and unit")
        result = {"kind": kind, "every": raw["every"], "unit": raw["unit"], "timezone": tz}
        if raw.get("at") is not None:
            result["at"] = stamp(_moment(raw["at"], "interval anchor time"))
    else:
        _require(not extra and raw.get("at"), "A once trigger requires at and takes no repeating fields")
        target = _moment(raw["at"], "once time")
        _require(target > now, "time has passed: once trigger must be in the future")
        return {"kind": kind, "at": stamp(target), "timezone": tz}
    if raw.get("max_occurrences") is not None:
        result["max_occurrences"] = raw["max_occurrences"]
    return result


def _following(when, slot, tz_name):
    """``slot`` and the run times after it, computed only as consumed; a ``once`` trigger has just the one."""
    while True:
        yield slot
        if when["kind"] == "once":
            return
        slot = slot + interval_period(when) if when["kind"] == "interval" else next_non_fold_slot(when["cron"], slot, tz_name)


def _preview_slots(when, now, owner_zone, *, count=3, immediate_text="right after approval"):
    """Run times in ``owner_zone`` for a card, ``immediate_text`` standing for a run at once; never persisted."""
    display = _zone(owner_zone)
    if not when.get("timezone"):
        when = {**when, "timezone": owner_zone}
    try:
        first = first_slot_with_grace(when, now, FIRST_SLOT_GRACE)
    except RoutineError:
        return []
    if first.invalid_detail is not None:
        return []
    labels = [immediate_text] if first.fire_slot is not None else []
    wanted = min(count, when.get("max_occurrences") or count) - len(labels)
    with suppress(RoutineError):
        if first.next_at is not None:
            for slot in islice(_following(when, first.next_at, when["timezone"]), wanted):
                labels.append(slot.astimezone(display).strftime("%Y-%m-%d %H:%M %Z"))
    return labels


def _when_words(when):
    kind, tz = when["kind"], when["timezone"]
    limit = f", up to {when['max_occurrences']} runs" if when.get("max_occurrences") else ""
    if kind == "once":
        return f"once at {shown_time(when['at'])} ({tz})"
    if kind == "interval":
        anchor = f", starting {shown_time(when['at'])}" if when.get("at") else ""
        return f"every {when['every']} {when['unit']} ({tz}{anchor}{limit})"
    return f"cron '{when['cron']}' ({tz}{limit})"


def _inputs_words(action):
    return json.dumps(action["arguments"], sort_keys=True) if action.get("arguments") else "none"


def _summary(name, action, when):
    if action.get("workflow"):
        run = f"session running {action['workflow']}"
    else:
        brief = " ".join(str(action.get("brief") or "").split())
        run = f"session: {brief[:200]}{'…' if len(brief) > 200 else ''}"
    tasks = f", Tasks {', '.join(action['task_ids'])}" if action.get("task_ids") else ""
    return (f"{name}: {action.get('type') or session_types.GENERAL} {run}, {_when_words(when)}, "
            f"inputs {_inputs_words(action)}{tasks}")


def _task_words(tasks):
    words = []
    for item in tasks:
        text = f"{item['id']} · {item['title']}" if item.get("title") else item["id"]
        closed = item.get("status") in (*task_context.CLOSED, "archived")
        words.append(f"{text} ({item['status']})" if closed else text)
    return words


def _session_effects(name, action, composed, description, when, now, owner_zone, before, tasks):
    slots = ", ".join(_preview_slots(when, now, owner_zone)) or "none scheduled"
    if action.get("workflow"):
        what = f"What: run the workflow {action['workflow']}" + (f" — {description}" if description else "")
        if action.get("brief"):
            what += f"; note to each run: {action['brief']}"
    else:
        what = f"What: {action['brief']}"
    effort = f", effort {composed['effort']}" if composed["effort"] else ""
    effects = [
        f"Agent type: {composed['type']}",
        what,
        f"Inputs: {_inputs_words(action)}",
        "Toolkits: " + (", ".join(composed["toolkits"]) or "none"),
        f"Model: {composed['model']} on {composed['client']}{effort}",
        f"When: {_when_words(when)}; next in {owner_zone}: {slots}",
        "Each run starts a new session with no further approval; a run is skipped while the previous session of this "
        "schedule has not ended.",
    ]
    if composed["missing_tools"]:
        effects.append("The workflow uses tools its sessions are not given: " + "; ".join(composed["missing_tools"]))
    if act := action.get("public_act"):
        consent = "as you already approved" if act.get("approval") else "approving this schedule allows it"
        effects.append(f"Each run may do in your name: {act['what']} ({consent})")
    if tasks:
        effects.append("Tasks: " + ", ".join(tasks))
    if before is not None:
        was = _summary(before["name"], before["action_ref_json"], before["when_json"])
        effects.append(f"Change: {was} -> {_summary(name, action, when)}")
    return effects


def _approval(uow, project_id, query, *parameters):
    """The Signoff of the apply that is running now (writes are serialized), or None on a direct call."""
    claim = uow.connection.execute(query, parameters).fetchone()
    if not claim:
        return None
    signoff = uow.repository("signoffs", project_id=project_id).get(claim["signoff_id"])
    decision = (signoff or {}).get("decision_json") or {}
    return {"signoff_id": claim["signoff_id"], "approved_at": decision.get("at"), "approved_by": decision.get("by")}


def _new_row(ctx, identity, project, kind, at):
    return {"id": identity, "scope": "project" if project else "global", "project_id": project,
            "created_by": ctx.principal_id, "created_at": at, "occurrence_count": 0, "action_kind": kind, "legacy_ref": None}


def _schedule_view(row):
    renamed = {"kind": "action_kind", "when": "when_json", "action": "action_ref_json", "approval": "approval_json"}
    keys = ("id revision scope project_id name kind when action status paused_reason paused_by occurrence_count next_at "
            "last_slot approval created_by created_at updated_by updated_at")
    return {key: row[renamed.get(key, key)] for key in keys.split()}


def _firing_view(firing, connection):
    produced = firing["produced_ref_json"]
    refs = produced if isinstance(produced, dict) else {}
    session_id, run_ids = refs.get("session_id"), refs.get("routine_run_ids")
    row = session_store.get(connection, session_id) if session_id else None
    view = {key: firing[key] for key in
            "id schedule_id schedule_revision slot wall_slot fired_at claim_outcome skipped_count detail".split()}
    view["produced_ref"] = produced
    if run_ids:
        runs = [decode_row(item) for item in connection.execute(
            "SELECT id,project_id,state,started_at,finished_at,cost_json FROM routine_runs "
            f"WHERE id IN ({','.join('?' * len(run_ids))}) ORDER BY started_at,id", list(run_ids))]
        view["runs"] = [{**{key: run[key] for key in ("id", "project_id", "state", "started_at", "finished_at")},
                         "usd": (run["cost_json"] or {}).get("usd", 0)} for run in runs]
        view["usd"] = round(sum(run["usd"] for run in view["runs"]), 8)
        states = {run["state"] for run in runs}
        if not runs:
            state = None
        elif states & {"queued", "running", "applying", "waiting_signoff", "cancel_requested"}:
            state = "running"
        else:
            state = next((final for final in ("failed", "cancelled") if final in states), "succeeded")
        view["run_state"] = state
    if row is not None:
        last = session_store.last_update(connection, row["id"])
        view["session"] = {
            **{key: row[key] for key in "id state type title created_at started_at ended_at end_reason".split()},
            "workflow": row["workflow_ref"],
            "last_update": None if last is None else {"kind": last["kind"], "text": last["text"][:500],
                                                      "created_at": last["created_at"]},
        }
    return view


def _is_session(uow, identity):
    data = active_global(uow.connection, identity)
    return bool(data) and data["role"]["id"] == SESSION_ROLE


def _where(filters):
    """``filters`` are ``(condition, *parameters)`` tuples; returns the SQL suffix and its parameters."""
    clause = " AND ".join(condition for condition, *_ in filters)
    return (" WHERE " + clause if filters else ""), [value for _, *values in filters for value in values]


class ScheduleOperations:
    def __init__(self, runtime, *, clock=utc_clock, runs: WorkflowRuns | None = None):
        self.runtime = runtime
        self.app = runtime.application
        self.clock = clock
        self.runs = runs or getattr(runtime, "workflow_runs", None) or WorkflowRuns(runtime, clock=clock)
        self.engine = self.runs.engine

    def register(self) -> ScheduleOperations:
        at_global = dict(scope_kinds=frozenset({"global"}), global_capability="read_global_context",
                         resolve_namespace=lambda ctx, args: "global", exposure=frozenset({"mcp", "dashboard"}))
        shared = {**at_global, "scope_kinds": frozenset({"global", "project"}), "resolve_namespace": self.namespace_of}

        def located(family, key, label):
            # A record named by its id alone is found in its own project when the caller selected none.
            return {**shared, "locate_scope": RecordLookup(Family(family, key, "schedules_get", label, scope_argument=None,
                                                                  refuses_elsewhere=False))}

        by_schedule = located("schedules", "schedule_id", "Schedule")
        by_reminder = located("reminders", "reminder_id", "Reminder")

        def add(name, description, properties, required=(), **options):
            options.setdefault("supports_signoff", False)
            self.runtime.registry.register(OperationDescriptor(
                name, schema(properties, required), description=description,
                effect_kind="read" if "read" in options else "records", **options))

        add("schedules_session_set",
            "Create or replace a schedule whose runs are sessions. The saved start is what sessions_start takes: title, a brief or a "
            "workflow with its arguments (a run of a saved workflow), type (default general), toolkits (only what you hold), client "
            "or model, effort, task_ids (the Tasks its runs work for; left out on an edit, the links stay). Each run is a new "
            "session, started with no Signoff; a run is skipped while the schedule's previous "
            "session has not ended. Trigger kind is cron, interval or once; timezone defaults to the owner's operational timezone. "
            "Edits name schedule_id and expected_revision. For Ordubashy, creates an owner approval card that shows the type, the "
            "brief or workflow, its inputs, Tasks, toolkits, model and when.",
            {**_GLOBAL, "schedule_id": _ID, "expected_revision": _REVISION, "name": _NAME, **_START, "when": _WHEN},
            ("title", "when"), supports_signoff=True, prepare=self.session_set_prepare, apply=self.session_set_apply,
            validate_targets=self.session_set_validate_targets, **at_global)
        add("schedules_tasks_set",
            "Set the Tasks a session schedule is linked to: the full list, [] for none, naming expected_revision. No card; it changes "
            "nothing else of the schedule.",
            {**_GLOBAL, "schedule_id": _ID, "task_ids": _TASK_IDS, "expected_revision": _REVISION}, ("schedule_id", "task_ids"),
            prepare=self.tasks_set_prepare, apply=self.tasks_set_apply, **at_global)
        add("schedules_message_set",
            "Create or edit a message schedule; shape says which (default broadcast). shape broadcast: an inbox message to 1-500 "
            "agents (message, recipients, name, when, max_occurrences, send_now). shape reminder: one reminder for the owner or one "
            "agent (target owner|agent, recipient_id for an agent, text 1-240 characters, time_critical, linked_item, when: once "
            "at, or cron with timezone). Edits name schedule_id and expected_revision. Only Ordubashy and the owner call it; no "
            "card. A session never receives a scheduled message. " + LOCATED,
            {**_SCOPE, "shape": {"enum": list(_SHAPES)}, "schedule_id": _ID, "expected_revision": _REVISION, "name": _NAME,
             "message": _string(1, 16000),
             "recipients": {"type": "array", "minItems": 1, "maxItems": 500, "uniqueItems": True, "items": _ID},
             "target": {"enum": ["owner", "agent"]}, "recipient_id": _ID, "text": _string(1, 240), "time_critical": _BOOLEAN,
             "linked_item": _LINK, "when": _WHEN, "max_occurrences": _integer(1, 100000), "send_now": _BOOLEAN},
            prepare=self.message_set_prepare, apply=self.message_set_apply,
            # A linked item names its record by type and id; its project is found from the id.
            complete_references=References(Ref(("linked_item",)), kinds={**KINDS, "signoff": reference_kind(self.app.signoffs)}),
            **by_schedule)
        add("schedules_message_snooze",
            "Snooze a reminder until a later time (until, with a timezone offset). The recipient, Ordubashy and the owner may. "
            "The reminder fires again at that time. Pass occurrence_id (the occurrence you saw) to refuse a stale snooze.",
            {**_SCOPE, "reminder_id": _ID, "until": _DATE_TIME, "occurrence_id": _ID}, ("reminder_id", "until"),
            prepare=self.snooze_prepare, apply=self.snooze_apply, **by_reminder)
        add("schedules_message_dismiss",
            "Dismiss the due occurrence of a reminder. A one-off reminder ends; a repeating one keeps its next time. Pass "
            "occurrence_id (the occurrence you saw) to refuse a stale dismissal. The recipient, Ordubashy and the owner may.",
            {**_SCOPE, "reminder_id": _ID, "occurrence_id": _ID}, ("reminder_id",),
            prepare=self.dismiss_prepare, apply=self.dismiss_apply, **by_reminder)
        add("schedules_run_now",
            "Send a message schedule, or run a script schedule, now without changing its scheduled cursor (a script that "
            "is running or queued is busy).",
            {**_SCOPE, "schedule_id": _ID}, ("schedule_id",),
            prepare=self.run_now_prepare, apply=self.run_now_apply, **by_schedule)
        add("schedules_script_set",
            "Create or edit a script schedule: a registered background program run on a cron (a routine). Give name, program, "
            "arguments, target (root, project or each-project; default root, or project inside a project), timeout_seconds "
            "60-7200, why, and when {kind: cron, cron, timezone}. Edits name schedule_id and expected_revision and may leave out "
            "what does not change. A new or changed time never fires at once. For Ordubashy, creates an owner approval card showing "
            "the program, arguments, target and time. A Global script needs the manage_global_routines capability (the owner).",
            {**_SCOPE, "schedule_id": _ID, "expected_revision": _REVISION, **_SCRIPT, "when": _WHEN},
            supports_signoff=True, prepare=self.script_set_prepare, apply=self.script_set_apply, **by_schedule)
        add("schedules_script_stop",
            "Ask a running or queued job of a script schedule to stop (schedule_id, job_id, target_project_id for an each-project "
            "run). Refused once the job has prepared outputs or begun an external dispatch.",
            {**_SCOPE, "schedule_id": _ID, "job_id": _ID, "target_project_id": _ID}, ("schedule_id", "job_id"),
            prepare=self.script_stop_prepare, apply=self.script_stop_apply, **by_schedule)
        add("schedules_script_costs",
            "USD cost and run count of script schedules: all of them in the scope, or one (schedule_id), since a time or a month "
            "(YYYY-MM), by schedule and by project. Changes nothing.",
            {**_SCOPE, "schedule_id": _ID, "since": _SINCE}, read=self.script_costs, **by_schedule)
        add("schedules_preview",
            "Preview the next five run times of a when (cron, interval or once) without saving anything: UTC and local. Changes "
            "nothing.",
            {**_SCOPE, "when": _WHEN, "after": _DATE_TIME}, ("when",), read=self.preview, **shared)
        add("schedules_pause",
            "Pause (paused true) or resume (paused false) a schedule. Takes effect at once; when Ordubashy acts on a "
            "session or script schedule, sends the owner a to-read card.",
            {**_SCOPE, "schedule_id": _ID, "paused": _BOOLEAN, "reason": _REASON}, ("schedule_id", "paused"),
            owner_reaches_archived=True, prepare=self.pause_prepare, apply=self.pause_apply, **by_schedule)
        add("schedules_remove",
            "End/remove a schedule (status becomes ended; firing history is kept). Takes effect at once; when Ordubashy acts "
            "on a workflow or script schedule, sends the owner a to-read card.",
            {**_SCOPE, "schedule_id": _ID, "reason": _REASON}, ("schedule_id",),
            owner_reaches_archived=True, prepare=self.remove_prepare, apply=self.remove_apply, **by_schedule)
        add("schedules_list",
            "List schedules with optional kind, status, type (agent type), shape (broadcast or reminder) and "
            "recipient_id filters, and due true for reminders that are due now. A reminder schedule carries its reminder payload. "
            "Changes nothing.",
            {**_SCOPE, "kind": {"enum": list(ACTION_KINDS)}, "status": {"enum": list(STATUSES)}, "type": _string(2, 40),
             "shape": {"enum": list(_SHAPES)}, "recipient_id": _ID, "due": _BOOLEAN, "limit": _LIMIT, "cursor": _CURSOR},
            read=self.list_schedules, **by_schedule)
        add("schedules_get", "Read one schedule definition and its recent firings. Changes nothing.",
            {**_SCOPE, "schedule_id": _ID}, ("schedule_id",), read=self.get_schedule, **by_schedule)
        add("schedules_history",
            "List firing rows from schedule_firings with the state of the session each one started; a script firing "
            "shows its runs and USD cost. With runs true, list the run records of script schedules instead (schedule_id "
            "for one; view recent or hourly; since). Changes nothing.",
            {**_SCOPE, "schedule_id": _ID, "limit": _LIMIT, "cursor": _CURSOR, "runs": _BOOLEAN,
             "view": {"enum": ["recent", "hourly"]}, "since": _SINCE},
            read=self.history, **by_schedule)
        return self

    def builder(self, ctx, name, args, title, *, scoped: bool = False) -> PlanBuilder:
        # scoped: the plan's namespace and affected scope follow the selected project instead of being Global.
        fixed = {} if scoped else {"namespace": "global", "affected_scope": {"kind": "global"}}
        return PlanBuilder(ctx, name, args, title, clock=self.clock, **fixed)

    @staticmethod
    def namespace_of(ctx, args) -> str:
        return "project:" + ctx.project_id if ctx.project_id else "global"

    def now(self) -> str:
        return timestamp(self.clock)

    def watcher_reader(self, ctx, uow, args, *, reads: str):
        """The Watcher's context for reading Global reminder schedules (``reads`` is "list" or "get"); None for other callers."""
        if ctx.principal_kind != "agent" or not is_watcher(uow.connection, ctx.principal_id):
            return None
        _require(ctx.project_id is None and args.get("scope") != "project", "The Watcher reads reminders at Global only",
                 "forbidden")
        ctx = access.at_global(self.app, ctx, uow)
        if reads == "list":
            _require(args.get("shape") == "reminder" and args.get("kind") in (None, "message"),
                     "The Watcher reads reminder schedules only; name shape reminder", "forbidden")
        else:
            row = self.schedule(uow, args["schedule_id"])
            _require(row["action_kind"] == "message" and self.reminder_id_of(row) is not None,
                     "The Watcher reads reminder schedules only", "forbidden")
        return ctx

    def requester(self, ctx, uow, args=None):
        """``(refreshed ctx, access.OWNER or access.COORDINATOR)`` at Global or in the selected project."""
        _require(args is None or args.get("scope") != "project" or ctx.project_id is not None,
                 "A project-scoped call requires a selected project", "scope_required")
        if ctx.project_id is None:
            return access.requester(self.app, ctx, uow)
        current = self.app.current_context(ctx, uow)
        self._reach(current)
        if is_active_installation_owner(uow, current.principal_id, current.principal_kind):
            return current, access.OWNER
        _require(current.principal_kind == "agent" and current.principal_id == configured_ordubashy(uow),
                 "Schedules are managed by the owner and by Ordubashy", "forbidden")
        return current, access.COORDINATOR

    @staticmethod
    def _reach(ctx):
        _require(ctx.project_id is None or ctx.project_id in ctx.allowed_project_ids,
                 "That project is not reachable by this caller", "forbidden")

    @staticmethod
    def schedule(uow, identity: str, *, action_kind: str | None = None, include_ended: bool = True) -> dict:
        scoped = uow.connection.execute(f"SELECT project_id FROM {SCHEDULES} WHERE id=?", (identity,)).fetchone()
        found = uow.repository(SCHEDULES, project_id=scoped["project_id"] if scoped else None).get(identity)
        _require(found is not None and action_kind in (None, found["action_kind"])
                 and (include_ended or found["status"] != "ended"), "No schedule has this id", "not_found")
        return found

    def row(self, ctx, uow, identity: str, *, action_kind: str | None = None, include_ended: bool = True,
            same_project: bool = True) -> dict:
        """By id in any scope; from a project only message and script schedules, by default only that project's."""
        project = ctx.project_id
        found = self.schedule(uow, identity, action_kind=action_kind if project is None else None,
                              include_ended=include_ended)
        self.script_gate(ctx, found, uow)
        if project is not None:
            _require(found["action_kind"] in ("message", "script"), "Session schedules are Global; use the root route")
            _require(action_kind in (None, found["action_kind"]) and (not same_project or found["project_id"] == project),
                     "No schedule has this id", "not_found")
        return found

    @staticmethod
    def script_gate(ctx, row: dict, uow=None) -> None:
        if row["action_kind"] != "script":
            return
        project = row["project_id"]
        if project is None:
            _require_global_scripts(ctx)
        elif project not in ctx.allowed_project_ids:
            # An archived project is in nobody's allowed set; the installation owner still keeps and releases its scripts.
            _require(uow is not None and is_archived_project(uow.connection, project)
                     and is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind),
                     "That project is not reachable by this caller", "forbidden")

    @staticmethod
    def archived_only_from_global(ctx, row: dict, uow) -> None:
        """From Global a project's schedule may be changed only while that project is archived."""
        _require(ctx.project_id is not None or row["project_id"] is None
                 or is_archived_project(uow.connection, row["project_id"]),
                 "Project content requires a separate project-owned proposal", "invalid_plan")

    def script_writer(self, ctx, uow, args=None):
        ctx, kind = self.requester(ctx, uow, args)
        if ctx.project_id is None:
            _require_global_scripts(ctx)
        return ctx, kind

    def _expecting(self, ctx, name, args, title, row):
        builder = self.builder(ctx, name, args, f"{title}: {row['name']}", scoped=True)
        builder.expect(ref(SCHEDULES, row["id"], row["project_id"], tables=builder.tables), row)
        return builder.build()

    @staticmethod
    def _change(builder, ctx, row, values, label="Schedule"):
        builder.record(SCHEDULES, row["id"], row, {**values, "updated_by": ctx.principal_id, "updated_at": builder.at},
                       label=f"{label}: {row['name']}", project_id=row["project_id"])
        return builder.build()

    def _script_inputs(self, ctx, args, options, uow):
        """``(before, definition, when)`` of a create or edit; ``when`` None keeps the time. Runs at prepare and at apply."""
        before, definition, when = None, {}, None
        if args.get("schedule_id"):
            before = self.row(ctx, uow, args["schedule_id"], action_kind="script")
            _require_open(before, "An ended script schedule cannot be changed")
            _require_revision(before, args, options.expected_revision)
            view = script_adapter.routine_view(self.runtime, uow, ctx, before)
            definition = {"name": before["name"], "program": view.get("program"),
                          "arguments": view.get("arguments_json", view.get("arguments")), "target": view.get("target"),
                          "timeout_seconds": view.get("timeout_seconds"), "why": view.get("why", "")}
        else:
            _require_open_project(uow, ctx.project_id)
            for key in ("name", "program", "when"):
                _require(args.get(key), f"A new script schedule requires {key}")
        definition.update({key: args[key] for key in _SCRIPT if args.get(key) is not None})
        definition.setdefault("arguments", {})
        definition.setdefault("target", "project" if ctx.project_id else "root")
        if definition.get("timeout_seconds") is None:
            definition.pop("timeout_seconds", None)
        if args.get("when") is not None:
            raw = dict(args["when"])
            _require(raw.get("kind") == "cron", "A script schedule runs on a cron: when.kind must be cron")
            stored = (before or {}).get("when_json") or {}
            # An unchanged time is not retimed, so the cursor stays.
            if (before is None or raw.get("cron") != stored.get("cron")
                    or (raw.get("timezone") or stored.get("timezone")) != stored.get("timezone")):
                if stored.get("timezone"):
                    raw["timezone"] = raw.get("timezone") or stored["timezone"]
                when = _normalize_when(raw, self.clock(), str(self.runs.zone))
                _require(when.get("max_occurrences") is None, "A script schedule takes no max_occurrences")
        script_adapter.check(self.runtime, uow, ctx, definition, when, before["id"] if before else None)
        return before, definition, when

    def script_set_prepare(self, ctx, args, options, uow):
        ctx, _ = self.script_writer(ctx, uow, args)
        before, definition, when = self._script_inputs(ctx, args, options, uow)
        shown = when or (before or {}).get("when_json") or {}
        title = f"{'Replace' if before else 'Create'} script schedule: {definition['name']}"
        builder = self.builder(ctx, "schedules_script_set", args, title, scoped=True)
        owner_zone, target = str(self.runs.zone), definition["target"]
        slots = _preview_slots(shown, self.clock(), owner_zone, immediate_text="") if shown else []
        builder.effects.extend([
            f"Program: {definition['program']} (a registered background program, never a shell command)",
            f"Arguments: {json.dumps(definition.get('arguments') or {}, sort_keys=True)}",
            f"Target: {_SCRIPT_TARGETS.get(target, target)}",
            f"When: {_when_words(shown)}; next in {owner_zone}: {', '.join(filter(None, slots)) or 'none scheduled'}",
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
        current = None
        if args.get("schedule_id"):
            current = self.schedule(uow, args["schedule_id"], action_kind="script")["revision"]
        before, definition, when = self._script_inputs(ctx, args, InvocationOptions(expected_revision=current), uow)
        # The script service writes the rows, so there is no resource claim to find the approval by.
        approval = _approval(uow, None, "SELECT signoff_id FROM apply_receipts WHERE state = 'applying' AND signoff_id "
                                        "IS NOT NULL AND operation_name = 'schedules_script_set'")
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

    def script_stop_prepare(self, ctx, args, options, uow):
        ctx, _ = self.script_writer(ctx, uow, args)
        row = self.row(ctx, uow, args["schedule_id"], action_kind="script")
        return self._expecting(ctx, "schedules_script_stop", args, "Stop a run of", row)

    def script_stop_apply(self, ctx, plan, uow):
        ctx, _ = self.script_writer(ctx, uow)
        args = plain(plan.arguments)
        row = self.row(ctx, uow, args["schedule_id"], action_kind="script")
        result = script_adapter.stop(self.runtime, uow, ctx, row["id"], args["job_id"], args.get("target_project_id"))
        return {"schedule": self.detail(uow, row, ctx), **(result if isinstance(result, dict) else {})}

    def _script_query(self, ctx, uow, args, keys):
        query = {"scope": "global" if ctx.project_id is None else "project",
                 **{key: args[key] for key in keys if args.get(key) is not None}}
        if args.get("schedule_id"):
            self.row(ctx, uow, args["schedule_id"], action_kind="script", same_project=False)
            query["routine_id"] = args["schedule_id"]
        return query

    def script_costs(self, ctx, args, options, uow):
        ctx, _ = self.script_writer(ctx, uow, args)
        return script_adapter.costs(self.runtime, uow, ctx, self._script_query(ctx, uow, args, ("since",)))

    def preview(self, ctx, args, options, uow):
        self.requester(ctx, uow, {})
        now = self.clock()
        try:
            after = instant(args["after"]) if args.get("after") else now
        except (RoutineError, ValueError) as error:
            raise _invalid(str(error)) from None
        raw = dict(args["when"])
        when = _normalize_when(raw, after if raw.get("kind") == "once" else now, str(self.runs.zone))
        tz_name = when["timezone"]
        display = _zone(tz_name)
        try:
            if when["kind"] == "once":
                start = instant(when["at"])
            elif when["kind"] == "cron":
                start = next_non_fold_slot(when["cron"], after, tz_name)
            else:
                period = interval_period(when)
                start = instant(when["at"]) if when.get("at") else after + period
                if start <= after:
                    start += ((after - start) // period + 1) * period
            found = list(islice(_following(when, start, tz_name), PREVIEW_COUNT))
        except RoutineError as error:
            raise _invalid(str(error)) from None
        return {"slots": [{"utc": stamp(slot), "local": slot.astimezone(display).isoformat()} for slot in found],
                "timezone": tz_name}

    def _manager(self, uow):
        manager = configured_ordubashy(uow)
        _require(manager, "There is no Ordubashy to manage the sessions of this schedule")
        return manager

    def _compose(self, uow, action, *, check_workflow):
        sessions = getattr(self.runtime, "sessions", None)
        _require(sessions is not None, "Sessions are not available", "operation_unavailable")
        manager = self._manager(uow)
        selection = sessions.manager_selection(uow.connection, manager) if check_workflow else False
        # The id only satisfies the profile's UUID validation; it is never saved.
        return sessions.compose(uow.connection, manager, action, new_id(), workflow_selection=selection)

    def _linkable(self, ctx, uow, task_ids, linked):
        """A newly linked Task must be readable by the caller; already linked ones stay, whatever became of them."""
        shown = task_context.named(self.runtime, ctx, uow, task_ids)
        for item in shown:
            _require(item.get("readable") is not False or item["id"] in linked, f"No Task {item['id']}")
        return shown

    def session_set_prepare(self, ctx, args, options, uow):
        ctx, _ = access.requester(self.app, ctx, uow)
        owner_zone, now = str(self.runs.zone), self.clock()
        when = _normalize_when(args["when"], now, owner_zone)
        before = None
        if args.get("schedule_id"):
            before = self.schedule(uow, args["schedule_id"], action_kind="session", include_ended=False)
            _require_revision(before, args, options.expected_revision)
        identity = before["id"] if before else new_id()
        action = {key: args[key] for key in _START if args.get(key) is not None}
        if action.get("public_act"):
            action["public_act"] = self.runtime.sessions.acts.saved_start(ctx, action["public_act"], uow)
        linked = (before["action_ref_json"].get("task_ids") or []) if before else []
        task_ids = list(dict.fromkeys(action.pop("task_ids", linked)))
        if task_ids:
            action["task_ids"] = task_ids
        # prepare holds no SQLite write lock, so the catalog lock that composing takes cannot invert the lock order.
        composed = self._compose(uow, action, check_workflow=True)
        tasks = _task_words(self._linkable(ctx, uow, task_ids, linked))
        description = ""
        if action.get("workflow"):
            selection = self.runtime.sessions.manager_selection(uow.connection, self._manager(uow))
            description = (self.engine.definition(action["workflow"], selection).get("description") or "").strip()
        name = (args.get("name") or "").strip() or (before["name"] if before else action["title"])
        stamped = self.now()
        builder = self.builder(ctx, "schedules_session_set", args,
                               f"{'Replace' if before else 'Create'} session schedule: {name}")
        # next_at and last_slot stay NULL until the engine schedules the first slot.
        values = {"name": name, "when_json": when, "next_at": None, "last_slot": None, "action_ref_json": action,
                  **_ACTIVE, "approval_json": None, "updated_by": ctx.principal_id, "updated_at": stamped}
        if before is None:
            values.update(_new_row(ctx, identity, None, "session", stamped))
        builder.effects.extend(_session_effects(name, action, composed, description, when, now, owner_zone, before, tasks))
        builder.record(SCHEDULES, identity, before, values, label=f"Session schedule: {name}",
                       project_id=before["project_id"] if before else None)
        if before is None:
            # A new schedule previews as a summary, not as raw columns with a random id.
            resource = PreviewResource("session_schedule", "new", "Session schedule")
            fields = {"workflow": action.get("workflow"),
                      **{key: composed[key] for key in ("type", "toolkits", "client", "model", "effort")},
                      "arguments": action.get("arguments"), "tasks": tasks, "when": _when_words(when),
                      "public_act": (action.get("public_act") or {}).get("what"), "brief": action.get("brief") or ""}
            builder.resources[-1] = resource
            builder.previews[-1] = StructuredPreview(
                resource, tuple(FieldChange(path, None, value) for path, value in fields.items() if value))
        return builder.build()

    def session_set_validate_targets(self, ctx, plan, uow):
        """Rechecked at approval inside Signoff's write transaction, without the catalog lock."""
        change = plan.changes[0]
        values = plain(change.values)
        when = values["when_json"]
        self._compose(uow, values["action_ref_json"], check_workflow=False)
        _require(when["kind"] != "once" or instant(when["at"]) > self.clock(), "time has passed", "revision_conflict")
        if change.action == "update":
            current = uow.repository(SCHEDULES, project_id=None).get(change.resource.resource_id)
            _require(current is not None and current["status"] != "ended", "Schedule no longer exists or has ended",
                     "revision_conflict")

    def session_set_apply(self, ctx, plan, uow):
        reader, _ = access.requester(self.app, ctx, uow)
        change = plan.changes[0]
        approval = _approval(
            uow, plan.review_project_id,
            "SELECT r.signoff_id FROM resource_claims c JOIN apply_receipts r ON r.id = c.apply_id "
            "WHERE c.target_namespace = ? AND c.resource_type = ? AND c.resource_id = ? "
            "AND r.state = 'applying' AND r.signoff_id IS NOT NULL",
            plan.target_namespace, SCHEDULES, change.resource.resource_id)
        approved = replace(plan, changes=(replace(change, values={**plain(change.values), "approval_json": approval}),))
        return {"schedule": self.detail(uow, apply_records(ctx, approved, uow)[0], reader)}

    def tasks_set_prepare(self, ctx, args, options, uow):
        ctx, _ = access.requester(self.app, ctx, uow)
        before = self.schedule(uow, args["schedule_id"], action_kind="session", include_ended=False)
        _require_revision(before, args, options.expected_revision)
        task_ids = list(dict.fromkeys(args["task_ids"]))
        self._linkable(ctx, uow, task_ids, before["action_ref_json"].get("task_ids") or [])
        action = {key: value for key, value in before["action_ref_json"].items() if key != "task_ids"}
        if task_ids:
            action["task_ids"] = task_ids
        builder = self.builder(ctx, "schedules_tasks_set", args, f"Set the Tasks of session schedule: {before['name']}")
        return self._change(builder, ctx, before, {"action_ref_json": action}, "Session schedule")

    def tasks_set_apply(self, ctx, plan, uow):
        reader, _ = access.requester(self.app, ctx, uow)
        return {"schedule": self.detail(uow, apply_records(ctx, plan, uow)[0], reader)}

    @staticmethod
    def _shape_fields(args, shape, foreign):
        extra = [key for key in foreign if args.get(key) is not None]
        _require(not extra, f"shape {shape} does not take {', '.join(extra)}")

    def message_set_prepare(self, ctx, args, options, uow):
        if args.get("shape", "broadcast") == "reminder":
            return self._reminder_prepare(ctx, args, options, uow)
        self._shape_fields(args, "broadcast", _REMINDER_FIELDS)
        _require(isinstance(args.get("when"), dict), "A broadcast message schedule requires when")
        for key in ("name", "message", "recipients"):
            _require(args.get(key) not in (None, "", []), f"A broadcast message schedule requires {key}")
        return self._broadcast_prepare(ctx, args, options, uow)

    def message_set_apply(self, ctx, plan, uow):
        if plain(plan.arguments).get("shape", "broadcast") == "reminder":
            return self._reminder_apply(ctx, plan, uow)
        return self._broadcast_apply(ctx, plan, uow)

    def _recipients(self, ctx, identities, project, uow):
        broadcasts, found = self.runtime.broadcasts, []
        for identity in identities:
            _require(broadcasts._role(identity, uow) != "session", "Sessions cannot receive scheduled messages")
            found.append(broadcasts._authorized_recipient(ctx, identity, project, uow))
        return found

    def _broadcast_prepare(self, ctx, args, options, uow):
        ctx, _ = self.requester(ctx, uow, args)
        owner_zone = str(self.runs.zone)
        self.runtime.broadcasts._current_sender(ctx, uow)
        _require(args["name"].strip() and args["message"].strip(), "Enter a message and name")
        before = None
        if args.get("schedule_id"):
            before = self.row(ctx, uow, args["schedule_id"], action_kind="message")
            _require_open(before, "Ended schedules cannot be changed or sent")
            _require_revision(before, args, options.expected_revision)
        project = before["project_id"] if before else ctx.project_id
        if not before:
            _require_open_project(uow, project)
        recipients = self._recipients(ctx, args["recipients"], project, uow)
        _require(len({item["agent_id"] for item in recipients}) == len(recipients), "Recipients must be unique")
        raw = dict(args["when"])
        maximum = args.get("max_occurrences", raw.get("max_occurrences"))
        _require(maximum is None or not before or maximum >= before["occurrence_count"],
                 "max occurrences cannot be below completed scheduled occurrences")
        if raw.get("kind") == "once":
            raw.pop("max_occurrences", None)
            try:  # a past time is allowed for a broadcast and fires on the next engine pass
                at = instant(raw["at"])
                earlier = min(self.clock(), at.replace(microsecond=0)) - timedelta(seconds=1)
                when = _normalize_when(raw, earlier, owner_zone)
            except (KeyError, RoutineError, ValueError) as error:
                raise _invalid(f"Invalid once time: {error}") from None
        else:
            when = _normalize_when(raw, self.clock(), owner_zone)
        if maximum is not None:
            when["max_occurrences"] = maximum
        identity = before["id"] if before else new_id()
        builder = self.builder(ctx, "schedules_message_set", args, f"Message schedule: {args['name']}", scoped=True)
        values = {"name": args["name"], "when_json": when, "next_at": None, "last_slot": None,
                  "action_ref_json": {"broadcast_id": identity}, "updated_by": ctx.principal_id, "updated_at": builder.at}
        if not before:
            values.update(_new_row(ctx, identity, project, "message", builder.at), **_ACTIVE, approval_json=None)
        # The broadcasts payload row is written at apply; this record binds the edit revision.
        builder.record(SCHEDULES, identity, before, values, project_id=project)
        return builder.build()

    def _broadcast_apply(self, ctx, plan, uow):
        ctx, _ = self.requester(ctx, uow)
        args = plain(plan.arguments)
        self.runtime.broadcasts._current_sender(ctx, uow)
        row = apply_records(ctx, plan, uow)[0]
        recipients = self._recipients(ctx, args["recipients"], row["project_id"], uow)
        uow.connection.execute(
            "INSERT INTO broadcasts(id,project_id,sender_id,created_by,delivery,message,recipients_json,created_at) "
            "VALUES(?,?,?,?,'inbox',?,?,?) ON CONFLICT(id) DO UPDATE SET sender_id=excluded.sender_id, "
            "delivery=excluded.delivery, message=excluded.message, recipients_json=excluded.recipients_json",
            (row["id"], row["project_id"], ctx.principal_id, row["created_by"], args["message"], json.dumps(recipients),
             row["created_at"]))
        if args.get("send_now"):
            self._manual_firing(row, uow)
        return {"schedule": self.detail(uow, row)}

    def reminders(self):
        return self.runtime.reminders

    @staticmethod
    def reminder_id_of(row: dict) -> str | None:
        action = row.get("action_ref_json")
        return action.get("reminder_id") if isinstance(action, dict) else None

    def _reminder_of(self, row):
        return self.reminder_id_of(row) if row["action_kind"] == "message" else None

    def _reminder_checks(self, ctx, args, uow, before):
        """``(payload, when)`` for the reminder service, ``when`` None keeping the time. Runs at prepare and at apply."""
        self._shape_fields(args, "reminder", _BROADCAST_FIELDS)
        target = args.get("target") or (before["action_ref_json"].get("target") if before else None)
        _require(target in ("owner", "agent"), "A reminder requires target: owner or agent")
        _require(before is not None or (args.get("text") or "").strip(), "A reminder requires text")
        payload = {key: args[key].strip() if key == "text" else args[key]
                   for key in ("text", "time_critical", "linked_item") if key in args}
        recipient = args.get("recipient_id")
        if target == "owner":
            _require(not recipient, "A reminder for the owner takes no recipient_id")
            payload["recipient_id"] = installation_owner(uow)
            _require(payload["recipient_id"] is not None, "This installation has no owner to remind")
        else:
            if recipient is None and before is None:
                # Ordubashy cannot know its own id in a prompt, so an unnamed recipient is the calling agent.
                _require(ctx.principal_kind == "agent", "A reminder for an agent requires recipient_id")
                recipient = ctx.principal_id
            if recipient is not None:
                _require(not _is_session(uow, recipient), "Sessions cannot receive scheduled messages")
                _require(not is_watcher(uow.connection, recipient), WATCHER_REFUSAL)
                payload["recipient_id"] = recipient
        raw = args.get("when")
        if raw is None:
            _require(before is not None, "A new reminder requires when")
            return payload, None
        stored = (before or {}).get("when_json") or {}
        if (raw.get("kind") == stored.get("kind") == "once" and isinstance(raw.get("at"), str)
                and _same_instant(raw["at"], stored.get("at"))):
            return payload, {"kind": "once", "at": raw["at"]}  # the stored time again needs no future check
        _require(raw.get("kind") in ("once", "cron") and raw.get("max_occurrences") is None,
                 "A reminder repeats by cron or happens once at a time; it takes no interval or max_occurrences")
        return payload, _normalize_when(dict(raw), self.clock(), str(self.runs.zone))

    def _reminder_prepare(self, ctx, args, options, uow):
        ctx, _ = self.requester(ctx, uow, args)
        before = None
        if args.get("schedule_id"):
            before = self.row(ctx, uow, args["schedule_id"], action_kind="message")
            _require(self.reminder_id_of(before) is not None, "This schedule is a broadcast; use shape broadcast to edit it")
            _require_open(before, "Ended reminders cannot be changed")
            _require_revision(before, args, options.expected_revision)
        else:
            _require_open_project(uow, ctx.project_id)
        self._reminder_checks(ctx, args, uow, before)
        text = (args.get("text") or "").strip()
        title = f"Reminder: {text[:80] or (before or {}).get('name', '')}"
        return self.builder(ctx, "schedules_message_set", args, title, scoped=True).build()

    def _reminder_apply(self, ctx, plan, uow):
        ctx, _ = self.requester(ctx, uow)
        args = plain(plan.arguments)
        service = self.reminders()
        if args.get("schedule_id"):
            before = self.row(ctx, uow, args["schedule_id"], action_kind="message")
            identity = self.reminder_id_of(before)
            _require(identity is not None and before["status"] != "ended", "This reminder cannot be changed",
                     "invalid_transition")
            payload, when = self._reminder_checks(ctx, args, uow, before)
            expected = args.get("expected_revision")
            service.edit(uow, ctx, identity, payload, when, before["revision"] if expected is None else expected)
        else:
            payload, when = self._reminder_checks(ctx, args, uow, None)
            identity = service.create(uow, ctx, {**payload, "id": new_id()}, when)
        return self._reminder_reply(uow, identity)

    def _reminder_reply(self, uow, identity):
        return {"schedule": self.detail(uow, self.schedule(uow, identity, action_kind="message"))}

    def _reminder_actor(self, ctx, uow, reminder_id):
        """``(ctx, row)`` for the recipient, Ordubashy or the owner; to anyone else the reminder does not exist."""
        ctx = self.app.current_context(ctx, uow)
        self._reach(ctx)
        row = self.row(ctx, uow, reminder_id, action_kind="message")
        _require(self.reminder_id_of(row) is not None, "No such reminder", "not_found")
        if not (is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind)
                or ctx.principal_kind == "agent" and ctx.principal_id == configured_ordubashy(uow)):
            stored = uow.connection.execute("SELECT recipient_id FROM reminders WHERE id=?", (reminder_id,)).fetchone()
            _require(ctx.principal_kind == "agent" and stored is not None and stored["recipient_id"] == ctx.principal_id,
                     "No such reminder", "not_found")
            _require(not (_is_session(uow, ctx.principal_id) or is_watcher(uow.connection, ctx.principal_id)),
                     "Sessions and the Watcher do not receive reminders", "forbidden")
        _require_open(row, "This reminder is already finished")
        return ctx, row

    def _until(self, raw):
        target = _moment(raw, "snooze time")
        _require(target > self.clock(), "Choose a time in the future")
        return stamp(target)

    def snooze_prepare(self, ctx, args, options, uow):
        ctx, row = self._reminder_actor(ctx, uow, args["reminder_id"])
        self._until(args["until"])
        return self.builder(ctx, "schedules_message_snooze", args, f"Snooze reminder: {row['name']}", scoped=True).build()

    def snooze_apply(self, ctx, plan, uow):
        args = plain(plan.arguments)
        ctx, _ = self._reminder_actor(ctx, uow, args["reminder_id"])
        self.reminders().snooze(uow, ctx, args["reminder_id"], self._until(args["until"]),
                                occurrence_id=args.get("occurrence_id"))
        return self._reminder_reply(uow, args["reminder_id"])

    def dismiss_prepare(self, ctx, args, options, uow):
        ctx, row = self._reminder_actor(ctx, uow, args["reminder_id"])
        return self.builder(ctx, "schedules_message_dismiss", args, f"Dismiss reminder: {row['name']}", scoped=True).build()

    def dismiss_apply(self, ctx, plan, uow):
        args = plain(plan.arguments)
        ctx, _ = self._reminder_actor(ctx, uow, args["reminder_id"])
        self.reminders().dismiss(uow, ctx, args["reminder_id"], occurrence_id=args.get("occurrence_id"))
        return self._reminder_reply(uow, args["reminder_id"])

    def detail(self, uow, row: dict, ctx=None, memo=None) -> dict:
        """With the reading ``ctx``, linked Tasks, the routine and a reminder's linked item are resolved as that caller sees them."""
        view = _schedule_view(row)
        kind, action = row["action_kind"], row["action_ref_json"]
        if kind == "session" and ctx is not None and action.get("task_ids"):
            view["tasks"] = task_context.named(self.runtime, ctx, uow, action["task_ids"])
        if kind == "script" and ctx is not None:
            view["routine"] = script_adapter.routine_view(self.runtime, uow, ctx, row)
        if (reminder_id := self._reminder_of(row)) is None:
            return view
        stored = uow.connection.execute(
            "SELECT recipient_id,creator_id,project_id,text,time_critical,linked_item_json,due_at,current_occurrence_id "
            "FROM reminders WHERE id=?", (reminder_id,)).fetchone()
        if stored is None:
            return view
        link, occurrence, recipient = stored["linked_item_json"], stored["current_occurrence_id"], stored["recipient_id"]
        reminder = view["reminder"] = {
            "reminder_id": reminder_id, "target": action.get("target"),
            **{key: stored[key] for key in ("recipient_id", "creator_id", "project_id", "text", "due_at")},
            "time_critical": bool(stored["time_critical"]), "linked_item": json.loads(link) if link else None,
            "due": occurrence is not None, "occurrence_id": occurrence}
        service = self.reminders()
        if (loaded := service.load(uow, reminder_id)) is not None:
            reminder["state"] = loaded["state"]
            if ctx is not None:
                seen = service.view(ctx, loaded, uow, memo if memo is not None else service.memo())
                reminder.update({key: seen[key] for key in ("linked_item", "link_available")})
        if row["status"] != "ended":
            owner, selection = installation_owner(uow), getattr(self.runtime, "selection", None)
            if owner and recipient == owner and selection is not None and selection.owner_transport() is None:
                reminder["notification_delivery"] = {"state": "unavailable", "reason": "owner_transport_not_installed"}
            if is_watcher(uow.connection, recipient):
                reminder["notification_delivery"] = {"state": "undelivered", "reason": WATCHER_REFUSAL}
        return view

    @staticmethod
    def _broadcast_payload(uow, identity):
        found = uow.connection.execute("SELECT * FROM broadcasts WHERE id=?", (identity,)).fetchone()
        _require(found is None or found["delivery"] != "input",
                 "scheduled terminal input was removed; this schedule can no longer run")
        return found

    def _manual_firing(self, row, uow):
        from qorqut_operations.inbox.dispatch import insert_pending_deliveries
        payload = decode_row(self._broadcast_payload(uow, row["id"]))
        now = self.now()
        occurrence = insert_pending_deliveries(
            uow.connection, broadcast_id=row["id"], sender_id=payload["sender_id"], delivery=payload["delivery"],
            message=payload["message"], project_id=payload["project_id"], recipients=payload["recipients_json"],
            trigger="manual", scheduled_at=now, created_at=now)
        uow.connection.execute(
            f"INSERT INTO {FIRINGS}(id,schedule_id,schedule_revision,slot,wall_slot,fired_at,claim_outcome,skipped_count,"
            "produced_ref_json,detail) VALUES(?,?,?,?,NULL,?,'claimed',0,?,'manual')",
            (new_id(), row["id"], row["revision"], now, now, json.dumps({"broadcast_id": row["id"], "occurrence": occurrence})))
        return occurrence

    def run_now_prepare(self, ctx, args, options, uow):
        ctx, _ = self.requester(ctx, uow, args)
        row = self.row(ctx, uow, args["schedule_id"])
        if row["action_kind"] == "script":
            _require_open(row, "Ended schedules cannot be changed or run")
            return self._expecting(ctx, "schedules_run_now", args, "Run now", row)
        self.runtime.broadcasts._current_sender(ctx, uow)
        row = self.row(ctx, uow, args["schedule_id"], action_kind="message")
        _require(self.reminder_id_of(row) is None, "A reminder cannot be sent now; snooze or edit it instead")
        _require_open(row, "Ended schedules cannot be changed or sent")
        self._broadcast_payload(uow, row["id"])
        return self._expecting(ctx, "schedules_run_now", args, "Send now", row)

    def run_now_apply(self, ctx, plan, uow):
        ctx, _ = self.requester(ctx, uow)
        identity = plain(plan.arguments)["schedule_id"]
        row = self.row(ctx, uow, identity)
        if row["action_kind"] == "script":
            _require_open(row, "Ended schedules cannot be changed or run")
            produced = script_adapter.manual_run(self.runtime, uow, ctx, row["id"])
            return {"schedule": self.detail(uow, row, ctx), "produced_ref": produced}
        self.runtime.broadcasts._current_sender(ctx, uow)
        row = self.row(ctx, uow, identity, action_kind="message")
        _require_open(row, "Ended schedules cannot be changed or sent")
        return {"schedule": self.detail(uow, row), "occurrence": self._manual_firing(row, uow)}

    def _keeps_cursor(self, action_kind):
        handlers = getattr(getattr(self.runtime, "schedule_engine", None), "handlers", None)
        handler = handlers.get(action_kind) if handlers is not None else None
        return bool(getattr(handler, "keeps_cursor_on_pause", False))

    def _check_resumable(self, ctx, uow, row):
        kind, refused = row["action_kind"], "This schedule cannot be resumed: "
        if kind == "message":
            when = row["when_json"]
            maximum = when.get("max_occurrences")
            _require(maximum is None or row["occurrence_count"] < maximum,
                     "Increase or remove max occurrences before resuming", "limit_reached")
            _require(when["kind"] != "once" or instant(when["at"]) > self.clock(),
                     "This schedule has completed; update it with a future time before resuming", "invalid_transition")
        elif kind == "script":
            _require(row["project_id"] is None or not is_archived_project(uow.connection, row["project_id"]),
                     refused + ARCHIVED_REASON)
            program = script_adapter.program_view(self.runtime, uow, ctx, row["id"])
            _require(program.get("available") is not False, refused + UNAVAILABLE_REASON)
        elif kind == "session":
            try:
                self._compose(uow, row["action_ref_json"], check_workflow=False)
            except DomainError as error:
                raise _invalid(refused + error.message) from None

    def pause_prepare(self, ctx, args, options, uow):
        ctx, kind = self.requester(ctx, uow, args)
        before = self.row(ctx, uow, args["schedule_id"], include_ended=False)
        self.archived_only_from_global(ctx, before, uow)
        paused = args["paused"]
        if paused:
            who = "the owner" if kind == access.OWNER else "Ordubashy"
            values = {"status": "paused", "paused_reason": (args.get("reason") or "").strip() or f"Paused by {who}",
                      "paused_by": ctx.principal_id}
        else:
            self._check_resumable(ctx, uow, before)
            values = {**_ACTIVE}
        if not self._keeps_cursor(before["action_kind"]):
            values.update({"next_at": None} if paused else {"last_slot": None, "next_at": None})
        title = f"{'Pause' if paused else 'Resume'} schedule: {before['name']}"
        return self._change(self.builder(ctx, "schedules_pause", args, title, scoped=True), ctx, before, values)

    def _deny_pending(self, uow, identity):
        uow.connection.execute(
            "UPDATE broadcast_deliveries SET state='denied',detail='Broadcast paused or cancelled',finished_at=? "
            "WHERE broadcast_id=? AND state='pending'", (self.now(), identity))

    def _card(self, ctx, uow, row, state, reason, next_run):
        create_state_card(self.app, ctx, uow, {"id": row["id"], "name": row["name"], "kind": row["action_kind"],
                                               "state": state, "reason": reason, "next_run": next_run})

    def pause_apply(self, ctx, plan, uow):
        self.requester(ctx, uow)
        args = plain(plan.arguments)
        row = apply_records(ctx, plan, uow)[0]
        paused = args["paused"]
        if row["action_kind"] == "message" and paused:
            self._deny_pending(uow, row["id"])
        if row["action_kind"] in CARD_KINDS:
            if paused:
                next_run = "paused (no runs until resumed)"
            else:
                slots = _preview_slots(row["when_json"], self.clock(), str(self.runs.zone), count=1,
                                       immediate_text="right away")
                next_run = slots[0] if slots else "per schedule trigger"
            reason = (args.get("reason") or "").strip() or row["paused_reason"] or "Resumed by Ordubashy"
            self._card(ctx, uow, row, "Paused" if paused else "Resumed", reason, next_run)
        return {"schedule": self.detail(uow, row, ctx)}

    def remove_prepare(self, ctx, args, options, uow):
        ctx, _ = self.requester(ctx, uow, args)
        before = self.row(ctx, uow, args["schedule_id"])
        self.archived_only_from_global(ctx, before, uow)
        _require_open(before, "Schedule is already removed")
        builder = self.builder(ctx, "schedules_remove", args, f"Remove schedule: {before['name']}", scoped=True)
        if self._reminder_of(before) is not None:
            return builder.build()  # the reminder service ends it at apply
        return self._change(builder, ctx, before, {"status": "ended", "next_at": None})

    def remove_apply(self, ctx, plan, uow):
        self.requester(ctx, uow)
        args = plain(plan.arguments)
        row = self.row(ctx, uow, args["schedule_id"], include_ended=True)
        if self._reminder_of(row) is not None:
            _require_open(row, "Schedule is already removed")
            self.reminders().cancel(uow, ctx, row["id"])
            row = self.schedule(uow, row["id"])
        else:
            row = apply_records(ctx, plan, uow)[0]
            if row["action_kind"] == "message":
                self._deny_pending(uow, row["id"])
            elif row["action_kind"] == "script":
                # Nothing is deleted: the routine keeps its program, runs and cost, marked as retired.
                uow.connection.execute(
                    "UPDATE routines SET metadata_json=json_set(metadata_json,'$.retired',json('true')) WHERE id=?",
                    (row["id"],))
            if row["action_kind"] in CARD_KINDS:
                reason = (args.get("reason") or "").strip() or "Removed by Ordubashy"
                self._card(ctx, uow, row, "Removed", reason, "none (removed)")
        return {"removed": row["id"], "schedule": self.detail(uow, row, ctx)}

    def list_schedules(self, ctx, args, options, uow):
        ctx = self.watcher_reader(ctx, uow, args, reads="list") or self.requester(ctx, uow, args)[0]
        filters = []
        if ctx.project_id is not None:
            _require(args.get("kind") in (None, "message", "script"),
                     "Only message and script schedules are listed in a project")
            filters.append(("action_kind IN ('message', 'script') AND project_id = ?", ctx.project_id))
        elif GLOBAL_CAPABILITY not in ctx.global_capabilities:
            filters.append(("NOT (action_kind = 'script' AND project_id IS NULL)",))
        filters += [(f"{column} = ?", args[key]) for key, column in (("kind", "action_kind"), ("status", "status"))
                    if args.get(key)]
        if args.get("shape") in _SHAPES:
            filters.append((f"action_kind = 'message' AND json_extract(action_ref_json, '$.{args['shape']}_id') IS NOT NULL",))
        if args.get("due"):
            filters.append(("status != 'ended' AND id IN (SELECT id FROM reminders WHERE current_occurrence_id IS NOT NULL)",))
        if args.get("recipient_id"):
            filters.append(("id IN (SELECT id FROM reminders WHERE recipient_id = ?)", args["recipient_id"]))
        if args.get("type"):
            filters.append(("COALESCE(json_extract(action_ref_json, '$.type'), ?) = ?", session_types.GENERAL, args["type"]))
        where, parameters = _where(filters)
        rows = [self.schedule(uow, found["id"]) for found in uow.connection.execute(
            f"SELECT id FROM {SCHEDULES}{where} ORDER BY created_at DESC, id DESC", parameters)]
        memo = self.reminders().memo()
        items, cursor = page(rows, args, self.namespace_of(ctx, args), "schedules_list",
                             key=lambda item: (item["created_at"], item["id"]), reverse=True)
        return {"schedules": [self.detail(uow, item, ctx, memo) for item in items], "next_cursor": cursor,
                "time_zone": str(self.runs.zone)}

    def get_schedule(self, ctx, args, options, uow):
        ctx = self.watcher_reader(ctx, uow, args, reads="get") or self.requester(ctx, uow, args)[0]
        row = self.row(ctx, uow, args["schedule_id"], include_ended=True, same_project=False)
        firings = uow.connection.execute(
            f"SELECT * FROM {FIRINGS} WHERE schedule_id = ? ORDER BY fired_at DESC, id DESC LIMIT 20", (row["id"],)).fetchall()
        return {"schedule": self.detail(uow, row, ctx),
                "recent_firings": [_firing_view(decode_row(item), uow.connection) for item in firings]}

    def script_runs(self, ctx, args, uow):
        if args.get("scope") == "global" and ctx.project_id is not None:
            ctx, _ = access.requester(self.app, ctx, uow)  # a project view reads the Global runs too, when it may
        else:
            ctx, _ = self.requester(ctx, uow, args)
        if ctx.project_id is None:
            _require_global_scripts(ctx)
        query = self._script_query(ctx, uow, args, ("since", "view", "limit", "cursor"))
        found = script_adapter.runs(self.runtime, uow, ctx, query)
        return {"runs": found["items"], "next_cursor": found.get("next_cursor")}

    def history(self, ctx, args, options, uow):
        if args.get("runs"):
            return self.script_runs(ctx, args, uow)
        ctx, _ = self.requester(ctx, uow, args)
        filters = []
        if args.get("schedule_id"):
            self.row(ctx, uow, args["schedule_id"], same_project=False)
            filters.append(("schedule_id = ?", args["schedule_id"]))
        if ctx.project_id is not None:
            filters.append((f"schedule_id IN (SELECT id FROM {SCHEDULES} WHERE action_kind IN ('message', 'script') "
                            "AND project_id = ?)", ctx.project_id))
        elif GLOBAL_CAPABILITY not in ctx.global_capabilities:
            filters.append((f"schedule_id NOT IN (SELECT id FROM {SCHEDULES} WHERE action_kind = 'script' "
                            "AND project_id IS NULL)",))
        where, parameters = _where(filters)
        firings = [decode_row(item) for item in uow.connection.execute(
            f"SELECT * FROM {FIRINGS}{where} ORDER BY fired_at DESC, id DESC", parameters)]
        items, cursor = page(firings, args, self.namespace_of(ctx, args), "schedules_history",
                             key=lambda item: (item["fired_at"], item["id"]), reverse=True)
        return {"firings": [_firing_view(item, uow.connection) for item in items], "next_cursor": cursor}


def register(runtime, *, clock=utc_clock, runs: WorkflowRuns | None = None):
    runtime.schedules = ScheduleOperations(runtime, clock=clock, runs=runs).register()
    return runtime.schedules
