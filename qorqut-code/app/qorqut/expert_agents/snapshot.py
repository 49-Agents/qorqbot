"""The live snapshot at the end of an expert session's startup context: what waits on the owner, and every decision that
holds now.

``render`` is pure. Every read goes through the injected ``call`` (a read operation answering its ``data`` payload, as an MCP
read returns it), so opening a session here needs no application, database or network, and the sections can be checked with a
fake caller. A section whose reads fail is left out of the returned list; a failed read of one item skips that item and is
named, and a failure never stops a session from opening.
"""

from __future__ import annotations

from datetime import datetime, timezone

WAITING = "Waiting on you"
DECISIONS = "Decisions that hold now"
SIGNOFF_LINES = 15
SIGNOFF_PAGES = 10
SIGNOFF_ROWS = 300
DECISION_CHARS = 20000
TASK_TIMELINE_READS = 300
TASK_PAGE = 25
TASK_TITLE_CHARS = 120
OPEN_TASKS = ("open", "working", "waiting", "blocked")
SIGNOFF_TITLE_CHARS = 120
DECISION_TEXT_CHARS = 240
NOTHING_WAITING = "Nothing is waiting on you."
WAITING_MORE = 'Full list: signoffs_list(states=["pending"]); details: signoffs_get(signoff_id).'
NOTHING_DECIDED = "No decision holds now."
DECISIONS_MORE = 'Older or fuller: timeline_get(item={"type":"project"|"task","id":...}).'
SIZE_CAPPED = "Not shown (size cap): "
COULD_NOT_READ = "Could not read: "
UNREAD_TASKS = "{} open Tasks not read (cap)"
GLOBAL = "Global"
OLDEST = datetime.min.replace(tzinfo=timezone.utc)


def render(call, projects, now) -> list[tuple[str, str]]:
    """The snapshot's ``(title, body)`` sections, in startup order: waiting, then the decisions that hold now.

    ``call(name, arguments) -> dict`` returns the operation's ``data`` payload as an MCP read returns it; ``projects`` holds
    the active projects as ``{"id", "name"}`` (parents before children), each with its optional ``public_id``, the short id
    a tool result names it by; ``now`` is the aware UTC time of the open, and the decisions section shows the standing state
    the reads answer at it. A section whose reads fail is absent from the result, never raised.
    """
    rows = [(str(project["id"]), str(project.get("name") or project["id"])) for project in projects or ()]
    # A Signoff row names its project by the public id an MCP read shows, so the names answer to either id.
    names = dict(rows)
    names.update({str(project["public_id"]): str(project.get("name") or project["id"])
                  for project in projects or () if project.get("public_id")})
    sections = []
    waiting = _waiting(call, names)
    if waiting is not None:
        sections.append((WAITING, waiting))
    decided = _decisions(call, rows)
    if decided is not None:
        sections.append((DECISIONS, decided))
    return sections


# -- section 1: what waits on the owner ---------------------------------------------------------------------------------

def _waiting(call, names):
    """The waiting-on-you body, or None when a read of the pending Signoffs failed.

    Rows follow their own cursor (bounded to ``SIGNOFF_PAGES`` pages and ``SIGNOFF_ROWS`` rows) and are shown newest first;
    read-and-acknowledge requests are counted on their own line, as the owner's brief does."""
    rows, cursor, pages, bounded = [], None, 0, False
    while pages < SIGNOFF_PAGES and len(rows) < SIGNOFF_ROWS:
        pages += 1
        # Global, as the owner's own briefing reads the queue (``domains/work_review.py:224``): the installation owner's
        # global review. A row arrives as compactly as the tool presents it (index fields) or whole; both are read here.
        arguments = {"scope": "global", "states": ["pending"]}
        if cursor:
            arguments["cursor"] = cursor
        try:
            page = call("signoffs_list", arguments)
        except Exception:  # noqa: BLE001 - an unreadable queue leaves the section out, it never raises
            return None
        if not isinstance(page, dict):
            return None
        items = [row for row in page.get("items") or () if isinstance(row, dict)]
        rows.extend(items[:SIGNOFF_ROWS - len(rows)])
        cursor = page.get("next_cursor")
        if not cursor:
            break
        bounded = pages >= SIGNOFF_PAGES or len(rows) >= SIGNOFF_ROWS
    if not rows:
        return NOTHING_WAITING
    reports = sum(1 for row in rows if row.get("input_kind") == "acknowledge")
    pending = sorted((row for row in rows if row.get("input_kind") != "acknowledge"), key=_newest, reverse=True)
    lines = [_signoff_line(row, names) for row in pending[:SIGNOFF_LINES]]
    if bounded:
        lines.append("More pending not read.")
    elif len(pending) > SIGNOFF_LINES:
        lines.append(f"{len(pending) - SIGNOFF_LINES} more pending not shown.")
    if reports:
        lines.append(f"Also {reports} reports waiting for you to read.")
    lines.append(WAITING_MORE)
    return "\n".join(lines)


