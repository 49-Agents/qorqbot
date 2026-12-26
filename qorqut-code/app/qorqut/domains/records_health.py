import json
from datetime import timedelta

from qorqut.management.identity import configured_ordubashy, installation_owner
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError
from qorqut_operations.project_lifecycle import in_active_project
from qorqut_operations.tasks.lifecycle import CHILD_LIMIT
from qorqut_operations.tasks.types import IDENTIFIER, LINE_LIMIT

RETYPE_BATCH = 150
REPAIRS = ("record_worker", "remove_entry", "set_status_line", "retype_crm_record")
WORKING_STALE = timedelta(days=1)
PARKED_STALE = timedelta(days=7)
DESCRIPTION = ("Owner and coordinator read. Counts where Todo boards, reminders, Focus cards and CRM rows disagree "
               "with the Tasks they point at, with a few examples of each; summary lists the non-zero counts. Changes "
               "nothing.")
RECONCILE_DESCRIPTION = ("Owner and coordinator, once after an upgrade. Applies the repairs that records_health lists: records "
                         "each Todo board's agent as a worker of the open Tasks on its board, removes Todo entries for closed "
                         "or archived Tasks, moves each Task card's text to the Task's status line, and stores the open CRM row "
                         "records that are typed as work as Customer records (at most 150 a call; call again while "
                         "retype_remaining is above 0). repairs names the ones to apply; all when omitted. Read "
                         "records_health first; it shows exactly what this will change.")

# SQL over ``tasks t``. The stored status is read, not the Signoff projection, which shows closed Tasks as needs_input.
ACTIVE = in_active_project("t.project_id")
_PLAIN = "coalesce(json_extract({}.fields_json,'$.\"$task\".task_type'),'task')='task'"
WORK = f"t.archived=0 AND {_PLAIN.format('t')} AND {ACTIVE}"
OPEN = "t.status NOT IN ('done','cancelled')"
CLOSED = "t.status IN ('done','cancelled')"
_ENTRY = ("attention_memberships m JOIN tasks t ON t.project_id IS m.task_project_id AND t.id=m.task_id "
          "AND t.created_at=m.task_created_at WHERE ")
_UNRECORDED = (f"{_ENTRY}{OPEN} AND t.archived=0 AND {ACTIVE} "
               "AND NOT EXISTS (SELECT 1 FROM json_each(t.worker_ids_json) w WHERE w.value=m.agent_id)")
_OPEN_WORK = f"tasks t WHERE {WORK} AND {OPEN}"
_PARKED = f"tasks t WHERE {WORK} AND t.status IN ('waiting','blocked')"
_CRM_WORK = ("crm_entries e JOIN tasks t ON t.project_id IS e.record_project_id AND t.id=e.record_task_id "
             f"WHERE e.removed=0 AND {WORK} AND {OPEN}")


def _pointing(table, column):
    return (f"{table} JOIN tasks t ON t.id=json_extract({column},'$.id') AND t.project_id IS json_extract({column},'$.project_id') "
            f"WHERE json_extract({column},'$.type')='task' AND {ACTIVE}")


_CARDS = f"{_pointing('focus_cards f', 'f.source_json')} AND f.archived=0"

# name -> (what it means, FROM ... WHERE ..., extra example column); :working_before and :parked_before are bound timestamps
CHECKS = {
    "todo_on_closed_task": ("Todo entries whose Task is done or cancelled", f"{_ENTRY}{CLOSED} AND {ACTIVE}", "m.agent_id"),
    "todo_on_archived_task": ("Todo entries whose Task is archived", f"{_ENTRY}{OPEN} AND t.archived=1 AND {ACTIVE}",
                              "m.agent_id"),
    "todo_holder_not_worker": ("Todo entries on an open Task whose board agent is not a recorded worker", _UNRECORDED,
                               "m.agent_id"),
    "open_under_closed_parent": (
        "Open work Tasks whose parent is done or cancelled",
        "tasks t JOIN tasks p ON p.project_id IS t.project_id AND p.id=t.parent_id "
        f"WHERE {WORK} AND {OPEN} AND p.status IN ('done','cancelled')", None),
    "open_without_worker": ("Open work Tasks with no recorded worker",
                            f"{_OPEN_WORK} AND json_array_length(t.worker_ids_json)=0", None),
    "working_untouched": ("Work Tasks marked working and not written for over a day",
                          f"tasks t WHERE {WORK} AND t.status='working' AND t.updated_at<:working_before", None),
    "parked_without_wake_time": ("Work Tasks waiting or blocked with neither a snooze nor a due date",
                                 f"{_PARKED} AND t.snoozed_until IS NULL AND t.due IS NULL", None),
    "parked_untouched": ("Work Tasks waiting or blocked and not written for over a week",
                         f"{_PARKED} AND t.updated_at<:parked_before", None),
    "reminder_on_closed_task": (
        "Live reminders linked to a done or cancelled Task",
        f"{_pointing('reminders r', 'r.linked_item_json')} AND {CLOSED} "
        "AND EXISTS (SELECT 1 FROM schedules rs WHERE rs.id=r.id AND rs.status!='ended')", "r.id AS reminder_id"),
    "focus_card_on_closed_task": ("Focus cards still shown for a done or cancelled Task", f"{_CARDS} AND {CLOSED}",
                                  "f.id AS card_id"),
    "crm_record_typed_as_work": ("CRM row records stored as open work Tasks", _CRM_WORK, "e.table_id"),
    "parent_with_many_open_children": (
        f"Tasks with more than {CHILD_LIMIT} open work Tasks directly under them (a list kept as Tasks)",
        "tasks t JOIN (SELECT c.project_id AS scope, c.parent_id AS parent, COUNT(*) AS open_children FROM tasks c "
        "WHERE c.parent_id IS NOT NULL AND c.archived=0 AND c.status NOT IN ('done','cancelled') "
        f"AND {_PLAIN.format('c')} GROUP BY c.project_id, c.parent_id HAVING COUNT(*)>{CHILD_LIMIT}) k "
        f"ON k.scope IS t.project_id AND k.parent=t.id WHERE {ACTIVE}", "k.open_children")}
