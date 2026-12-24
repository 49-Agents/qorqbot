"""The live snapshot at the end of an expert session's startup context: what waits on the owner, and what the projects
decided in the last 14 days.

``render`` is pure. Every read goes through the injected ``call`` (a read operation answering its ``data`` payload, as an MCP
read returns it), so opening a session here needs no application, database or network, and the sections can be checked with a
fake caller. A section whose reads fail is left out of the returned list; a failure never stops a session from opening.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

WAITING = "Waiting on you"
DECISIONS = "Recent decisions (last 14 days)"
WINDOW = timedelta(days=14)
SIGNOFF_LINES = 15
SIGNOFF_PAGES = 10
SIGNOFF_ROWS = 300
DECISION_LINES = 80
PER_PROJECT = 5
SIGNOFF_TITLE_CHARS = 120
DECISION_TEXT_CHARS = 240
NOTHING_WAITING = "Nothing is waiting on you."
WAITING_MORE = 'Full list: signoffs_list(states=["pending"]); details: signoffs_get(signoff_id).'
NOTHING_DECIDED = "No project decisions were recorded in the last 14 days."
DECISIONS_MORE = 'Older or fuller: timeline_get(item={"type":"project","id":...}).'
GLOBAL = "Global"


def render(call, projects, now) -> list[tuple[str, str]]:
    """The snapshot's ``(title, body)`` sections, in startup order: waiting, then recent decisions.

    ``call(name, arguments) -> dict`` returns the operation's ``data`` payload as an MCP read returns it; ``projects`` holds
    the active projects as ``{"id", "name"}`` (parents before children), each with its optional ``public_id``, the short id
    a tool result names it by; ``now`` is the aware UTC time of the open. A section whose reads fail is absent from the
    result, never raised.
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
    decided = _decisions(call, rows, now)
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
    return (_moment(row.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc), str(row.get("id") or ""))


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


# -- section 2: the last 14 days of project decisions -------------------------------------------------------------------

def _decisions(call, projects, now):
    """The recent-decision body, or None when every project's timeline read failed.

    Lines are grouped by project, in the order the projects are given and newest first inside a project: a project with
    more than ``PER_PROJECT`` lines says how many more it holds, and a project whose lines do not fit inside
    ``DECISION_LINES`` is named at the end instead of being shown in part."""
    end = _utc(now)
    since = end - WINDOW
    groups, failed, read = [], [], False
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
        read = True
        found = []
        goal = state.get("goal")
        if isinstance(goal, dict):
            _collect(found, goal, since, end,
                     f"Goal set: {_clip(goal.get('text'), DECISION_TEXT_CHARS)} (goal {goal.get('id')})")
        for row in state.get("decisions") or ():
            if isinstance(row, dict):
                _collect(found, row, since, end,
                         f"{_clip(row.get('text'), DECISION_TEXT_CHARS)} (decision {row.get('id')})")
        if found:
            found.sort(key=lambda entry: entry[0], reverse=True)
            groups.append((name, found))
    if not read:
        return None
    lines, shown, capped = [], 0, []
    for name, found in groups:
        take = min(len(found), PER_PROJECT)
        if shown + take > DECISION_LINES:
            capped.append(name)
            continue
        lines.append(f"### {name}")
        lines.extend(f"- {moment.date().isoformat()} · {line}" for moment, line in found[:take])
        if len(found) > take:
            lines.append(f"{len(found) - take} more in this window.")
        shown += take
    if not groups:
        lines.append(NOTHING_DECIDED)
    if capped:
        lines.append(f"Not shown (cap): {', '.join(capped)}.")
    if failed:
        lines.append(f"Could not read: {', '.join(failed)}.")
    if groups:
        lines.append(DECISIONS_MORE)
    return "\n".join(lines)


def _collect(entries, row, since, end, line):
    """Add a dated decision or goal to the entries when its own timestamp falls inside the window."""
    moment = _moment(row.get("created_at"))
    if moment is not None and since <= moment <= end:
        entries.append((moment, line))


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


def _utc(value):
    """The aware UTC form of ``value``, a datetime or an ISO timestamp (a naive value is read as UTC)."""
    if isinstance(value, datetime):
        return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value).astimezone(timezone.utc)
    return _moment(value)