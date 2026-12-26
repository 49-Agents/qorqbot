"""Moves whole Tables to another project in one transaction, with their rows, versions, CRM entries, discussion and the files that they
were imported from. Ids and revisions of the rows stay, and so do the committed versions. An entry keeps its Task wherever that is.

An adapter is one as in ``tasks.relocation``, for a ``TableMove``."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from qorqut_operations.errors import require
from qorqut_operations.documents.relocation import (UPLOAD_KIND, Preview, checked_selection, destination_project, following,
                                                    require_movable, require_unchanged, retarget_links, selected_rows, sorted_blockers,
                                                    unannounced)
from qorqut_operations.relationships import relocation as edges
from qorqut_operations.tasks.relocation import (_add as add, _by_ids as by_ids, _of_tasks as of_ids, blocker, digest, existing_tables,
                                                marks, namespace)

MAXIMUM_TABLES = 100
MAXIMUM_ROWS = 200_000
MAXIMUM_BLOCKERS = 100
# Before the id of a Table in the relocation guard, as the scope triggers expect it; Tasks have none.
GUARD_PREFIX = "table:"
COUNTS = ("tables", "rows", "uploads", "versions", "crm_entries", "comments", "project_links", "historical_relationships")
OF_TABLE = "item_type='table' AND item_id"
SUBSCRIBED = "source_type='data_tables' AND source_id"
# What belongs to a Table by ``table_id``, with what a blocker calls it.
CHILDREN = {"data_rows": "row", "table_versions": "history capture", "crm_entries": "membership"}


def _present(tables):
    return [table for table in CHILDREN if table in tables]


@dataclass(frozen=True)
class TableMove:
    source: str
    destination: str
    ids: tuple[str, ...]


@dataclass(frozen=True)
class TableInspection(Preview):
    kind = "tables"
    move: TableMove
    tables: list
    counts: dict
    blockers: list
    material: dict
    rows: dict = field(repr=False, default_factory=dict)


class TableRelocation:
    """``documents`` is the ``DocumentRelocation`` for the imported files; without it a Table that has any cannot move."""

    def __init__(self, adapters: Sequence = (), *, documents=None):
        self.adapters, self.documents = tuple(adapters), documents

    @staticmethod
    def selection(table_ids) -> tuple[str, ...]:
        return checked_selection(table_ids, MAXIMUM_TABLES, "Table")

    def inspect(self, ctx, uow, source, destination, table_ids) -> TableInspection:
        ids, connection = self.selection(table_ids), uow.connection
        require(source is not None, "A Global table cannot be moved; only a project's tables can")
        project = destination_project(connection, source, destination, "table")
        require(connection.execute("SELECT 1 FROM projects WHERE id=?", (source,)).fetchone() is not None,
                "Source project is unavailable", "not_found")
        found = selected_rows(connection, "data_tables", ids, source, "Table")
        move, tables, blockers = TableMove(source, destination, ids), existing_tables(uow), []

        def block(code, message, table_id=None):
            blockers.append(blocker(code, message, table_id))

        def there(table, column):
            return of_ids(connection, ids, "1", table, column, destination, tail="LIMIT 1")

        for row in of_ids(connection, ids, "id", "data_tables", "id", destination):
            block("table_id_exists", "The destination project already has a table with this id", row["id"])
        children = {table: following(connection, tables, ids, source, table, "table_id") for table in CHILDREN}
        data_rows, versions, entries = children.values()
        require(len(data_rows) + len(entries) <= MAXIMUM_ROWS,
                f"These tables hold more than {MAXIMUM_ROWS} rows; move fewer at once", "result_too_large")
        for row in versions:
            if row["git_commit"] is None:
                block("history_pending", "The table's latest change is still being saved to its history; try again once it is saved",
                      row["table_id"])
        imported, moving_uploads = [row for row in data_rows if row["source_upload_id"]], None
        uploads = sorted({row["source_upload_id"] for row in imported})
        if uploads and self.documents is not None:
            moving_uploads = self.documents.inspect(ctx, uow, source, destination, uploads, kinds=frozenset({UPLOAD_KIND}), with_tables=ids)
            blockers += moving_uploads.blockers
        elif uploads:
            for table_id in sorted({row["table_id"] for row in imported}):
                block("table_upload", "Rows of this table came from an uploaded file, which cannot move here", table_id)
        for table, noun in CHILDREN.items():
            if next(by_ids(connection, f"SELECT 1 FROM {table} WHERE project_id=? AND id IN ", destination,
                           [row["id"] for row in children[table]]), None):
                block(f"{table}_id_exists", f"The destination project already has a table {noun} with the same id")
        messages = of_ids(connection, ids, "item_id, id, event_id, created_at, reference_namespace", "thread_messages", OF_TABLE, source,
                          tail="ORDER BY item_id, id")
        if next(by_ids(connection, "SELECT 1 FROM thread_messages WHERE project_id=? AND id IN ", destination,
                       [row["id"] for row in messages]), None):
            block("message_id_exists", "The destination project already has a discussion entry with the same id")
        follows = of_ids(connection, ids, "*", "thread_follows", OF_TABLE, source, tail="ORDER BY item_id, principal_id")
        if there("thread_follows", OF_TABLE):
            block("follow_exists", "The destination project already has follows for the same tables")
        subscriptions = following(connection, tables, ids, source, "inbox_subscriptions", SUBSCRIBED, "id, agent_id, source_id")
        if subscriptions and there("inbox_subscriptions", SUBSCRIBED):
            block("subscription_exists", "The destination project already has subscriptions for the same tables")
        carried, historical, refused, related = edges.classify(uow, source, destination, {("table", identity) for identity in ids})
        blockers += refused
        links = following(connection, tables, ids, namespace(source), "project_item_links", "target_id",
                          project="target_type='table' AND target_namespace")
        # Every key and value counts for the fingerprint, which another version may have to compute again.
        material = {
            "source": source, "destination": destination, "destination_project": project,
            "tables": [[row["id"], row["revision"], row["updated_at"], row["table_kind"]] for row in found.values()],
            **{name: [len(part), digest([[row["id"], row[column]] for row in part])] for name, part, column in (
                ("rows", data_rows, "revision"), ("versions", versions, "git_commit"), ("entries", entries, "revision"))},
            **{name: [len(part), digest(part)] for name, part in (
                ("messages", messages), ("follows", follows), ("subscriptions", subscriptions), ("project_links", links))},
            "relationships": related, **({"uploads": moving_uploads.material} if moving_uploads else {})}
        counts = {"tables": len(ids), "rows": len(data_rows), "versions": len(versions), "crm_entries": len(entries),
                  "uploads": len(uploads), "comments": len(messages), "historical_relationships": historical, "project_links": len(links)}
        for adapter in self.adapters:
            report = adapter.inspect(uow, move)
            material["adapter:" + adapter.name] = report.material
            add(counts, report.counts)
            blockers += map(dict, report.blockers)
        blockers = sorted_blockers(blockers)
        if more := len(blockers[MAXIMUM_BLOCKERS:]):
            blockers[MAXIMUM_BLOCKERS:] = [blocker("more_blockers", f"{more} more reasons are not listed")]
        material["blockers"] = blockers
        shown = [{"id": row["id"], "title": row["title"], "table_kind": row["table_kind"], "archived": bool(row["archived"])}
                 for row in found.values()]
        return TableInspection(move, shown, counts, blockers, material,
                               {"tables": found, "edges": carried, "links": links, "store": tables, "uploads": moving_uploads})

    def apply(self, ctx, uow, source, destination, table_ids, token, *, move_id, at):
        """``token`` is the fingerprint of the preview. Any error is for the caller to roll the unit back."""
        uow.require_write()
        inspection = self.inspect(ctx, uow, source, destination, table_ids)
        require_unchanged(inspection, ctx, token)
        require_movable(inspection)
        move, rows, run, ids = inspection.move, inspection.rows, uow.connection.execute, inspection.move.ids
        counts, store = {name: inspection.counts.get(name, 0) for name in COUNTS}, rows["store"]

        def carry(table, column, also="", *values):
            run(f"UPDATE {table} SET project_id=?{also} WHERE project_id=? AND {column} IN {marks(ids)}",
                (destination, *values, source, *ids))

        with uow.relocating(source, destination, [GUARD_PREFIX + identity for identity in ids]):
            with unannounced(uow, store):
                for identity, row in rows["tables"].items():
                    moved = run("UPDATE data_tables SET project_id=?, revision=revision+1, updated_at=? WHERE project_id=? AND id=? AND "
                                "revision=?", (destination, at, source, identity, row["revision"]))
                    require(moved.rowcount == 1, "A table changed during the move; preview it again", "revision_conflict")
                for table in _present(store):
                    carry(table, "table_id")
                # The first move pins the scope that the references in a message are relative to.
                carry("thread_messages", OF_TABLE, ", reference_namespace=COALESCE(reference_namespace, ?)", namespace(source))
                carry("thread_follows", OF_TABLE)
                if "inbox_subscriptions" in store:
                    carry("inbox_subscriptions", SUBSCRIBED)
                edges.carry(uow, source, destination, rows["edges"])
                retarget_links(uow.connection, rows["links"], destination, at)
                if rows["uploads"] is not None:
                    self.documents.apply(ctx, uow, rows["uploads"], move_id=move_id, at=at)
                for adapter in self.adapters:
                    add(counts, adapter.apply(uow, move, at))
                for identity, row in rows["tables"].items():
                    run("INSERT INTO table_moves(move_id,table_id,source_project_id,destination_project_id,revision_before,actor_id,"
                        "moved_at) VALUES(?,?,?,?,?,?,?)", (move_id, identity, source, destination, row["revision"], ctx.principal_id, at))
            self.verify(uow, move, inspection)
        return {"moved": [{"id": identity, "project_id": destination} for identity in ids], "counts": counts}

    @staticmethod
    def verify(uow, move, inspection):
        connection, children = uow.connection, _present(inspection.rows["store"])
        parts = [("data_tables", "id"), ("thread_messages", OF_TABLE), *((table, "table_id") for table in children)]
        require(not any(of_ids(connection, move.ids, "1", table, column, move.source, tail="LIMIT 1") for table, column in parts),
                "The move left records behind; nothing was changed", "relocation_failed")
        require(not any(connection.execute(f'PRAGMA foreign_key_check("{table}")').fetchone() is not None for table in children),
                "The move would leave a dangling reference; nothing was changed", "relocation_failed")