def _newest(row):
    """The sort key that puts the newest row first, by its own timestamp and then its id."""
    return (_moment(row.get("created_at")) or OLDEST, str(row.get("id") or ""))


def _signoff_line(row, names):
    return (f"- {_day(row.get('created_at'))} · {_project(row, names)} · {_clip(row.get('title'), SIGNOFF_TITLE_CHARS)} "
            f"(signoff {row.get('id')}; {_kind(row)})")


def _project(row, names):
    """The Signoff's project name, or ``Global`` for the review that belongs to no project."""
    scope = row.get("review_scope")
    if isinstance(scope, dict) and scope.get("kind") == "global":
        return GLOBAL
    identity = scope.get("project_id") if isinstance(scope, dict) else None
    identity = str(identity or row.get("review_project_id") or "")
    return names.get(identity, identity) if identity else GLOBAL


def _kind(row):
    """The owner's word for what the Signoff asks, as the owner's brief words it (``domains/project_briefing.py:243``)."""
    return "approval" if row.get("category") == "platform_action" else (
        "question" if row.get("category") == "input_request" else "change")


# -- section 2: every decision that holds now ---------------------------------------------------------------------------

def _decisions(call, projects):
    """The standing-decision body, or None when no timeline read answered.

    One block per Project, in the order the projects are given: its goal, every standing Project decision newest first, then
    each open Task (its title and id, then that Task's standing decisions newest first). Then one Global block for the open
    Global Tasks, Global itself having no timeline. A block that does not fit ``DECISION_CHARS`` is named at the end instead
    of being shown in part, and the open Tasks left after ``TASK_TIMELINE_READS`` Task timeline reads are counted. The Task
    timelines are read most recently updated first."""
    groups, failed, pending = [], [], []
    answered = False
    for identity, name in projects:
        try:
            data = call("timeline_get", {"item": {"type": "project", "id": identity}})
        except Exception:  # noqa: BLE001 - one unreadable project is skipped, never fatal
            failed.append(name)
            continue
        state = data.get("state") if isinstance(data, dict) else None
        if not isinstance(state, dict):
            failed.append(name)
            continue
        answered = True
        goal, decisions = _standing(state)
        group = {"name": name, "project": identity, "goal": goal, "decisions": decisions, "tasks": []}
        groups.append(group)
        rows, listed = _open_tasks(call, {"scope": "project", "project_id": identity})
        if not listed:
            failed.append(f"{name} (Tasks)")
            continue
        pending.extend((group, row) for row in rows)
    # Global has no timeline of its own, so its block holds only what its own open Tasks decided.
    global_group = {"name": GLOBAL, "project": None, "goal": None, "decisions": [], "tasks": []}
    rows, listed = _open_tasks(call, {"scope": "global"})
    if listed:
        pending.extend((global_group, row) for row in rows)
    else:
        failed.append(f"{GLOBAL} (Tasks)")
    # A stable sort keeps the read's own order among Tasks whose row carries no update time.
    pending.sort(key=lambda entry: _moment(entry[1].get("updated_at")) or OLDEST, reverse=True)
    unread = 0
    for index, (group, row) in enumerate(pending):
        if index >= TASK_TIMELINE_READS:
            unread = len(pending) - index
            break
        identity, title = str(row.get("id") or ""), _clip(row.get("title"), TASK_TITLE_CHARS)
        item = {"type": "task", "id": identity, "project_id": group["project"]}
        try:
            data = call("timeline_get", {"item": item})
        except Exception:  # noqa: BLE001 - one unreadable Task is skipped, never fatal
            failed.append(f"{group['name']}: {title} (task {identity})")
            continue
        state = data.get("state") if isinstance(data, dict) else None
        if not isinstance(state, dict):
            failed.append(f"{group['name']}: {title} (task {identity})")
            continue
        answered = True
        _, decisions = _standing(state)
        if decisions:
            group["tasks"].append((title, identity, decisions))
    if not answered:
        return None
    blocks = [(group["name"], lines) for group in (*groups, global_group) if (lines := _group_lines(group))]
    return _sized(blocks, failed=failed, unread=unread)


