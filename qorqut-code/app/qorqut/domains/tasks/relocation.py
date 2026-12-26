from __future__ import annotations

import json

from qorqut_operations.contracts import DomainError
from qorqut_operations.tasks.relocation import (FOREIGN_KEY_CHILDREN, AdapterReport, Relocation, blocker, digest,
                                                existing_tables, marks, scope_of)

# Permanent extension receipts keyed by (project_id, task_id): only their scope follows the Task. One not installed is skipped.
TASK_RECEIPTS = ("outreach_handoffs",)
ACTIVE_JOB_STATES = ("queued", "running", "applying", "waiting_signoff", "cancel_requested")
# Active work by table: the SQL of its state, the active states and what a message calls it. A routine's state is its schedule's.
ACTIVE_WORK = {
    "signoffs": ("state", ("pending", "approved"), "approval proposals"),
    "jobs": ("state", ACTIVE_JOB_STATES, "background jobs"),
    "routines": ("(SELECT s.status FROM schedules s WHERE s.id=routines.id)", ("active", "paused"), "routines")}
MAXIMUM_ROWS = 5_000
TIMELINE = ("timeline_entries", "timeline_questions")
CARD_FIELDS = ("source_json", "reference_json", "context_json", "references_json")
KEY_TAKEN = "SELECT 1 FROM {} WHERE source_key=?"


def source_key(kind, project_id, identity) -> str:
    return f"source:{project_id or 'global'}:{kind}:{identity}"


def decoded(text):
    """A stored JSON value; anything that is not JSON as it was stored."""
    if isinstance(text, (bytes, bytearray)):
        text = text.decode("utf-8", "replace")
    try:
        return json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return text


def task_references(value, scope):
    """``(task id, scope)`` of every typed Task reference at any depth. An object that names its own scope passes it to all
    inside it; a bare string equal to an id is no reference."""
    if isinstance(value, list):
        for item in value:
            yield from task_references(item, scope)
    if not isinstance(value, dict):
        return
    named_scope = scope_of(value["namespace"]) if isinstance(value.get("namespace"), str) else (False, None)
    if "project_id" in value:
        scope = value["project_id"]
    elif named_scope[0]:
        scope = named_scope[1]
    elif value.get("scope") == "global":
        scope = None
    listed = value.get("task_ids")
    named = [value.get("task_id"), *(listed if isinstance(listed, list) else ())]
    named += [value.get(key) for field, kind, key in (("type", "task", "id"), ("resource_type", "tasks", "resource_id"),
                                                      ("item_type", "task", "item_id")) if value.get(field) == kind]
    yield from ((identity, scope) for identity in named if isinstance(identity, str))
    for item in value.values():
        yield from task_references(item, scope)


def rewrite(value, source, destination, ids):
    """``(value, count)`` with every exact ``{type: task, id, project_id: source}`` reference moved to the destination."""
    if isinstance(value, dict):
        if value.get("type") == "task" and value.get("id") in ids and value.get("project_id") == source:
            return {**value, "project_id": destination}, 1
        parts = [rewrite(item, source, destination, ids) for item in value.values()]
        return dict(zip(value, (part for part, _ in parts))), sum(count for _, count in parts)
    if isinstance(value, list):
        parts = [rewrite(item, source, destination, ids) for item in value]
        return [part for part, _ in parts], sum(count for _, count in parts)
    return value, 0


# What the Task and the Table adapter share. ``move`` has ``ids``, ``source`` and ``destination``; None is Global.


def following(connection, tables, table, where, move, order="id"):
    """The rows of a table that may not be installed; ``where`` ends with ``<scope> IS ? AND <id column>``."""
    if table not in tables:
        return []
    return connection.execute(f'SELECT * FROM "{table}" WHERE {where} IN {marks(move.ids)} ORDER BY {order}',
                              (move.source, *move.ids)).fetchall()


def conversations_of(kind, connection, tables, move):
    return following(connection, tables, "owner_conversations",
                     f"peer_agent_id IS NULL AND source_type='{kind}' AND project_id IS ? AND source_id", move)


def input_links_of(kind, connection, tables, move):
    return following(connection, tables, "signoff_source_links", f"source_type='{kind}' AND source_project_id IS ? AND source_id", move)


