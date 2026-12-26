from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cache
import json
from types import SimpleNamespace

from qorqut_operations import local_time
from qorqut_operations.application.plans import utc_clock
from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.records import public_ids

from ...input_modes import ACTION_DIGEST_PREFIX
from ..queue.queue import encode, general_arguments, general_values, insert, require
from .schema import BACKLOG, DIGESTS

SETTLE = timedelta(minutes=15)  # the wait after a day's local midnight before it is digested
MAX_DAYS = 7  # digested per run; the following runs catch up
PART_BYTES = 64 * 1024
PART_ENTRIES = 400
TEXT_CHARS, EXCERPT_CHARS, NAME_CHARS = 4000, 300, 200
RELATED_SHOWN = 10
GLOBAL_SECTION = "Global (no project)"
NO_TASK = "Without a Task"
_DETAILS = {"time": "occurred", "projects": "project_ids", "references": "refs", "related objects": "related_objects",
            "tags": "tag_snapshots", "category": "category"}


def admit_revision(ctx, revision: dict, uow) -> None:
    """Runs in the transaction that stores the Action revision, so the backlog's sequence is the order of the commits."""
    uow.require_write()
    insert(uow, BACKLOG, action_id=revision["action_id"], revision=revision["revision"])


def newer_revision_filed(uow, action_id: str, revision: int) -> bool:
    """Whether a published digest part names a later revision of the Action. Draws no public id."""
    named = public_ids.registered(uow.connection, action_id, "record") or action_id
    return bool(uow.connection.execute(
        f"""SELECT EXISTS (SELECT 1 FROM {BACKLOG} later JOIN {DIGESTS} digest ON digest.through_sequence =
            (SELECT MIN(through_sequence) FROM {DIGESTS} WHERE through_sequence >= later.sequence)
            JOIN context_inputs filed ON filed.id = digest.input_id AND filed.state = 'published'
            WHERE later.action_id = :action AND later.revision > :revision AND (
                instr(json_extract(filed.payload_json, '$.content'), '(ref ' || :named || ')')
                OR instr(json_extract(filed.payload_json, '$.content'), '(ref ' || :action || ')')))""",
        {"action": action_id, "revision": revision, "named": named}).fetchone()[0])


def driver_submitter(uow) -> str | None:
    """None until the Context services have registered the driver."""
    from ..service import driver_principal_id  # which imports this module
    row = uow.connection.execute("SELECT installation_id FROM installation WHERE id='service'").fetchone()
    found = row and row[0] and uow.connection.execute(
        "SELECT id FROM principals WHERE id=? AND kind='system' AND active=1", (driver_principal_id(row[0]),)).fetchone()
    return found[0] if found else None


def stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def digest_path(day: str, part: int) -> str:
    return f"{ACTION_DIGEST_PREFIX}{day}{'' if part == 1 else f'-part-{part}'}.md"


def _local(text, zone):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(zone)


def _clip(value, limit=TEXT_CHARS):
    value = " ".join(str(value).split())
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def _quoted(value):
    return f'"{_clip(value)}"'


def _decoded(value):
    return json.loads(value) if isinstance(value, str) else value


def _occurred(snapshot, recorded_at, day, zone):
    """As precise as it was recorded; the date is left out where it is ``day``."""
    value = snapshot.get("occurred") or {}
    precision, date, hour = (value.get(name) for name in ("precision", "date", "hour"))
    if precision == "day" and date:
        return f"{date} (no time given)"
    if precision == "hour" and date and hour is not None:
        return f"{'' if date == day else f'{date} '}{hour:02d}:00 ({value.get('time_zone') or 'local'})"
    moment = _local(value.get("at") or recorded_at, zone)
    return moment.strftime("%H:%M" if moment.date().isoformat() == day else "%Y-%m-%d %H:%M")


def _related(snapshot):
    items = snapshot.get("related_objects") or []
    shown = [f"{item['kind']} {item['id']}" + (f" ({_clip(item['explanation'], 200)})" if item.get("explanation") else "")
             for item in items[:RELATED_SHOWN]]
    return shown + ([f"and {len(items) - RELATED_SHOWN} more"] if len(items) > RELATED_SHOWN else [])


def _with_details(line, details):
    return "\n".join([line, *(f"  {label}: {', '.join(values)}." for label, values in details.items() if values)])


@dataclass
class Entry:
    kind: str  # new, corrected or withdrawn
    sequence: int
    section: str
    task: tuple | None  # the heading and excerpt of a new Action's Task group
    line: str
    sort_key: tuple = ()