def _group_lines(group):
    """One Project's (or Global's) block: its heading, its goal and decisions, then each Task holding a decision.

    A group with nothing standing in it has no lines, so the Project is left out of the section."""
    lines = [line for line in (group["goal"], *group["decisions"]) if line]
    for title, identity, decisions in group["tasks"]:
        lines.extend((f"#### {title} (task {identity})", *decisions))
    return [f"### {group['name']}", *lines] if lines else []


def _sized(blocks, *, failed, unread):
    """The largest leading run of blocks whose body, with what it must name, stays inside ``DECISION_CHARS``.

    A block is a Project's or the Global group's whole block, so none is ever shown in part."""
    def body(count):
        lines = [line for _, block in blocks[:count] for line in block]
        if not blocks:
            lines.append(NOTHING_DECIDED)
        if count < len(blocks):
            lines.append(f"{SIZE_CAPPED}{', '.join(name for name, _ in blocks[count:])}.")
        if unread:
            lines.append(UNREAD_TASKS.format(unread))
        if failed:
            lines.append(f"{COULD_NOT_READ}{', '.join(failed)}.")
        if count:
            lines.append(DECISIONS_MORE)
        return "\n".join(lines)
    for count in range(len(blocks), -1, -1):
        text = body(count)
        if len(text) <= DECISION_CHARS:
            return text
    return body(0)


def _open_tasks(call, arguments):
    """Every page of one open-Task list, and whether every page of it could be read.

    ``arguments`` selects the scope: a Project's id as the read's scope option, or ``scope=global`` for the Global Tasks.
    The list is read with the open statuses the startup block counts as open and with snoozed Tasks kept, since a snoozed
    Task is still open work; the rows are the compact ones the read presents. A page is small, because a presentation that
    cuts a long result would leave this caller holding fewer rows than the cursor it was given: a page that promises
    another and is short is read as an unreadable list, so its Tasks are named rather than silently lost."""
    rows, cursor = [], None
    while True:
        question = {"statuses": list(OPEN_TASKS), "snooze_filter": "all", "limit": TASK_PAGE, **arguments}
        if cursor:
            question["cursor"] = cursor
        try:
            page = call("tasks_list", question)
        except Exception:  # noqa: BLE001 - an unreadable list is named by the caller, never fatal
            return rows, False
        if not isinstance(page, dict):
            return rows, False
        items = [row for row in page.get("tasks") or () if isinstance(row, dict) and row.get("id")]
        rows.extend(items)
        cursor = page.get("next_cursor")
        if not cursor:
            return rows, True
        if len(items) < TASK_PAGE:
            return rows, False


def _standing(state):
    """A timeline state's goal line (None without one) and its standing decision lines, each dated, newest first."""
    goal = state.get("goal")
    goal_line = (f"- {_day(goal.get('created_at'))} · Goal set: {_clip(goal.get('text'), DECISION_TEXT_CHARS)} "
                 f"(goal {goal.get('id')})") if isinstance(goal, dict) else None
    found = [_dated(row, f"{_clip(row.get('text'), DECISION_TEXT_CHARS)} (decision {row.get('id')})")
             for row in state.get("decisions") or () if isinstance(row, dict)]
    found.sort(key=lambda entry: entry[0], reverse=True)
    return goal_line, [line for _, line in found]


def _dated(row, text):
    """One standing entry as its sort moment and its ``- YYYY-MM-DD · text`` line; an entry without a time sorts last."""
    return (_moment(row.get("created_at")) or OLDEST, f"- {_day(row.get('created_at'))} · {text}")


# -- shared text --------------------------------------------------------------------------------------------------------

def _clip(value, limit):
    """The text with its internal newlines collapsed to one space, cut at ``limit`` with an ellipsis when it is longer."""
    text = " ".join(str(value if value is not None else "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def _moment(value):
    """The aware UTC moment an ISO timestamp names, or None when it names none."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp).astimezone(timezone.utc)


def _day(value):
    """The ``YYYY-MM-DD`` date of an ISO timestamp."""
    moment = _moment(value)
    return moment.date().isoformat() if moment else str(value or "")[:10]
