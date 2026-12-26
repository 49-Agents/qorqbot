from datetime import datetime, timedelta, timezone
import json

from qorqut_operations.contracts import canonical_hash

PENDING = frozenset({"queued", "running", "applying", "waiting_signoff", "cancel_requested"})


def _moment(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _pretty(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def run_view(row, *, projects=None, definitions=None):
    routine, state, project, end = row["routine_id"], row["state"], row.get("project_id"), row.get("finished_at")
    result, costs = row.get("result_json", {}), row.get("cost_json", {})
    data, error = result.get("data") or {}, result.get("error")
    definition = (definitions or {}).get((row["namespace"], routine), {}) | result.get("definition", {})
    models = dict.fromkeys(call["model"] for call in costs.get("calls") or () if call.get("model"))
    model = ", ".join(models) or costs.get("model")
    problem = result.get("stderr_tail") or (error.get("message") if isinstance(error, dict) else error) or ""
    if data.get("errors"):
        problem = (problem and problem + "\n") + _pretty(data["errors"])
    member = {
        "id": row["id"], "project_id": project, "slug": (projects or {}).get(project, project) if project else "root",
        "ok": state == "succeeded", "state": state, "model": model,
        "stdout_tail": result.get("stdout_tail") or data.get("stdout") or (_pretty(data) if data else ""),
        "stderr_tail": problem, "rc": data.get("returncode", result.get("rc")), "usd": costs.get("usd", 0),
        "error": error, "job_id": result.get("job_id")}
    return {
        **row, "run": row["id"], "routine": routine, "name": definition.get("name", routine),
        "zone": definition.get("timezone"), "scope": "global" if row["namespace"] == "global" else "project",
        "start": row["started_at"], "end": end,
        "seconds": max(0, int((_moment(end) - _moment(row["started_at"])).total_seconds())) if end else 0,
        "usd": member["usd"], "ok": member["ok"], "running": state in PENDING, "job_id": member["job_id"],
        "error": error, "rc": member["rc"], "usage_complete": costs.get("calls") is not None or bool(model),
        "runs": [member]}


def _group_state(states):
    if PENDING & states:
        return "running"
    return next((state for state in ("failed", "cancelled") if state in states), "succeeded")


def recent_runs(rows, *, limit=50, projects=None, definitions=None):
    groups = {}
    for row in rows:
        key = (row["id"],)
        if row["namespace"] == "global":
            # Only a recorded common fire or group joins runs; neither a missing slot nor a date does.
            result = row.get("result_json", {})
            fire = row.get("slot") or result.get("fire") or result.get("run_group_id") or row["id"]
            key = ("global", row["routine_id"], row["trigger"], fire)
        groups.setdefault(key, {})[row["id"]] = row
    output = []
    for key, records in groups.items():
        views = [run_view(row, projects=projects, definitions=definitions)
                 for row in sorted(records.values(), key=lambda row: (row["started_at"], row["id"]))]
        first, state = views[0], _group_state({view["state"] for view in views})
        identity = "global-" + canonical_hash(key) if first["scope"] == "global" else first["id"]
        output.append({
            **first, "id": identity, "run": identity, "state": state, "ok": state == "succeeded",
            "running": state == "running", "start": min(view["start"] for view in views),
            "end": None if state == "running" else max(view["end"] or view["start"] for view in views),
            "seconds": sum(view["seconds"] for view in views), "usd": round(sum(view["usd"] for view in views), 8),
            "error": next(filter(None, (view["error"] for view in views)), None),
            "usage_complete": all(view["usage_complete"] for view in views),
            "runs": [member for view in views for member in view["runs"]]})
    return sorted(output, key=lambda view: (view["start"], view["id"]), reverse=True)[:limit]


def hourly_runs(runs, *, now=None):
    now = now or datetime.now(timezone.utc)
    start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=47)
    routines = {}
    for run in runs:
        if run["state"] not in ("succeeded", "failed") or not run.get("end"):
            continue
        finished = _moment(run["end"])
        if start <= finished <= now:
            hours = routines.setdefault(f"{run['namespace']}/{run['routine_id']}", [
                {"hour": (start + timedelta(hours=hour)).isoformat(), "succeeded": 0, "failed": 0} for hour in range(48)])
            hours[(finished - start) // timedelta(hours=1)][run["state"]] += 1
    return {"start": start.isoformat(), "hours": 48, "routines": routines}