def snapshot(conversations, cards, links):
    """The digests that bind a preview token to these rows."""
    def keyed(rows, *more):
        return digest([[row[name] for name in ("id", "revision", "source_key", *more)] for row in rows])
    return {"conversations": keyed(conversations, "latest_sequence"), "cards": keyed(cards), "input_links": rows_digest(links)}


def rows_digest(rows):
    return digest([list(row) for row in rows])


def message_count(connection, conversations):
    return sum(connection.execute("SELECT COUNT(*) FROM owner_conversation_messages WHERE conversation_id=?", (row["id"],)).fetchone()[0]
               for row in conversations)


def taken(connection, query, places, code, message):
    """A blocker for each ``(query values, *blocker arguments)`` whose place at the destination is occupied."""
    return [blocker(code, message, *named) for values, *named in places if connection.execute(query, values).fetchone()]


def link_places(kind, links, move):
    return [((link["signoff_id"], kind, link["source_id"], move.destination), link["source_id"]) for link in links]


LINK_TAKEN = "SELECT 1 FROM signoff_source_links WHERE signoff_id=? AND source_type=? AND source_id=? AND source_project_id IS ?"


def advance(connection, table, row, **values):
    changed = connection.execute(f"UPDATE {table} SET {''.join(f'{name}=?,' for name in values)}revision=revision+1 "
                                 "WHERE id=? AND revision=?", (*values.values(), row["id"], row["revision"])).rowcount
    if changed != 1:
        raise DomainError("revision_conflict", "A private conversation or Focus card changed during the move; preview it again")


def carry(uow, kind, move, conversations, links, at):
    for link in links:
        advance(uow.connection, "signoff_source_links", link, source_project_id=move.destination,
                source_namespace="project:" + move.destination if move.destination else "global")
    for row in conversations:
        advance(uow.connection, "owner_conversations", row, project_id=move.destination,
                source_key=source_key(kind, move.destination, row["source_id"]), updated_at=at)


def carry_card(uow, row, at, **values):
    advance(uow.connection, "focus_cards", row, **values, updated_at=at)
    uow.next_sequence("focus_board")


def active_rows(connection, tables, table, columns, noun):
    """Every active row of one work table with those of ``columns`` it has, or None; never a partial scan."""
    present = {row["name"] for row in connection.execute(f'PRAGMA table_info("{table}")')} if table in tables else ()
    selected = [name for name in columns if name in present]
    if not selected:
        return None
    state, states, label = ACTIVE_WORK[table]
    rows = connection.execute(f"SELECT id, {', '.join(selected)} FROM {table} WHERE {state} IN {marks(states)} ORDER BY id LIMIT ?",
                              (*states, MAXIMUM_ROWS + 1)).fetchall()
    if len(rows) > MAXIMUM_ROWS:
        raise DomainError("result_too_large", f"Too many active {label} to check them for these {noun}; finish or cancel some first")
    return [dict(row) for row in rows]


def work_report(table, hits, noun, material, *, named=False):
    """The blockers of the active rows ``hits`` that name a moved record, which are recorded in ``material``."""
    material[table] = [len(hits), digest([[identity] for identity in hits])]
    names = f" ({', '.join(map(str, hits[:5]))}{' and more' if len(hits) > 5 else ''})" if named else ""
    return [blocker("unsupported_binding", f"{len(hits)} active {ACTIVE_WORK[table][2]} name these {noun}{names}; "
                                           "finish or cancel them first")] if hits else []


