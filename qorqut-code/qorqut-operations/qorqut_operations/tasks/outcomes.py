"""The required outcomes of a Task, each settled on its own by evidence: the owner decides it, or the agent that recorded it reports it
``verified``. Any other agent only reports progress. A verified one that proves wrong is reopened by its recorder or the coordinator,
and one that the owner settled by the owner alone."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from qorqut_operations.application.plans import DATE, IDENTITY, PlanBuilder, apply_records, ref, require_revision, schema, timestamp
from qorqut_operations.application.registry import CatalogEntry, OperationDescriptor
from qorqut_operations.contracts import DomainError, new_id, plain, utc_text
from qorqut_operations.discussion.events import emit_event
from qorqut_operations.discussion.follows import ThreadItem
from qorqut_operations.discussion.threads import plan_comment
from qorqut_operations.errors import require
from qorqut_operations.global_agents import is_coordinator
from qorqut_operations.project_lifecycle import is_installation_owner
from . import events, links
from .models import is_date, normalize_snooze
from .outcome_schema import PROJECT_UNRESOLVED_OUTCOMES, STALE_TASK_REOPEN
from .schema import CLOSED_STATES
from .scope import COMMON, SCOPE, task_context
from .snooze import recipients
from .types import attributes

NAMES = ADD, REPORT, DECIDE = "tasks_outcome_add", "tasks_outcome_report", "tasks_outcome_decide"
OWNER_ONLY = frozenset({"dashboard", "worker"})
ENTRIES = (*(CatalogEntry(name, False, "records") for name in (ADD, REPORT)),
           CatalogEntry(DECIDE, False, "records", OWNER_ONLY, owner_only=True))
SETTLED = ("satisfied", "waived")
UNDELIVERED = "Verification delivery blocked: no eligible responsible agent"
NAMED_OUTCOMES = 20
REOPENED = "reopened"
REPORTS = ("verified", "worker_reported", "unverified")
# The owner's decisions, with the label of the evidence and the state that each gives.
DECISIONS = {"confirm": ("owner_confirmed", "satisfied"), "waive": ("owner_waived", "waived"), "reopen": ("owner_reopened", "open")}
TEXT = {"type": "string", "minLength": 1, "maxLength": 2000}
WHEN = {"type": "string", "maxLength": 64}
REVISION = {"type": "integer", "minimum": 1}
MAXIMUM_ATTEMPTS = 5
SAME_REVISION = "expected_outcome_revision"


def owner(ctx, uow):
    principal = uow.repository("principals").get(ctx.principal_id)
    require(ctx.principal_kind == "human" and is_installation_owner(uow.connection, ctx.principal_id) and principal and principal["active"],
            "Only the authenticated installation owner can confirm, waive or reopen an outcome", "forbidden")


def item(uow, task_id, outcome_id):
    found = uow.repository("task_outcomes").get(outcome_id)
    require(found and found["task_id"] == task_id, "Acceptance item does not belong to this Task", "not_found")
    return found


def read_items(uow, task_id):
    return [dict(row) for row in uow.connection.execute(
        "SELECT o.*, e.label AS evidence_label, e.reference AS evidence_reference, e.recorded_by AS evidence_recorded_by "
        "FROM task_outcomes o LEFT JOIN task_outcome_evidence e ON e.id=o.evidence_id WHERE o.task_id=? ORDER BY o.created_at,o.id",
        (task_id,))]


def open_outcome_warnings(application, ctx, references, uow):
    """For an operation that closed something: the outcomes still open on the ``(project_id, task_id)`` Tasks that the caller may read."""
    operations, found = SimpleNamespace(application=application), []
    for project_id, task_id in dict.fromkeys(references):
        unsettled = [row for row in read_items(uow, task_id) if row["state"] not in SETTLED]
        try:
            if unsettled:
                links.resolve(operations, ctx, {"project_id": project_id, "task_id": task_id}, uow)
        except DomainError as error:
            if error.code not in links.HIDDEN:
                raise
            continue
        found += unsettled
    more = len(found) - NAMED_OUTCOMES
    return (*(f"Outcome {row['id']} on Task {row['task_id']} is still open: {row['description'][:200]} "
              f"(next_check_at: {row['next_check_at'] or 'not set'})" for row in found[:NAMED_OUTCOMES]),
            *([f"{more} more outcomes are still open and not named here."] if more > 0 else []))


def guard_plan(ctx, plan, uow):
    """Runs for every plan of records: only the outcome operations write outcomes, and none writes evidence its caller cannot give."""
    written = [change for change in plan.changes if change.resource.resource_type in ("task_outcomes", "task_outcome_evidence")]
    if not written:
        return
    operation, allowed = plan.operation_name, REPORTS
    require(operation in NAMES, "Acceptance records require their dedicated outcome operation", "forbidden")
    if operation == DECIDE:
        owner(ctx, uow)
        allowed = [label for label, _ in DECISIONS.values()]
    for change in written:
        if change.resource.resource_type == "task_outcomes":
            continue
        label = change.values.get("label")
        if label == "verified" and operation == REPORT:
            found = uow.repository("task_outcomes").get(change.values.get("outcome_id"))
            require(found and found["created_by"] == ctx.principal_id, "Only the agent that recorded this outcome can mark it verified",
                    "forbidden")
        require(change.action == "insert" and label in allowed and change.values.get("recorded_by") == ctx.principal_id,
                "An agent report cannot mint verified or owner evidence", "forbidden")


def check_task_write(uow, change):
    """Runs just before each row of a plan is written, and says what the triggers of ``outcome_schema`` would only refuse."""
    table, action, identity = change.resource.resource_type, change.action, change.resource.resource_id
    if (table, action) == ("projects", "update") and change.values.get("archived_at") is not None:
        require(not uow.connection.execute(PROJECT_UNRESOLVED_OUTCOMES.format(project_id="?"), (identity,)).fetchone(),
                "The project or a subproject still has required outcomes. Resolve them before archiving.", "unresolved_outcomes")
    task = uow.repository("tasks", project_id=change.resource.project_id).get(identity) if (
        table == "tasks" and action in ("update", "delete")) else None
    if not task:
        return
    proposed = {**task, **plain(change.values)}

    def place(row):
        typed = attributes(row)
        return row.get("parent_id"), typed["task_type"], typed["record_type"]

    closes = proposed["status"] in CLOSED_STATES
    if action == "delete" or closes or proposed.get("archived") or place(proposed) != place(task):
        unresolved = [row[0] for row in uow.connection.execute(
            "WITH RECURSIVE descendants(id) AS (SELECT ? UNION SELECT t.id FROM tasks t JOIN descendants d ON t.parent_id=d.id) "
            "SELECT o.id FROM task_outcomes o JOIN descendants d ON o.task_id=d.id WHERE o.state NOT IN ('satisfied','waived') LIMIT 20",
            (identity,))]
        require(not unresolved, "Required outcomes remain unresolved. Record matching proof or a linked owner waiver; keep the remaining "
                "work visible.", "unresolved_outcomes", details={"outcome_ids": unresolved})
    if task["status"] in CLOSED_STATES and not closes:
        require(not uow.connection.execute(STALE_TASK_REOPEN.format(task_id="?"), (identity,)).fetchone(),
                "The required results of this Task are settled; a status change alone does not reopen it. Reopen the wrong one: an agent "
                'with tasks_outcome_report label="reopened" and the reason in reference (ids: tasks_get include_settled_outcomes=true), '
                "the owner on the Task. What the owner settled, only they reopen.", "settled_outcomes")


class OutcomeOperations:
    def __init__(self, tasks):
        self.tasks = tasks

    def descriptors(self):
        followup = {"next_actor_id": IDENTITY, "next_check_at": WHEN}
        named = {"task_id": IDENTITY, "outcome_id": IDENTITY, SAME_REVISION: REVISION}

        def operation(name, properties, required, more="", **options):
            return OperationDescriptor(
                name, schema({**SCOPE, **properties}, required), **COMMON, locate_scope=self.tasks.lookup, supports_signoff=False, description=(
                    "Track each required outcome independently. A worker report or job acceptance is not completion. The agent that "
                    'recorded an outcome settles it with tasks_outcome_report label="verified" once it has checked the result itself; '
                    "confirm/waive requires the authenticated owner." + more), **options,
                prepare=lambda ctx, args, options, uow: self.prepare(name, ctx, args, options, uow), apply=self.apply,
                validate_targets=guard_plan)

        return (
            operation(ADD, {"task_id": IDENTITY, "outcome_key": {"type": "string", "minLength": 1, "maxLength": 200}, "description": TEXT,
                            "source_ref": TEXT, "evidence_key": TEXT, "evidence_requirement": TEXT, "due": DATE, **followup},
                      ("task_id", "outcome_key", "description", "source_ref", "evidence_key", "evidence_requirement", *followup),
                      " Use outcome_key on retry."),
            operation(REPORT, {**named, "evidence_key": TEXT, "reference": TEXT, "label": {"enum": [*REPORTS, REOPENED]}, "blocker": TEXT,
                               **followup}, (*named, "evidence_key", "reference", "label"),
                      " Copy outcome_id from id, expected_outcome_revision from revision, and evidence_key from the Task outcomes[]. A "
                      'verified result that proves wrong: label="reopened" with the reason in reference opens it and its closed Task '
                      "again; the Task keeps the reason. For every label but verified, provide next_actor_id and next_check_at."),
            operation(DECIDE, {**named, "decision": {"enum": [*DECISIONS]}, "reason": TEXT, **followup}, (*named, "decision", "reason"),
                      owner_only=True, owner_session=True, exposure=OWNER_ONLY))

    def next_check(self, ctx, args, uow, builder):
        """The columns of an outcome that stays open: who looks at it next, and when."""
        missing = [name for name in ("next_actor_id", "next_check_at") if not args.get(name)]
        require(not missing, f"An unresolved outcome needs next_actor_id and next_check_at; missing: {', '.join(missing)}. Supply the "
                "responsible actor and check time; do not guess either.")
        self.tasks.assignee(ctx, args["next_actor_id"], uow, builder)
        return {"next_actor_id": args["next_actor_id"], "next_check_at": normalize_snooze(args["next_check_at"], builder.at),
                "check_attempts": 0, "last_event_id": None}

    def prepare(self, operation, ctx, args, options, uow):
        ctx = task_context(ctx, args, uow)
        task = self.tasks.require(ctx, uow, args["task_id"])
        builder = PlanBuilder(ctx, operation, args, "Record required outcome", clock=self.tasks.clock)
        builder.expect(ref("tasks", task["id"], ctx.project_id), task)
        if operation == ADD:
            self._plan_new(ctx, task, args, uow, builder)
            return builder.build()
        outcome = item(uow, task["id"], args["outcome_id"])
        require_revision(outcome, args[SAME_REVISION], argument=SAME_REVISION)
        plan = self._decided if operation == DECIDE else self._reported
        reopening, label, reference, changes = plan(ctx, task, outcome, args, uow, builder)
        evidence = {"id": new_id(), "outcome_id": outcome["id"], "outcome_revision": outcome["revision"],
                    "evidence_key": outcome["evidence_key"], "label": label, "reference": reference, "recorded_by": ctx.principal_id,
                    "created_at": builder.at}
        builder.record("task_outcome_evidence", evidence["id"], None, evidence, project_id=None)
        builder.record("task_outcomes", outcome["id"], outcome, {**changes, "evidence_id": evidence["id"], "updated_at": builder.at},
                       project_id=None)
        # An open outcome stands on an open Task, below open Tasks.
        while reopening and task:
            closed = task["status"] in CLOSED_STATES
            if closed or task["archived"]:
                builder.record("tasks", task["id"], task, {"status": "open" if closed else task["status"], "archived": False,
                                                           "updated_at": builder.at})
            else:
                builder.expect(ref("tasks", task["id"], ctx.project_id), task)
            task = self.tasks.require(ctx, uow, task["parent_id"]) if task.get("parent_id") else None
        return builder.build()

    def _plan_new(self, ctx, task, args, uow, builder):
        identity = str(uuid5(NAMESPACE_URL, f"qorqut-outcome:{task['id']}:{args['outcome_key']}"))
        definition = {name: args.get(name) for name in (
            "outcome_key", "description", "source_ref", "evidence_key", "evidence_requirement", "due")}
        if existing := uow.repository("task_outcomes").get(identity):
            require(definition.items() <= existing.items(), "The stable outcome key already names a different requirement",
                    "idempotency_conflict")
            builder.expect(ref("task_outcomes", identity, None), existing)
            return
        require(definition["due"] is None or is_date(definition["due"]), "Outcome due is a requested YYYY-MM-DD deadline")
        builder.record("task_outcomes", identity, None, {
            "id": identity, "task_id": task["id"], **definition, "state": "open", **self.next_check(ctx, args, uow, builder),
            "created_by": ctx.principal_id, "created_at": builder.at, "updated_at": builder.at}, project_id=None)

    def _decided(self, ctx, task, outcome, args, uow, builder):
        """Whether it reopens the outcome, the label and the reference of the evidence, and the changes of the outcome."""
        owner(ctx, uow)
        reopening, settled = args["decision"] == "reopen", outcome["state"] in SETTLED
        require(reopening or not settled, "Outcome is already settled; stale input cannot change its disposition", "revision_conflict")
        require(settled or not reopening, "Only a settled outcome needs reopening")
        label, state = DECISIONS[args["decision"]]
        return reopening, label, args["reason"], {"state": state, "blocker": None, "next_check_at": None,
                                                  **(self.next_check(ctx, args, uow, builder) if reopening else {})}

    def _reported(self, ctx, task, outcome, args, uow, builder):
        """The same for the report of an agent."""
        label, reference, recorder = args["label"], args["reference"], outcome["created_by"] == ctx.principal_id
        reopening = label == REOPENED
        if reopening:
            require(outcome["state"] in SETTLED, "Only a settled outcome needs reopening")
            require(uow.repository("task_outcome_evidence").get(outcome["evidence_id"], required=True)["label"] == "verified",
                    "The owner settled this outcome; only the owner reopens it, on the Task in the dashboard", "forbidden")
            require(recorder or is_coordinator(uow.connection, ctx.principal_id),
                    "Only the agent that recorded this outcome, or Ordubashy, can reopen it; tell them the reason", "forbidden")
        require(reopening or outcome["state"] not in SETTLED, "This outcome is settled and a report does not change it. If the result is "
                'wrong, reopen it with label="reopened" and the reason in reference', "revision_conflict",
                current_revision=outcome["revision"])
        require(args["evidence_key"] == outcome["evidence_key"], "evidence_key does not match this outcome. Read this Task with tasks_get "
                "and use the current evidence_key and evidence_requirement for that outcome; only report evidence that actually "
                "satisfies the requirement.")
        if label == "verified":
            require(recorder, "Only the agent that recorded this outcome can mark it verified; report it as worker_reported", "forbidden")
            return False, label, reference, {"state": "satisfied", "blocker": None, "next_check_at": None}
        blocker = args.get("blocker")
        changes = {"state": "blocked" if blocker else "open", "blocker": blocker, **self.next_check(ctx, args, uow, builder)}
        if reopening:
            # The next report replaces the evidence, so the reason also goes to the Task's discussion.
            label, reference = "unverified", "Reopened: " + reference
            plan_comment(ctx, uow, builder, ThreadItem(ctx.project_id, "task", task["id"]), note=reference, summary=None, refs=(),
                         relay=None, resolve=lambda refs: None, operation_name="tasks_comment", outcome=True)
        return reopening, label, reference, changes

    def apply(self, ctx, plan, uow):
        args = plan.arguments
        ctx, task_id, tasks = task_context(ctx, args, uow), args["task_id"], self.tasks
        guard_plan(ctx, plan, uow)
        tasks.require(ctx, uow, task_id)
        comments = [plain(change.values) for change in plan.changes if change.resource.resource_type == "thread_messages"]
        written = [change.resource.resource_id for change in plan.changes
                   if (change.resource.resource_type, change.action) == ("tasks", "update")]
        before = {identity: events.state(uow, ctx.project_id, identity)
                  for identity in dict.fromkeys(written + [task_id] * bool(comments))}
        apply_records(ctx, plan, uow)
        notice = None
        if plan.operation_name == DECIDE:
            task, outcome = tasks.require(ctx, uow, task_id), item(uow, task_id, args["outcome_id"])
            notice = {"targets": outcome_targets(uow, tasks.ports.routing, task, outcome),
                      "summary": f"Owner outcome decision: {args['decision']}. Read the named Task outcome.",
                      "marker": {"outcome_decision": {"outcome_id": outcome["id"], "evidence_id": outcome["evidence_id"],
                                                      "revision": outcome["revision"], "decision": args["decision"]}}}
            if task_id not in before:  # the Task itself did not change
                events.announce(uow, tasks.ports.routing, ctx.project_id, task, ctx.principal_id, ["outcome_decided"], responsibility=True,
                                **notice)
        for identity, earlier in before.items():
            # The Tasks above it get their history, and only the named one an event.
            named = identity == task_id
            tasks.announce(ctx, uow, plan, earlier, events.state(uow, ctx.project_id, identity), comments if named else [], emit=named,
                           outcome_notice=notice if named else None)
        return tasks.read("tasks_get", ctx, {"task_id": task_id}, uow)


def record_verified(uow, *, outcome_id, expected_revision, evidence_key, reference, recorded_by, now=None):
    """For a host that has read back from the provider that exactly this requirement holds."""
    from qorqut_operations.signoffs.dependencies import note_write
    uow.require_write()
    outcomes, at, identity = uow.repository("task_outcomes"), now or timestamp(), new_id()
    found = outcomes.get(outcome_id, required=True)
    require_revision(found, expected_revision)
    require(found["state"] not in SETTLED and found["evidence_key"] == evidence_key and str(reference).strip(),
            "Proof must match the unresolved exact outcome")
    uow.repository("task_outcome_evidence").insert({
        "id": identity, "outcome_id": outcome_id, "outcome_revision": expected_revision, "evidence_key": evidence_key, "label": "verified",
        "reference": reference, "recorded_by": recorded_by, "created_at": at})
    updated = outcomes.update(outcome_id, {"state": "satisfied", "evidence_id": identity, "next_check_at": None, "blocker": None,
                                           "updated_at": at}, expected_revision=expected_revision)
    note_write(uow, "outcome", outcome_id, found, updated)
    return updated


def outcome_targets(uow, routing, task, outcome):
    targets, actor = {*recipients(uow, routing, task)}, uow.repository("principals").get(outcome["next_actor_id"])
    if actor:
        targets |= {actor["id"]} if actor["kind"] == "agent" else {*routing.snooze_routes(uow, task["project_id"], task, [actor["id"]])}
    return targets


def _reported(outcome):
    """The block somebody reported on this outcome, without what a failed delivery added behind it; None when nobody did."""
    if outcome["state"] != "blocked":
        return None
    return (outcome["blocker"] or "").partition(UNDELIVERED)[0].removesuffix("; ") or None


def reconcile_outcomes(uow, routing, *, now=None, limit=500):
    """Wakes the responsible agents once for each check time that has passed. When nobody could be told it tries again, later each
    time and five times in all. It leaves the revision alone, so that a report made from the earlier reading still counts."""
    uow.require_write()
    require(type(limit) is int and 1 <= limit <= 5000, "Outcome check batch size is between 1 and 5000")
    at, result = now or timestamp(), []
    for row in uow.connection.execute("SELECT * FROM task_outcomes WHERE state NOT IN ('satisfied','waived') AND next_check_at<=? "
                                      "ORDER BY next_check_at,id LIMIT ?", (at, limit)).fetchall():
        task = uow.connection.execute("SELECT * FROM tasks WHERE id=?", (row["task_id"],)).fetchone()
        if not task:
            continue
        outcome, task = dict(row), dict(task)
        event_id = emit_event(uow, project_id=task["project_id"], source_type=events.SOURCE_TYPE, source_id=task["id"],
                              source_revision=task["revision"], actor_id=None, event_type="outcome_verification_due",
                              summary="Required outcome needs verification: " + outcome["description"],
                              required=outcome_targets(uow, routing, task, outcome))
        attempt = min(outcome["check_attempts"] + 1, MAXIMUM_ATTEMPTS)
        told, exhausted, next_check, state = event_id is not None, attempt == MAXIMUM_ATTEMPTS, None, outcome["state"]
        reported = _reported(outcome)
        if told:
            if UNDELIVERED in (outcome["blocker"] or ""):
                state, outcome["blocker"] = "blocked" if reported else "open", reported
            blocker = outcome["blocker"] or "Check time passed: record proof or set a new check time"
        else:
            state = "blocked"
            blocker = "; ".join([*([reported] if reported else []), UNDELIVERED, *(["retry limit reached"] if exhausted else [])])
            if not exhausted:
                next_check = utc_text(datetime.fromisoformat(at) + timedelta(minutes=5 * 2 ** (attempt - 1)))
        uow.connection.execute("UPDATE task_outcomes SET next_check_at=?,check_attempts=?,last_event_id=?,state=?,blocker=?,updated_at=? "
                               "WHERE id=?", (next_check, attempt, event_id, state, blocker, at, outcome["id"]))
        result.append({"task_id": task["id"], "outcome_id": outcome["id"], "event_id": event_id, "blocked": not told})
    return result
