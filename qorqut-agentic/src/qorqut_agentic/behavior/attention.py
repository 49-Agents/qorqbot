import json

# Limits of characters (the first two) and of items.
TITLE, WORKER_NAME, WORKERS, CANDIDATES = 120, 30, 3, 5
_AVAILABLE, _TASKS = 12, 10


def clip(value, limit):
    text = "" if value is None else str(value)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def quote(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def describe(ref, task, projection):
    workers = [{"id": worker["id"], "name": clip(worker.get("name") or worker.get("display_name"), WORKER_NAME),
                **({"ended": True} if worker.get("ended") else {})}
               for worker in projection["workers"][:WORKERS]]
    return {"id": ref["id"], "project_id": ref["project_id"], "title": clip(task["title"], TITLE),
            "status": task["status"], "workers": workers, "workers_omitted": len(projection["worker_ids"]) - len(workers),
            "user_needed": bool(projection["user_needed"])}


def _items(values):
    return ["- " + quote(value) for value in values]


def _team_tasks(label, tasks, count, kind):
    """``count`` is how many there are in all, of which ``tasks`` may hold fewer."""
    shown = tasks[:_TASKS]
    return [label + ("" if tasks else " none"),
            *_items({**task, "title": clip(task["title"], TITLE),
                     "workers": [clip(name, WORKER_NAME) for name in task["workers"][:WORKERS]]} for task in shown),
            *([f"- more {kind} Tasks exist"] if count > len(shown) else [])]


def render(kind, snapshot, *, instructions):
    """``snapshot`` is ``None`` when the board could not be read."""
    def say(key, **values):
        return instructions.render("attention-" + key, **values)

    team = snapshot and snapshot.get("team")
    lead = say("board" if team is None else "oversight")
    if snapshot is None:
        return lead + say("unavailable")
    lines = [lead, "", say("data")]
    if team is not None:
        free = team["available"]
        lines.append(say("team-available")
                     + (quote([clip(name, WORKER_NAME) for name in free[:_AVAILABLE]]) if free else "none")
                     + ("; more exist" if len(free) > _AVAILABLE else ""))
        lines += _team_tasks(say("team-stalled", COUNT=str(_TASKS), MINUTES="10"), team["stalled"],
                             team["stalled_count"], "stalled")
        lines += _team_tasks(say("team-blocked", COUNT=str(_TASKS)), team.get("blocked") or [],
                             team.get("blocked_count", 0), "blocked")
    candidates = snapshot["candidates"]
    if candidates is None:
        lines.append("Other board candidates: unavailable")
    else:
        header = say("candidates" if team is None else "handover",
                     COUNT="10" if kind.startswith("board_") else str(CANDIDATES))
        lines += [header if candidates else header + say("empty"), *_items(candidates)]
        if snapshot.get("parked"):
            lines += ["Parked with nothing set to bring it back (set a snooze, a due time or a dependency, or resume it):",
                      *_items(snapshot["parked"])]
        if snapshot.get("board_more"):
            lines.append("- and %d more" % snapshot["board_more"])
        elif snapshot.get("more"):
            lines.append("- more candidates exist")
    return "\n".join([*lines, say("more")])