class Names:
    def __init__(self, connection):
        self.connection = connection
        self._row = cache(lambda sql, value: connection.execute(sql, (value,)).fetchone())

    def project(self, project_id):
        row = self._row("SELECT name FROM projects WHERE id=?", project_id)
        return _clip(row[0], NAME_CHARS) if row else "an unknown project"

    def project_of(self, row, snapshot):
        """The ID and name of the one project an Action is listed under; both None for a Global one."""
        project_id = row["project_id"] or next(iter(snapshot.get("project_ids") or ()), None)
        return project_id, None if project_id is None else self.project(project_id)

    def principal(self, principal_id):
        row = self._row("SELECT display_name FROM principals WHERE id=?", principal_id)
        return _clip(row[0], NAME_CHARS) if row and row[0] else "an unknown participant"

    def actor(self, row):
        recorder = self.principal(row["recorded_by"])
        if row["performed_by"] is None:
            return f"a delegated worker of {recorder}"
        performer = self.principal(row["performed_by"])
        return performer if row["performed_by"] == row["recorded_by"] else f"{performer} (recorded by {recorder})"

    def reference(self, row):
        """Draws the Action's public id if it has none. A digest is never lost to naming."""
        try:
            named = public_ids.public_for(self.connection, row["action_id"], "record")
        except DomainError:
            named = None
        return f"(ref {named or row['action_id']})"

    def task_of(self, snapshot):
        """The title and the excerpt, or None, of the linked Task; None without one."""
        task_id = snapshot.get("refs", {}).get("task")
        row = task_id and self._row(
            "SELECT title, json_extract(fields_json, '$.\"$task\".overview') FROM tasks WHERE id=?", task_id)
        return (_clip(row[0], NAME_CHARS), isinstance(row[1], str) and _clip(row[1], EXCERPT_CHARS) or None) if row else None


