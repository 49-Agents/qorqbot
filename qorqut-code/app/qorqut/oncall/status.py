"""``status``: what Ordubashy is doing and what waits, as one compact text of under ``LIMIT`` characters.

His turn comes from the live host, never from SQLite; everything else is read from the store. A list that does not fit is
cut and says how many rows it left out, as do snoozed Tasks and inbox rows of closed reminders. Changes nothing.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from qorqut_operations.contracts import DomainError

from qorqut.managed_runtime import mode
from qorqut.management.identity import configured_ordubashy, installation_owner
from qorqut.trace.read import duration, parse_ts

from .describe import about_signoffs
from .ports import Tool

LIMIT = 8000
# How many rows each list shows, tried in this order until the whole text fits.
CAPS = (15, 10, 6, 4, 2, 1)
TITLE = 90
NOTE = 100
# Blocked work first: the order in which active Tasks are listed.
TASK_ORDER = ("blocked", "needs_input", "waiting", "working", "open")

DESCRIPTION = ("What Ordubashy is doing now and what waits: his turn, activity, context fill and last error; open signoffs; "
               "his attention board and the active Tasks, oldest first; the owner's answers not yet handled; his pending "
               "inbox. Call it first for any question about what is happening, stuck or waiting.")

# An active Task as ``agents/attention.py`` counts one: a work Task, not closed, not archived, in no archived project.
ACTIVE_TASK = ("t.archived=0 AND t.status NOT IN ('done','cancelled') "
               "AND coalesce(json_extract(t.fields_json,'$.\"$task\".task_type'),'task')='task' "
               "AND NOT EXISTS (SELECT 1 FROM projects a WHERE a.id=t.project_id AND a.archived_at IS NOT NULL)")
TASK_COLUMNS = ("t.id,t.title,t.status,t.updated_at,t.snoozed_until,p.name AS project,"
                "json_extract(t.fields_json,'$.\"$task\".status_line') AS status_line")


def tools(parts, gate) -> list[Tool]:
    return [Tool("status", DESCRIPTION, {"type": "object", "properties": {}, "additionalProperties": False},
                 lambda session, arguments: render(parts))]


def render(parts, *, now=None) -> str:
    now = now or datetime.now(timezone.utc)
    application = parts.application
    with application.database.read() as uow:
        owner, ordubashy = installation_owner(uow), configured_ordubashy(uow)
    if not owner or not ordubashy:
        raise DomainError("not_found", "This installation has no owner or no configured Ordubashy")
    live = _live(parts, ordubashy, now)
    with application.database.read() as uow:
        sections = [_signoffs(application, owner, uow, now), _board(uow, ordubashy, now), _tasks(uow, now),
                    _answers(uow, now)]
        inbox = _inbox(parts, ordubashy, uow)
    head = [f"Status at {now:%Y-%m-%d %H:%M} UTC. Times are how long ago.", *live]
    for cap in CAPS:
        lines = list(head)
        for title, rows, after in sections:
            lines += ["", title, *rows[:cap]]
            if len(rows) > cap:
                lines.append(f"({len(rows) - cap} more not shown)")
            lines += after
        lines += ["", inbox]
        text = "\n".join(lines)
        if len(text) < LIMIT:
            return text
    notice = "\n(cut: too long to show whole)"
    return text[:LIMIT - 1 - len(notice)] + notice


# -- Ordubashy now, from the live host -----------------------------------------------------------------------------------

def _live(parts, ordubashy, now) -> list[str]:
    title = ["", "## Ordubashy now"]
    managed = parts.managed_runtime
    if managed is None or mode.is_terminal(parts.paths):
        return title + ["His live state cannot be read: agents do not run as managed sessions here."]
    try:
        host = managed.handle(ordubashy)
        if host is None:
            view = managed.snapshot(ordubashy)
            said = " ".join(text for text in (view.get("closed_text"), view.get("turn_error")) if text)
            return title + [_clip("No session is running. " + said, 400)]
        if host.client is None:
            return title + ["His session is starting."]
        status = host.client.status()
    except Exception:  # noqa: BLE001 - a host that cannot be read is said, never a failed status
        return title + ["His session cannot be read right now, so whether he is working is unknown."]
    phase = str(status.get("phase") or "unknown")
    since = _ago(status.get("turn_started_at"), now)
    lines = [f"Turn: {phase}" + (f", this turn started {since} ago" if since else "")]
    if status.get("activity"):
        lines.append("Activity: " + _clip(status["activity"], 200))
    seen = _ago(status.get("last_activity_at"), now)
    if seen:
        lines.append(f"Last activity: {seen} ago")
    usage = status.get("usage")
    if isinstance(usage, dict) and usage.get("tokens") and usage.get("window"):
        lines.append(f"Context: {round(100 * usage['tokens'] / usage['window'])}% full "
                     f"({usage['tokens']:,} of {usage['window']:,} tokens)")
    else:
        lines.append("Context: not reported")
    for item in (status.get("pending") or ())[:3]:
        lines.append("Waiting for an answer in his chat: "
                     + _clip(item.get("title") or item.get("tool") or item.get("kind") or "a request", NOTE))
    last = status.get("last_turn") if isinstance(status.get("last_turn"), dict) else {}
    failed = last.get("error") if last.get("status") == "error" else None
    errors = [_clip(text, 300) for text in dict.fromkeys((failed, status.get("last_error"))) if text]
    lines.append("Last error: " + ("; ".join(errors) if errors else "none"))
    return title + lines


# -- the lists: each is (heading, rows, lines after the rows) ------------------------------------------------------------

def _signoffs(application, owner, uow, now):
    reader = application.policy.context_for(owner, project_id=None, review_project_id=None, uow=uow, source="mcp")
    pending = application.signoffs.notifications.queue_rows(reader, uow)
    decisions = sorted((row for row in pending if row.get("input_kind") != "acknowledge"),
                       key=lambda row: (row.get("created_at") or "", row["id"]))
    reports = len(pending) - len(decisions)
    subjects = about_signoffs(uow.connection, [row["id"] for row in decisions])
    rows = [f"- {_ago(row.get('created_at'), now)} · {_clip(row.get('title'), TITLE)}"
            + (f": {subjects[row['id']]}" if subjects.get(row["id"]) else "")
            + f" (signoff {row['id']}; {row.get('project_slug') or 'global'})" for row in decisions]
    after = [f"Also {reports} reports waiting to be read."] if reports else []
    return f"## Open signoffs waiting on the owner: {len(decisions)}, oldest first", rows, after


def _board(uow, ordubashy, now):
    found = uow.connection.execute(
        f"SELECT m.created_at AS added,{TASK_COLUMNS} FROM attention_memberships m "
        "JOIN tasks t ON t.id=m.task_id AND t.project_id IS m.task_project_id LEFT JOIN projects p ON p.id=t.project_id "
        f"WHERE m.agent_id=? AND {ACTIVE_TASK} ORDER BY m.created_at,m.id", (ordubashy,)).fetchall()
    awake, asleep = _split(found, now)
    rows = [f"- on board {_ago(row['added'], now)} · {row['status']} · {_task(row)}" for row in awake]
    after = []
    if asleep:
        oldest = asleep[0]
        after.append(f"{len(asleep)} snoozed, left out above. Oldest of them: [snoozed until "
                     f"{str(oldest['snoozed_until'])[:10]}] on board {_ago(oldest['added'], now)} · {_task(oldest)}")
    return f"## Attention board: {len(awake)} items not snoozed, oldest first", rows, after


def _tasks(uow, now):
    found = uow.connection.execute(
        f"SELECT {TASK_COLUMNS} FROM tasks t LEFT JOIN projects p ON p.id=t.project_id WHERE {ACTIVE_TASK} "
        "ORDER BY t.updated_at,t.id").fetchall()
    awake, asleep = _split(found, now)
    awake.sort(key=lambda row: TASK_ORDER.index(row["status"]) if row["status"] in TASK_ORDER else len(TASK_ORDER))
    counts = ", ".join(f"{state} {number}" for state in TASK_ORDER
                       if (number := sum(row["status"] == state for row in awake)))
    rows = [f"- {row['status']} · updated {_ago(row['updated_at'], now)} ago · {_task(row)}" for row in awake]
    after = [f"{len(asleep)} snoozed Tasks left out."] if asleep else []
    return f"## Active Tasks: {len(awake)} not snoozed" + (f" ({counts})" if counts else ""), rows, after


def _answers(uow, now):
    found = uow.connection.execute(
        "SELECT p.signoff_id,p.created_at,s.status,s.blocker,s.lease_until,s.published_at,"
        "json_extract(g.preview_json,'$.title') AS title FROM signoff_submission_state s "
        "JOIN signoff_submissions p ON p.id=s.submission_id JOIN signoffs g ON g.id=p.signoff_id "
        "WHERE s.status<>'handled' ORDER BY p.created_at,p.id").fetchall()
    rows = []
    for row in found:
        state = row["status"]
        lease = parse_ts(row["lease_until"])
        if state == "processing" and lease and lease <= now:
            state = "processing stalled, his claim expired"
        elif state == "pending" and not row["published_at"]:
            state = "not yet sent to his inbox"
        blocker = f": {_clip(row['blocker'], NOTE)}" if row["blocker"] else ""
        rows.append(f"- {_ago(row['created_at'], now)} · {state}{blocker} · {_clip(row['title'], TITLE)} "
                    f"(signoff {row['signoff_id']})")
    return f"## Owner's answers not yet handled by Ordubashy: {len(rows)}, oldest first", rows, []


def _inbox(parts, ordubashy, uow) -> str:
    found = uow.connection.execute(
        "SELECT e.* FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id WHERE d.agent_id=? AND "
        "(d.acknowledged_at IS NULL OR EXISTS (SELECT 1 FROM signoff_submission_state s WHERE s.event_id=e.id "
        "AND s.status<>'handled'))", (ordubashy,)).fetchall()
    occurrences = [value for value in map(_occurrence, found) if value]
    closed = {row[0] for row in uow.connection.execute(
        "SELECT id FROM reminder_occurrences WHERE close_reason IS NOT NULL AND id IN (SELECT value FROM json_each(?))",
        (json.dumps(occurrences),))}
    live = [row for row in found if _occurrence(row) not in closed]
    inbox = parts.focus.inbox
    try:
        context = inbox.context(parts.application.policy.context_for(
            ordubashy, project_id=None, review_project_id=None, uow=uow), uow)
        count = str(sum(bool(inbox.event_visible(context, row, uow)) for row in live))
    except DomainError:
        count = f"{len(live)} (not checked for what he may still see)"
    left = len(found) - len(live)
    return f"Ordubashy's pending inbox items: {count}" + (f"; {left} of closed reminders left out" if left else "")


def _occurrence(row):
    """The reminder occurrence an inbox event is about, or None."""
    try:
        value = json.loads(row["visibility_json"] or "{}").get("occurrence_id")
    except (ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None


# -- shared text ---------------------------------------------------------------------------------------------------------

def _split(rows, now):
    """``(awake, snoozed)``, each in the order given."""
    awake, asleep = [], []
    for row in rows:
        until = parse_ts(row["snoozed_until"])
        (asleep if until and until > now else awake).append(row)
    return awake, asleep


def _task(row):
    line = f" · {_clip(row['status_line'], NOTE)}" if row["status_line"] else ""
    return f"{_clip(row['title'], TITLE)} (task {row['id']}; {_clip(row['project'] or 'Global', 40)}){line}"


def _clip(value, limit):
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def _ago(stamp, now):
    moment = parse_ts(stamp)
    if not moment:
        return ""
    return duration((now - moment).total_seconds())
