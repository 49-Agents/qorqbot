from datetime import timedelta
import json

from qorqut_operations.application.plans import page, page_position
from qorqut_operations.background.service import OPEN_STATES
from qorqut_operations.contracts import DomainError, canonical_hash
from qorqut_operations.storage.repositories import decode_row

# The runs of one Global firing belong together by its slot or recorded group, never by their times alone.
GROUP_KEY = """CASE WHEN namespace='global' THEN json_array(namespace,routine_id,trigger,
    COALESCE(NULLIF(slot,''),NULLIF(json_extract(result_json,'$.fire'),''),
        NULLIF(json_extract(result_json,'$.run_group_id'),''),id)) ELSE json_array(id) END"""


def _scope(ctx, args):
    clause, values = "project_id IS ?", [ctx.project_id]
    if args.get("scope") == "global":
        values = sorted(ctx.allowed_project_ids)
        clause = f"namespace='global' AND (project_id IS NULL OR project_id IN ({','.join('?' * len(values)) or 'NULL'}))"
    for name, condition in (("routine_id", "routine_id=?"), ("since", "started_at>=?")):
        if args.get(name):
            clause += f" AND {condition}"
            values.append(args[name])
    return clause, values


def _activity(uow, ctx, args, now):
    """The ``recent`` runs, with every member of each firing they belong to, or the firings of the last 48 ``hourly`` slots."""
    clause, values = _scope(ctx, args)
    if args.get("scope") != "global":
        clause += " AND namespace!='global'"
    # Firings are formed before any is left out, so an old or failed member still counts for its firing.
    scoped = f"WITH scoped AS (SELECT *, rowid AS scan_rowid, {GROUP_KEY} AS group_key FROM routine_runs WHERE {clause}) "
    hourly, having, since = args["view"] == "hourly", "", []
    if hourly:
        having = " HAVING julianday(MAX(COALESCE(finished_at,started_at)))>=julianday(?)"
        start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=47)
        since = [start.isoformat().replace("+00:00", "Z")]
    groups = [dict(row) for row in uow.connection.execute(f"""{scoped}SELECT group_key,namespace,routine_id,
        MIN(started_at) AS start, MAX(COALESCE(finished_at,started_at)) AS end,
        CASE WHEN SUM({OPEN_STATES})>0 THEN 'running' WHEN SUM(state='failed')>0 THEN 'failed'
             WHEN SUM(state='cancelled')>0 THEN 'cancelled' ELSE 'succeeded' END AS state
        FROM scoped GROUP BY group_key{having}""", [*values, *since])]
    if hourly:
        for group in groups:
            del group["group_key"]
        return {"items": groups}

    def newest(group):
        key = json.loads(group["group_key"])
        return group["start"], "global-" + canonical_hash(key) if group["namespace"] == "global" else key[0]

    chosen = [group["group_key"] for group in sorted(groups, key=newest, reverse=True)[:args.get("limit", 50)]]
    # Ordered by the rowid so that no index can change the order.
    found = uow.connection.execute(
        f"{scoped}SELECT * FROM scoped WHERE group_key IN ({','.join('?' * len(chosen))}) ORDER BY scan_rowid", [*values, *chosen])
    return {"items": [{name: value for name, value in decode_row(row).items() if name not in ("group_key", "scan_rowid")}
                      for row in found]}


def _costs(uow, clause, values):
    def add(totals, key, amount):
        totals[key] = round(totals.get(key, 0) + amount, 8)

    total, count, routines, projects = 0, 0, {}, {}
    for row in uow.connection.execute(f"SELECT namespace,routine_id,project_id,cost_json FROM routine_runs WHERE {clause}", values):
        amount = json.loads(row["cost_json"]).get("usd", 0)
        total, count = total + amount, count + 1
        add(routines, f"{row['namespace']}/{row['routine_id']}", amount)
        add(projects, row["project_id"] or "global", amount)
    return {"usd": round(total, 8), "runs": count, "routines": routines, "projects": projects}


def history(uow, ctx, args, now):
    """The runs of a project, or of the Global routines with ``scope: global``: grouped by ``view``, their ``costs``, or a page."""
    if args.get("view"):
        return _activity(uow, ctx, args, now)
    clause, values = _scope(ctx, args)
    if args.get("costs"):
        return _costs(uow, clause, values)
    paging = args, None if args.get("scope") == "global" else ctx.project_id, "routines_runs"
    _, after = page_position(*paging)
    if after is not None:
        if [type(value) for value in after] != [str, str]:
            raise DomainError("validation_error", "Invalid routine history cursor")
        clause += " AND (created_at,id)<(?,?)"
        values += after
    found = uow.connection.execute(f"SELECT * FROM routine_runs WHERE {clause} ORDER BY created_at DESC,id DESC LIMIT ?",
                                   [*values, args.get("limit", 50) + 1])
    items, cursor = page([decode_row(row) for row in found], *paging)
    return {"items": items, "next_cursor": cursor}