class HostRelocation:
    """The host's ``RelocationAdapter`` of a Task move: rows that follow the Task are rewritten in the same transaction, a
    binding that cannot follow blocks the move, and everything else stays as history."""

    name = "host"

    def __init__(self, application=None):
        self.application = application

    def inspect(self, uow, relocation: Relocation) -> AdapterReport:
        connection, tables = uow.connection, existing_tables(uow)
        conversations, cards, links, reports, timeline, receipts, attention = (
            read(connection, tables, relocation) for read in (
                self.conversations, self.cards, self.input_links, self.report_links, self.timeline_rows, self.receipts,
                self.attention_rows))
        material = {**snapshot(conversations, cards, links), "report_links": rows_digest(reports), "timeline": rows_digest(timeline),
                    "receipts": digest([[table, *row] for table, row in receipts])}
        counts = {"private_messages": message_count(connection, conversations), "focus_cards": len(cards), "input_links": len(links),
                  "report_links": len(reports), "timeline_rows": len(timeline), "extension_receipts": len(receipts)}
        destination = relocation.destination
        blockers = [
            *taken(connection, LINK_TAKEN, link_places("task", links, relocation),
                   "input_link_exists", "The destination already has this input dependency"),
            *taken(connection, KEY_TAKEN.format("owner_conversations"),
                   [((source_key("task", destination, row["source_id"]),), row["source_id"]) for row in conversations],
                   "conversation_exists", "The destination project already has a private conversation for this Task"),
            *taken(connection, KEY_TAKEN.format("focus_cards"),
                   [((row["rewritten_key"],), self.card_task(row, relocation)) for row in cards if row["rewritten_key"]],
                   "focus_card_exists", "The destination project already has a Focus card for this Task"),
            *self.unclassified_children(connection, tables, relocation),
            *self.active_bindings(connection, tables, relocation, material),
            *taken(connection, "SELECT 1 FROM attention_memberships WHERE agent_id=? AND task_project_id IS ? AND task_id=?",
                   [((row["agent_id"], destination, row["task_id"]), row["task_id"]) for _, row in attention],
                   "attention_membership_exists", "The destination already has this Attention membership")]
        if "attention_memberships" in tables:
            material["attention"] = digest([[table, *row] for table, row in attention])
            counts["attention_references"] = len(attention)
        return AdapterReport(counts, blockers, material)

    @staticmethod
    def attention_rows(connection, tables, relocation):
        rows = following(connection, tables, "attention_memberships", "task_project_id IS ? AND task_id", relocation)
        if len(rows) > MAXIMUM_ROWS:
            raise DomainError("result_too_large", "Too many Attention references to move safely")
        return [("attention_memberships", row) for row in rows]

    @staticmethod
    def conversations(connection, tables, relocation):
        return conversations_of("task", connection, tables, relocation)

    @staticmethod
    def card_task(row, relocation):
        for field in CARD_FIELDS[:3]:
            named = decoded(row[field] or None)
            if isinstance(named, dict) and named.get("type") == "task" and named.get("id") in relocation.ids:
                return named["id"]
        return row["source_key"].rpartition(":")[2]

    @staticmethod
    def _rewritten(row, relocation):
        """The changed JSON values of a Focus card's fields."""
        found, ids = {}, set(relocation.ids)
        for field in CARD_FIELDS:
            if row[field]:
                value, count = rewrite(decoded(row[field]), relocation.source, relocation.destination, ids)
                if count:
                    found[field] = value
        return found

    def cards(self, connection, tables, relocation):
        """Focus cards bound to a moved Task by source key or by a reference in their JSON, as dicts with ``rewritten_key``."""
        if "focus_cards" not in tables:
            return []
        keys = {source_key("task", relocation.source, identity): source_key("task", relocation.destination, identity)
                for identity in relocation.ids}
        rows = ({**dict(row), "rewritten_key": keys.get(row["source_key"])}
                for row in connection.execute("SELECT * FROM focus_cards ORDER BY id"))
        found = [row for row in rows if row["rewritten_key"] or self._rewritten(row, relocation)]
        if len(found) > MAXIMUM_ROWS:
            raise DomainError("result_too_large", "Too many Focus cards reference these Tasks to move them safely")
        return found

    @staticmethod
    def receipts(connection, tables, relocation):
        return [(table, (row["id"], row["task_id"])) for table in TASK_RECEIPTS
                for row in following(connection, tables, table, "project_id IS ? AND task_id", relocation)]

    @staticmethod
    def unclassified_children(connection, tables, relocation):
        """Foreign keys to ``tasks`` nothing here carries, so that a table added later is never silently orphaned."""
        found = []
        for table in sorted(tables - FOREIGN_KEY_CHILDREN - {"attention_memberships", *TASK_RECEIPTS}):
            if table.startswith("sqlite_"):
                continue
            keys = {}
            for row in connection.execute(f'PRAGMA foreign_key_list("{table}")'):
                if row["table"] == "tasks":
                    keys.setdefault(row["id"], {}).setdefault(row["to"] or "id", row["from"])
            for columns in keys.values():
                if "id" not in columns:
                    continue
                scope = columns.get("project_id")
                count = connection.execute(
                    f'SELECT COUNT(*) FROM "{table}" WHERE ' + (f'"{scope}" IS ? AND ' if scope else "")
                    + f'"{columns["id"]}" IN {marks(relocation.ids)}', (*([relocation.source] if scope else ()), *relocation.ids)).fetchone()[0]
                if count:
                    found.append(blocker("unsupported_binding", f"{count} {table.replace('_', ' ')} record(s) are bound to these Tasks "
                                                                "and cannot be moved with them; resolve or remove them first"))
        return found

    def active_bindings(self, connection, tables, relocation, material):
        """Active work that names a moved Task by a typed reference in the source's scope."""
        ids, found = set(relocation.ids), []

        def named(row):
            scope, parts = row.get("project_id"), decoded(row.get("arguments_json"))
            if "change_set" in row:
                plan = decoded(row["change_set"])
                plan = plan if isinstance(plan, dict) else {}
                valid, scope = scope_of(plan.get("target_namespace"))
                scope = scope if valid else row["review_project_id"]
                parts = [*map(plan.get, ("arguments", "expected_targets", "changes")), decoded(row["expected_targets_json"])]
            return any(identity in ids and at == relocation.source for identity, at in task_references(parts, scope))

        for table in ACTIVE_WORK:
            columns = ("review_project_id", "change_set", "expected_targets_json") if table == "signoffs" else ("project_id", "arguments_json")
            rows = active_rows(connection, tables, table, columns, "Tasks") or ()
            found += work_report(table, [row["id"] for row in rows if named(row)], "Tasks", material, named=True)
        if "overseer_development_tasks" in tables:
            rows = connection.execute("SELECT request_key, task_id, task_ref_json FROM overseer_development_tasks WHERE task_id IN "
                                      + marks(relocation.ids), relocation.ids).fetchall()
            material["overseer_development_tasks"] = [len(rows), digest([[row["request_key"], row["task_id"]] for row in rows])]
            count = sum((decoded(row["task_ref_json"]) or {}).get("project_id") == relocation.source for row in rows)
            if count:
                found.append(blocker("unsupported_binding", f"{count} Overseer development binding(s) point at these Tasks"))
        return found

    @staticmethod
    def input_links(connection, tables, relocation):
        return input_links_of("task", connection, tables, relocation)

    @staticmethod
    def report_links(connection, tables, relocation):
        return following(connection, tables, "signoff_report_tasks", "task_project_id IS ? AND task_id", relocation, "signoff_id")

    @staticmethod
    def timeline_rows(connection, tables, relocation):
        return [(table, row["id"]) for table in TIMELINE
                for row in following(connection, tables, table, "item_type='task' AND project_id IS ? AND item_id", relocation)]

    def apply(self, uow, relocation: Relocation, at: str):
        connection, tables, destination = uow.connection, existing_tables(uow), relocation.destination
        conversations, links, cards, attention = (read(connection, tables, relocation) for read in (
            self.conversations, self.input_links, self.cards, self.attention_rows))
        counts = {"private_messages": message_count(connection, conversations), "focus_cards": len(cards), "input_links": len(links)}
        carry(uow, "task", relocation, conversations, links, at)
        for name, found, change in (("report_links", ("signoff_report_tasks",), "task_project_id=?,revision=revision+1 WHERE task_project_id IS ? AND task_id"),
                                    ("timeline_rows", TIMELINE, "project_id=? WHERE item_type='task' AND project_id IS ? AND item_id"),
                                    ("extension_receipts", TASK_RECEIPTS, "project_id=? WHERE project_id IS ? AND task_id")):
            counts[name] = sum(connection.execute(f'UPDATE "{table}" SET {change} IN {marks(relocation.ids)}',
                                                  (destination, relocation.source, *relocation.ids)).rowcount
                               for table in found if table in tables)
        for row in cards:
            values = {field: json.dumps(value) for field, value in self._rewritten(row, relocation).items()}
            if row["rewritten_key"]:
                values["source_key"] = row["rewritten_key"]
            carry_card(uow, row, at, **values)
        if "attention_memberships" in tables:
            counts["attention_references"] = len(attention)
        for table, row in attention:
            advance(connection, table, row, task_project_id=destination)
        return counts