TOTALS = {"open_work_tasks": _OPEN_WORK,
          "todo_entries": f"attention_memberships m WHERE {in_active_project('m.task_project_id')}"}


def disagreements(connection, now):
    moments = {"working_before": timestamp(lambda: now - WORKING_STALE), "parked_before": timestamp(lambda: now - PARKED_STALE)}

    def counted(body):
        bound = {name: value for name, value in moments.items() if f":{name}" in body}
        return bound, connection.execute(f"SELECT COUNT(*) FROM {body}", bound).fetchone()[0]

    checks = {}
    for name, (meaning, body, extra) in CHECKS.items():
        bound, count = counted(body)
        columns = "t.project_id, t.id AS task_id, t.title, t.status" + (f", {extra}" if extra else "")
        examples = _listed(connection, f"SELECT {columns} FROM {body} ORDER BY t.updated_at DESC, t.id LIMIT 5",
                           bound) if count else []
        checks[name] = {"count": count, "meaning": meaning, "examples": examples}
    return {"as_of": timestamp(lambda: now), "totals": {name: counted(body)[1] for name, body in TOTALS.items()},
            "checks": checks, "disagreements": sum(check["count"] for check in checks.values()),
            "summary": [f"{check['count']} — {check['meaning']}" for check in checks.values() if check["count"]]}


def _listed(connection, sql, parameters=()):
    found = connection.execute(sql, parameters)
    names = [column[0] for column in found.description]
    return [dict(zip(names, row)) for row in found]


def _repairs(connection):
    """The full list behind each repair of ``records_reconcile``, and the status lines somebody has to write."""
    entry = "SELECT m.id AS membership_id, m.agent_id, t.project_id, t.id AS task_id, t.title FROM "
    order = " ORDER BY t.project_id, t.id"
    found = {
        "record_worker": _listed(connection, f"{entry}{_UNRECORDED}{order}, m.agent_id"),
        # Unlike every check, this one does reach into archived projects: no board keeps an entry there.
        "remove_entry": _listed(connection, f"{entry}{_ENTRY}{CLOSED} OR t.archived=1 OR NOT {ACTIVE}{order}, m.agent_id"),
        "set_status_line": [], "status_line_needs_rewrite": [],
        "retype_crm_record": _listed(
            connection, f"SELECT DISTINCT t.project_id, t.id AS task_id, t.title FROM {_CRM_WORK}{order}")}
    for card in _listed(connection, "SELECT f.id AS card_id, t.project_id, t.id AS task_id, t.title, f.reason AS text, "
                                    f"t.fields_json FROM {_CARDS} AND coalesce(f.reason,'')<>'' ORDER BY f.position, f.id"):
        if (json.loads(card.pop("fields_json") or "{}").get("$task") or {}).get("status_line"):
            continue
        card["text"] = text = " ".join(card["text"].split())
        fits = len(text) <= LINE_LIMIT and not IDENTIFIER.search(text)
        found["set_status_line" if fits else "status_line_needs_rewrite"].append(card)
    return found


# What the health operations share: read or run in Global, by tool or from the dashboard.
HEALTH = dict(scope_kinds=frozenset({"global"}), global_capability="read_global_context", supports_signoff=False,
              exposure=frozenset({"mcp", "dashboard"}), resolve_namespace=lambda ctx, args: "global")


def owner_or_coordinator(ctx, uow, refusal):
    if ctx.principal_id not in {installation_owner(uow), configured_ordubashy(uow)} - {None}:
        raise DomainError("forbidden", refusal)