class ActionDigests:
    def __init__(self, *, source_bytes: int, zone=None, clock=utc_clock, submitter=driver_submitter, part_bytes=PART_BYTES,
                 part_entries=PART_ENTRIES, max_days=MAX_DAYS):
        if not (callable(clock) and callable(submitter)):
            raise ValueError("The Action digest needs a clock and a submitter lookup")
        self.limit = min(part_bytes, source_bytes)
        self.zone, self.clock, self.submitter = zone or local_time.current_zone, clock, submitter
        self.part_entries, self.max_days = part_entries, max_days

    def run(self, uow) -> list[str]:
        """Queue the digests that are due and return their input IDs."""
        uow.require_write()
        submitted_by = self.submitter(uow)
        if submitted_by is None:
            return []
        connection, zone, now, created, digested = uow.connection, self.zone(), self.clock(), [], 0
        cursor, last_day = connection.execute(
            f"SELECT COALESCE(MAX(through_sequence), 0), COALESCE(MAX(day), '') FROM {DIGESTS}").fetchone()
        cutoff = (now.astimezone(zone) - SETTLE).date().isoformat()
        for day, rows in self.due_days(connection, cursor, last_day, cutoff, zone):
            if digested == self.max_days:
                break
            entries = self.entries(connection, rows, day, zone)
            if entries:  # A later digest moves the cursor past a day that adds nothing.
                created += self.admit(connection, day, getattr(zone, "key", str(zone)), entries, rows[-1]["sequence"],
                                      submitted_by, stamp(now))
                digested += 1
        return created

    def due_days(self, connection, cursor: int, last_day: str, cutoff: str, zone) -> list[tuple[str, list]]:
        """The revisions after the cursor by local day; one recorded before ``last_day`` counts to that day."""
        days, day = {}, last_day
        for row in connection.execute(
                f"SELECT b.sequence, r.* FROM {BACKLOG} b JOIN action_revisions r USING (action_id, revision) "
                "WHERE b.sequence > ? ORDER BY b.sequence", (cursor,)):
            day = max(day, _local(row["created_at"], zone).date().isoformat())
            if day >= cutoff:
                break
            days.setdefault(day, []).append(dict(row))
        return list(days.items())

    def admit(self, connection, day, zone_name, entries, through, submitted_by, at) -> list[str]:
        uow, created = SimpleNamespace(connection=connection), []
        groups = self.pack(day, zone_name, entries)
        done = connection.execute(f"SELECT COALESCE(MAX(part), 0) FROM {DIGESTS} WHERE day=?", (day,)).fetchone()[0]
        for part, group in enumerate(groups, done + 1):
            label, input_id = self.label(part, done + len(groups)), new_id()
            values = general_values(input_id, general_arguments(
                "add", digest_path(day, part), self.render(day, zone_name, group, label),
                {"kind": "action_digest", "title": f"Action digest {day}{label}", "origin": "action_log",
                 "origin_ref": f"{day}/{part}"}, self.limit, controlled=True), submitted_by, at)
            insert(uow, DIGESTS, id=new_id(), day=day, part=part, time_zone=zone_name, through_sequence=through,
                   entry_count=len(group), input_id=input_id, created_at=at)
            insert(uow, "context_inputs", **{**values, "payload_json": encode(values["payload_json"])})
            created.append(input_id)
        return created

    def entries(self, connection, rows, day, zone) -> list[Entry]:
        """One entry for the latest state of each Action, except for one recorded and withdrawn within ``rows``."""
        def revision(action_id, number):
            row = connection.execute("SELECT * FROM action_revisions WHERE action_id=? AND revision=?",
                                     (action_id, number)).fetchone()
            require(row, "An Action revision is missing its earlier revision", "invalid_database")
            return row

        actions, names, result = {}, Names(connection), []
        for row in rows:
            actions.setdefault(row["action_id"], []).append(row)
        for action_id, (first, *more) in actions.items():
            last = more[-1] if more else first
            snapshot = _decoded(last["snapshot_json"])
            if first["revision"] > 1:
                before = _decoded(revision(action_id, first["revision"] - 1)["snapshot_json"])
                result.append(self.correction(names, last, snapshot, before, revision(action_id, 1)["created_at"], zone))
            elif last["operation"] != "remove":
                result.append(self.new_entry(names, last, snapshot, day, zone))
        return result

    def new_entry(self, names, row, snapshot, day, zone) -> Entry:
        project_id, project = names.project_of(row, snapshot)
        section = GLOBAL_SECTION if project is None else f"Project: {project}"
        task = names.task_of(snapshot)
        heading, excerpt = (f"Task: {task[0]}", task[1]) if task else (NO_TASK, None)
        line = _with_details(
            f"- {_occurred(snapshot, row['created_at'], day, zone)}, {names.actor(row)}: {_clip(snapshot['text'])} "
            f"{names.reference(row)}",
            {"Also for": [names.project(other) for other in snapshot.get("project_ids", ()) if other != project_id],
             "Related Context objects": _related(snapshot),
             "Tags": [_clip(tag["name"], NAME_CHARS) for tag in snapshot.get("tag_snapshots", ())]})
        return Entry("new", row["sequence"], section, (heading, excerpt), line,
                     (project is None, section.casefold(), task is None, heading.casefold()))

    def correction(self, names, row, snapshot, before, recorded_at, zone) -> Entry:
        project, task = names.project_of(row, snapshot)[1], names.task_of(snapshot)
        subject = (f"the Action recorded {_local(recorded_at, zone).date().isoformat()} by {names.actor(row)} ("
                   f"{'Global' if project is None else f'project {project}'}{f', Task {_quoted(task[0])}' if task else ''})")
        ref, was, section = names.reference(row), _quoted(before["text"]), "Corrections to earlier Actions"
        if row["operation"] == "remove":
            return Entry("withdrawn", row["sequence"], section, None,
                         f"- Withdrawn: {subject}, {was}, did not happen as recorded. {ref}", (row["sequence"],))
        now = _quoted(snapshot["text"])
        if snapshot["text"] != before["text"]:
            line = f"- Corrected: {subject} now reads {now}. It replaces {was}. {ref}"
        else:
            changed = [label for label, name in _DETAILS.items() if snapshot.get(name) != before.get(name)]
            line = (f"- Corrected: {subject}, {now}, has corrected details ({', '.join(changed) or 'no visible change'}); "
                    f"it now happened {_occurred(snapshot, row['created_at'], None, zone)}. {ref}")
        return Entry("corrected", row["sequence"], section, None,
                     _with_details(line, {"Related Context objects": _related(snapshot)}), (row["sequence"],))

    @staticmethod
    def label(part: int, total: int) -> str:
        return "" if total == 1 else f", part {part} of {total}"

    def ordered(self, entries) -> list[Entry]:
        return sorted(entries, key=lambda entry: (False, entry.sort_key, entry.sequence) if entry.kind == "new"
                      else (True, (), entry.sequence))

    def pack(self, day, zone_name, entries) -> list[list[Entry]]:
        """The ordered entries in as few parts as their limits allow. An entry is never cut."""
        def fits(group):
            return self.size(day, zone_name, group, self.label(99999, 99999)) <= self.limit

        groups = []
        for entry in self.ordered(entries):
            if not groups or len(groups[-1]) >= self.part_entries or not fits([*groups[-1], entry]):
                require(fits([entry]), "One Action of the day does not fit the Context source limit", "result_too_large")
                groups.append([])
            groups[-1].append(entry)
        return groups

    def size(self, day, zone_name, entries, label) -> int:
        return len(self.render(day, zone_name, entries, label).encode())

    @staticmethod
    def render(day, zone_name, entries, label) -> str:
        lines = [f"# Action digest {day}{label}", "",
                 f"Accepted Actions recorded in the operational action log on {day} ({zone_name} time). Each line is one "
                 "completed result: when it happened, who did it and what was done, under the project and Task it was "
                 "recorded for. Corrections and withdrawals of Actions recorded earlier are listed at the end."]
        section = task = None
        for entry in entries:
            if entry.section != section:
                section, task = entry.section, None
                lines += ["", f"## {section}", *([] if entry.task else [""])]
            if entry.task and entry.task != task:
                task = heading, excerpt = entry.task
                lines += ["", f"### {heading}", *([f"Task excerpt: {excerpt}"] if excerpt else []), ""]
            lines.append(entry.line)
        return "\n".join([*lines, ""])
