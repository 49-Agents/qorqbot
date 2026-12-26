from __future__ import annotations

from datetime import datetime, timezone

from .common import attempt, instant, mapping

SIGNOFF_LINES = 15
SIGNOFF_PAGES = 10
SIGNOFF_ROWS = 300
DECISION_CHARS = 20000
TASK_TIMELINE_READS = 300
TASK_PAGE = 25
TASK_TITLE_CHARS = 120
SIGNOFF_TITLE_CHARS = 120
DECISION_TEXT_CHARS = 240
WAITING_MORE = 'Full list: signoffs_list(states=["pending"]); details: signoffs_get(signoff_id).'
DECISIONS_MORE = 'Older or fuller: timeline_get(item={"type":"project"|"task","id":...}).'
GLOBAL = "Global"
KINDS = {"platform_action": "approval", "input_request": "question"}
OLDEST = datetime.min.replace(tzinfo=timezone.utc)


def render(call, projects) -> list[tuple[str, str]]:
    """The ``(title, body)`` sections, without one whose reads all fail. ``call(name, arguments)`` answers a read's
    ``data``; ``projects`` are ``{id, name, public_id?}``, parents first."""
    rows = [(str(project["id"]), str(project.get("name") or project["id"]), project.get("public_id"))
            for project in projects or ()]
    # A Signoff row names its project by the public id, or by the internal one.
    names = {identity: name for identity, name, _ in rows} | {str(public): name for _, name, public in rows if public}
    sections = (("Waiting on you", _waiting(call, names)),
                ("Decisions that hold now", _decisions(call, [row[:2] for row in rows])))
    return [(title, body) for title, body in sections if body is not None]


def _ask(call, name, arguments):
    """None for what cannot be read, which the caller leaves out or names."""
    found = attempt(None, call, name, arguments)
    return found if isinstance(found, dict) else None


def _rows(page, key):
    return [row for row in page.get(key) or () if isinstance(row, dict)]


def _waiting(call, names):
    rows, cursor = [], None
    for _ in range(SIGNOFF_PAGES):
        page = _ask(call, "signoffs_list", {"scope": "global", "states": ["pending"],
                                            **({"cursor": cursor} if cursor else {})})
        if page is None:
            return None
        rows = (rows + _rows(page, "items"))[:SIGNOFF_ROWS]
        cursor = page.get("next_cursor")
        if not cursor or len(rows) >= SIGNOFF_ROWS:
            break
    if not rows:
        return "Nothing is waiting on you."
    pending = [row for row in rows if row.get("input_kind") != "acknowledge"]
    pending.sort(key=lambda row: (_when(row), str(row.get("id") or "")), reverse=True)
    lines = [_dated(row, f"{_project(row, names)} · {_clip(row.get('title'), SIGNOFF_TITLE_CHARS)} "
                         f"(signoff {row.get('id')}; {KINDS.get(row.get('category'), 'change')})")
             for row in pending[:SIGNOFF_LINES]]
    if cursor:
        lines.append("More pending not read.")
    elif len(pending) > SIGNOFF_LINES:
        lines.append(f"{len(pending) - SIGNOFF_LINES} more pending not shown.")
    if len(rows) > len(pending):
        lines.append(f"Also {len(rows) - len(pending)} reports waiting for you to read.")
    return "\n".join([*lines, WAITING_MORE])


def _project(row, names):
    scope = mapping(row.get("review_scope"))
    identity = str(scope.get("project_id") or row.get("review_project_id") or "")
    return names.get(identity, identity) if identity and scope.get("kind") != "global" else GLOBAL


def _decisions(call, projects):
    """A block per project and one for Global, which has no timeline of its own. Task timelines are read most recently
    updated first."""
    groups, failed, tasks, answered = [], [], [], False

    def state_of(item, label):
        nonlocal answered
        state = mapping(_ask(call, "timeline_get", {"item": item})).get("state")
        if isinstance(state, dict):
            answered = True
            return state
        failed.append(label)
        return None

    def open_tasks(group, scope):
        found, whole = _open_tasks(call, scope)
        if whole:
            tasks.extend((group, row) for row in found)
        else:
            failed.append(f"{group[0]} (Tasks)")

    for identity, name in projects:
        state = state_of({"type": "project", "id": identity}, name)
        if state is None:
            continue
        goal = state.get("goal")
        lines = [_dated(goal, f"Goal set: {_clip(goal.get('text'), DECISION_TEXT_CHARS)} (goal {goal.get('id')})")] \
            if isinstance(goal, dict) else []
        groups.append((name, identity, lines + _standing(state)))
        open_tasks(groups[-1], {"scope": "project", "project_id": identity})
    groups.append((GLOBAL, None, []))
    open_tasks(groups[-1], {"scope": "global"})
    tasks.sort(key=lambda entry: _when(entry[1], "updated_at"), reverse=True)
    for (name, project, lines), row in tasks[:TASK_TIMELINE_READS]:
        identity = str(row["id"])
        title = f"{_clip(row.get('title'), TASK_TITLE_CHARS)} (task {identity})"
        state = state_of({"type": "task", "id": identity, "project_id": project}, f"{name}: {title}")
        decisions = _standing(state or {})
        if decisions:
            lines += [f"#### {title}", *decisions]
    if not answered:
        return None
    blocks = [(name, [f"### {name}", *lines]) for name, _, lines in groups if lines]
    return _sized(blocks, failed, max(0, len(tasks) - TASK_TIMELINE_READS))


def _sized(blocks, failed, unread):
    """The most leading blocks, each whole, that fit ``DECISION_CHARS`` with the lines that name the rest."""
    for count in range(len(blocks), -1, -1):
        lines = [line for _, block in blocks[:count] for line in block] if blocks else ["No decision holds now."]
        if count < len(blocks):
            lines.append(f"Not shown (size cap): {', '.join(name for name, _ in blocks[count:])}.")
        if unread:
            lines.append(f"{unread} open Tasks not read (cap)")
        if failed:
            lines.append(f"Could not read: {', '.join(failed)}.")
        if count:
            lines.append(DECISIONS_MORE)
        text = "\n".join(lines)
        if len(text) <= DECISION_CHARS:
            break
    return text


def _open_tasks(call, scope):
    """The rows, and whether they are all: a short page that promises another was cut by its presentation."""
    rows, cursor = [], None
    while True:
        page = _ask(call, "tasks_list", {"statuses": ["open", "working", "waiting", "blocked"], "snooze_filter": "all",
                                         "limit": TASK_PAGE, **scope, **({"cursor": cursor} if cursor else {})})
        if page is None:
            return rows, False
        found = [row for row in _rows(page, "tasks") if row.get("id")]
        rows += found
        cursor = page.get("next_cursor")
        if not cursor or len(found) < TASK_PAGE:
            return rows, not cursor


def _standing(state):
    rows = sorted(_rows(state, "decisions"), key=_when, reverse=True)
    return [_dated(row, f"{_clip(row.get('text'), DECISION_TEXT_CHARS)} (decision {row.get('id')})") for row in rows]


def _dated(row, text):
    moment = _moment(row.get("created_at"))
    return f"- {moment.date().isoformat() if moment else str(row.get('created_at') or '')[:10]} · {text}"


def _clip(value, limit):
    text = " ".join(str("" if value is None else value).split())
    return text if len(text) <= limit else text[:limit] + "…"


def _moment(value):
    """UTC; a time without an offset is read as UTC."""
    moment = instant(str(value or "").strip().replace("z", "Z"))
    if moment is None:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _when(row, field="created_at"):
    return _moment(row.get(field)) or OLDEST