class RecordsHealth:
    def __init__(self, *, clock=utc_clock):
        self.clock = clock
        self.attention = self.focus_board = None

    def bind(self, attention, focus_board):
        """Reconciling needs both boards, which the runtime builds later."""
        self.attention, self.focus_board = attention, focus_board
        return self

    def register(self, registry):
        registry.register(OperationDescriptor("records_health", schema({"scope": {"const": "global"}}), effect_kind="read",
                                              description=DESCRIPTION, read=self.read, **HEALTH))
        registry.register(OperationDescriptor("records_reconcile", schema({"scope": {"const": "global"}, "repairs": {
            "type": "array", "items": {"enum": list(REPAIRS)}, "minItems": 1, "uniqueItems": True,
            "description": "The repairs to apply, by the names records_health lists them under. All of them when omitted."}}),
            description=RECONCILE_DESCRIPTION, prepare=self.prepare, apply=self.apply, **HEALTH))
        return self

    @staticmethod
    def allowed(ctx, uow):
        owner_or_coordinator(ctx, uow, "Record health is read and reconciled by the owner or the coordinator")

    def read(self, ctx, args, options, uow):
        self.allowed(ctx, uow)
        return {**disagreements(uow.connection, self.clock()), "repairs": {
            name: {"count": len(items), "examples": items[:20]} for name, items in _repairs(uow.connection).items()}}

    def prepare(self, ctx, args, options, uow):
        self.allowed(ctx, uow)
        if self.attention is None or self.focus_board is None:
            raise DomainError("operation_unavailable", "Todo boards and Focus are not installed")
        return PlanBuilder(ctx, "records_reconcile", args, "Reconcile records", clock=self.clock, namespace="global",
                           affected_scope={"kind": "global"}).build()

    def apply(self, ctx, plan, uow):
        self.allowed(ctx, uow)
        from qorqut.agents.attention import task_workers
        found, skipped, done = _repairs(uow.connection), [], dict.fromkeys(REPAIRS, 0)
        chosen = plan.arguments.get("repairs") or REPAIRS

        def write(ref, changes, outcome, agent_id=None):
            task = self.attention.task(ctx, ref, uow, lifecycle_only=True)
            # The write only records what already was, so the event it raises asks nothing of anyone.
            self.acknowledge(uow, self.attention.write_task(ctx, uow, ref, task["revision"], changes(task)), outcome, agent_id)

        def record_worker(item, ref):
            agent = item["agent_id"]
            write(ref, lambda task: {"worker_ids": sorted(task_workers(task) | {agent})},
                  "Reconciled: the Task was already on this agent's Todo board", agent)

        def set_status_line(item, ref):
            self.focus_board.write_status_line(ctx, ref, item["text"], uow)
            uow.connection.execute("UPDATE focus_cards SET reason='',revision=revision+1,updated_at=? WHERE id=?",
                                   (timestamp(self.clock), item["card_id"]))

        def retype(item, ref):
            write(ref, lambda task: {"task_type": "customer"},
                  "Reconciled: this CRM row is stored as a Customer record now, not as a piece of work")

        def repair(name, change, limit=None):
            for item in found[name][:limit] if name in chosen else ():
                try:
                    change(item, {"type": "task", "id": item["task_id"], "project_id": item["project_id"]})
                    done[name] += 1
                except DomainError as error:
                    skipped.append({**item, "repair": name, "code": error.code, "message": error.message})

        repair("record_worker", record_worker)
        stale = [item["membership_id"] for item in found["remove_entry"]]
        if stale and "remove_entry" in chosen:
            rows = uow.connection.execute(f"SELECT * FROM attention_memberships WHERE id IN ({','.join('?' * len(stale))}) "
                                          "ORDER BY agent_id,id", stale).fetchall()
            done["remove_entry"] = self.attention.release(uow, rows, ctx.principal_id, "Task closed or archived")
        repair("set_status_line", set_status_line)
        if done["set_status_line"]:
            uow.next_sequence("focus_board")
        repair("retype_crm_record", retype, RETYPE_BATCH)
        waiting = len(found["retype_crm_record"]) - RETYPE_BATCH if "retype_crm_record" in chosen else 0
        return {"applied": done, "skipped": skipped, "status_line_needs_rewrite": found["status_line_needs_rewrite"],
                "retype_remaining": max(0, waiting), "health": disagreements(uow.connection, self.clock())}

    def acknowledge(self, uow, task, outcome, agent_id=None):
        """Settles the inbox deliveries of the event this write of ``task`` raised, for one agent or for all."""
        uow.connection.execute(
            "UPDATE inbox_deliveries SET acknowledged_at=:at,outcome=:outcome WHERE acknowledged_at IS NULL "
            "AND (:agent IS NULL OR agent_id=:agent) AND event_id IN (SELECT id FROM inbox_events WHERE source_type='tasks' "
            "AND source_id=:id AND project_id IS :project AND source_revision=:revision)",
            {"at": timestamp(self.clock), "outcome": outcome, "agent": agent_id, "id": task["id"],
             "project": task["project_id"], "revision": task["revision"]})
