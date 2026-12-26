"""Moves project notes, and with Tables the files that they were imported from, to another project. Ids, paths and contents stay.

The transaction only copies files, so that a rollback leaves the source as it was; a copy that is left over is used by the next
attempt. ``sweep`` removes the source files of moves that are committed. Earlier versions are copied too, since they are immutable."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import uuid

from qorqut_system import private_files

from qorqut_operations.errors import DomainError, require
from qorqut_operations.relationships import relocation as edges
from qorqut_operations.tasks.relocation import (FORMAT, _of_tasks as of_ids, blocker, canonical, digest, existing_tables, marks,
                                                namespace)
from .store import bare, sha256

NOTE_KIND = "project_owned_note"
UPLOAD_KIND = "data_upload"
MAXIMUM_DOCUMENTS = 200
COUNTS = ("documents", "versions", "project_links", "historical_relationships")
VERSIONS = "qdv_document_versions"
VERSION_VALUES = "document_id,version,content,content_sha256,author_id,created_at,reason,restored_from_version"


def file_digest(path: Path):
    try:
        return sha256(path.read_bytes())
    except FileNotFoundError:
        return None


def checked_selection(ids, maximum, noun):
    require(isinstance(ids, (list, tuple)) and 1 <= len(ids) <= maximum and all(isinstance(item, str) and item for item in ids)
            and len({*ids}) == len(ids), f"Name 1 to {maximum} unique {noun} ids")
    return tuple(sorted(ids))


def destination_project(connection, source, destination, noun):
    require(isinstance(destination, str) and destination and destination != source,
            f"Choose a project other than the {noun}'s current project")
    target = connection.execute("SELECT id, slug, name, archived_at FROM projects WHERE id=?", (destination,)).fetchone()
    require(target is not None and target["archived_at"] is None, "Destination project is unavailable", "not_found")
    return [*target][:3]


def selected_rows(connection, table, ids, source, noun):
    found = {row["id"]: dict(row) for row in of_ids(connection, ids, "*", table, "id", source, tail="ORDER BY id")}
    require(len(found) == len(ids), f"{noun} does not exist in this project", "not_found")
    return found


def following(connection, tables, ids, source, table, column, columns="*", project="project_id"):
    """The rows about moving items in a table that not every host has."""
    return of_ids(connection, ids, columns, table, column, source, project=project, tail="ORDER BY id") if table in tables else []


def sorted_blockers(blockers):
    return sorted(blockers, key=lambda item: (item["code"], item.get("task_id") or "", item["message"]))


def retarget_links(connection, links, destination, at):
    for link in links:
        if link["project_id"] == destination:
            connection.execute("DELETE FROM project_item_links WHERE id=?", (link["id"],))
        else:
            connection.execute("UPDATE project_item_links SET target_project_id=?, target_namespace=?, revision=revision+1, updated_at=? "
                               "WHERE id=?", (destination, namespace(destination), at, link["id"]))


def require_unchanged(inspection, ctx, token):
    require(inspection.fingerprint(ctx.principal_id) == token,
            "The selection changed after the preview; preview it again", "revision_conflict")


def require_movable(inspection):
    require(inspection.can_move, "The move is blocked", "move_blocked", details={"blockers": inspection.blockers})


@contextmanager
def unannounced(uow, tables):
    """Drops what the capture triggers write meanwhile: a move is no activity."""
    changes, connection = "inbox_changes" in tables, uow.connection
    last = connection.execute("SELECT COALESCE(MAX(id),0) FROM inbox_changes").fetchone()[0] if changes else None
    yield
    if changes:
        connection.execute("DELETE FROM inbox_changes WHERE id>?", (last,))


class Preview:
    """What inspections of both kinds have; ``material`` is all that the fingerprint covers."""

    @property
    def can_move(self) -> bool:
        return not self.blockers

    def fingerprint(self, principal_id) -> str:
        content = {"format": FORMAT, "kind": self.kind, "principal": principal_id, "material": self.material}
        return hashlib.sha256(canonical(content).encode()).hexdigest()


@dataclass(frozen=True)
class DocumentInspection(Preview):
    kind = "documents"
    source: str
    destination: str
    ids: tuple
    documents: list
    counts: dict
    blockers: list
    material: dict
    rows: dict = field(repr=False, default_factory=dict)


class DocumentRelocation:
    """``root(project_row, relative_path)`` is the folder that the path of a document is relative to."""

    def __init__(self, root):
        if not callable(root):
            raise TypeError("Document relocation needs the host's document_root(project, relative_path)")
        self.root = root

    def location(self, uow, project_id, path) -> Path:
        project, relative = uow.repository("projects").get(project_id, required=True), PurePosixPath(path)
        require(not relative.is_absolute() and ".." not in relative.parts,
                "A registered document path must stay inside its project", "invalid_document")
        return Path(self.root(project, path)) / path

    @staticmethod
    def selection(document_ids):
        return checked_selection(document_ids, MAXIMUM_DOCUMENTS, "document")

    def inspect(self, ctx, uow, source, destination, document_ids, *, kinds=frozenset({NOTE_KIND}), with_tables=()) -> DocumentInspection:
        """``with_tables``: the ids of the Tables that move in the same transaction."""
        ids, connection = self.selection(document_ids), uow.connection
        require(source is not None, "Global documents cannot be moved; only a project's documents can")
        project, tables = destination_project(connection, source, destination, "document"), existing_tables(uow)
        self.sweep(uow)
        found, blockers = selected_rows(connection, "documents", ids, source, "Document"), []
        for identity, row in found.items():
            blockers += [blocker(*obstacle, identity) for obstacle in self._obstacles(
                uow, source, destination, row, kinds, with_tables, tables)]
        versions = connection.execute(
            f"SELECT document_id, version, content_sha256 FROM {VERSIONS} WHERE namespace=? AND document_id IN {marks(ids)} "
            "ORDER BY document_id, version", (namespace(source), *ids)).fetchall() if VERSIONS in tables else []
        if versions and of_ids(connection, ids, "1", VERSIONS, "document_id", namespace(destination), project="namespace", tail="LIMIT 1"):
            blockers.append(blocker("history_exists", "The destination project already has history for one of these documents"))
        carried, historical, refused, related = edges.classify(
            uow, source, destination, {(kind, identity) for identity in ids for kind in edges.DOCUMENT_ENDS})
        links = following(connection, tables, ids, namespace(source), "project_item_links", "target_id", project="target_namespace")
        subscriptions = following(connection, tables, ids, source, "inbox_subscriptions", "source_type='documents' AND source_id", "id")
        blockers = sorted_blockers(blockers + refused)
        # Every key and value counts for the fingerprint, which another version may have to compute again.
        material = {
            "source": source, "destination": destination, "destination_project": project,
            "documents": [[row["id"], row["revision"], row["kind"], row["path"], bare(row["content_hash"])] for row in found.values()],
            "relationships": related, "blockers": blockers,
            **{name: [len(part), digest(part)] for name, part in (("versions", versions), ("project_links", links),
                                                                  ("subscriptions", subscriptions))}}
        counts = {"documents": len(ids), "versions": len(versions), "historical_relationships": historical, "project_links": len(links)}
        shown = [{"id": row["id"], "kind": row["kind"], "path": row["path"], "title": json.loads(row["metadata_json"] or "{}").get("title")}
                 for row in found.values()]
        return DocumentInspection(source, destination, ids, shown, counts, blockers, material,
                                  {"documents": found, "edges": carried, "links": links, "versions": versions, "store": tables})

    def _obstacles(self, uow, source, destination, row, kinds, with_tables, tables):
        connection, path, content = uow.connection, row["path"], bare(row["content_hash"])
        if row["kind"] not in kinds:
            yield "unsupported_document", "Only project notes can be moved (an upload moves with its table)"
            return
        if row["availability"] != "ready":
            yield "document_busy", "The document has an unfinished change"
        if file_digest(self.location(uow, source, path)) != content:
            yield "document_changed", "The document's file differs from its record; open and save it first"
        if connection.execute("SELECT 1 FROM documents WHERE namespace=? AND path=?", (destination, path)).fetchone():
            yield "path_exists", "The destination project already has a document at this path"
        elif file_digest(self.location(uow, destination, path)) not in (None, content):
            yield "path_exists", "The destination project's folder already has a different file at this path"
        if row["kind"] == UPLOAD_KIND and "data_rows" in tables:
            using = connection.execute("SELECT DISTINCT table_id FROM data_rows WHERE project_id=? AND source_upload_id=?",
                                       (source, row["id"]))
            if {table for table, in using} - {*with_tables}:
                yield "upload_in_use", "A table that stays in this project still uses this upload"

    def relocate(self, ctx, uow, source, destination, document_ids, token, *, move_id, at):
        """``token`` is the fingerprint of the preview."""
        uow.require_write()
        inspection = self.inspect(ctx, uow, source, destination, document_ids)
        require_unchanged(inspection, ctx, token)
        with unannounced(uow, inspection.rows["store"]):
            return self.apply(ctx, uow, inspection, move_id=move_id, at=at)

    def apply(self, ctx, uow, inspection, *, move_id, at):
        """The caller has compared the fingerprint. Any error is for it to roll the unit back."""
        uow.require_write()
        require_movable(inspection)
        run, source, destination, ids = uow.connection.execute, inspection.source, inspection.destination, inspection.ids
        documents = inspection.rows["documents"]
        for identity, row in documents.items():
            moved = run("UPDATE documents SET project_id=?, namespace=?, revision=revision+1, updated_at=? WHERE project_id=? AND id=? AND "
                        "revision=?", (destination, destination, at, source, identity, row["revision"]))
            require(moved.rowcount == 1, "A document changed during the move; preview it again", "revision_conflict")
            run("INSERT INTO document_moves(move_id,document_id,kind,source_project_id,destination_project_id,source_path,destination_path,"
                "revision_before,actor_id,moved_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (move_id, identity, row["kind"], source, destination, row["path"], row["path"], row["revision"], ctx.principal_id, at))
        if inspection.rows["versions"]:
            run(f"INSERT INTO {VERSIONS}(namespace,{VERSION_VALUES}) SELECT ?,{VERSION_VALUES} FROM {VERSIONS} "
                f"WHERE namespace=? AND document_id IN {marks(ids)}", (namespace(destination), namespace(source), *ids))
        edges.carry(uow, source, destination, inspection.rows["edges"])
        retarget_links(uow.connection, inspection.rows["links"], destination, at)
        if "inbox_subscriptions" in inspection.rows["store"]:
            run(f"UPDATE inbox_subscriptions SET project_id=? WHERE project_id=? AND source_type='documents' AND source_id IN {marks(ids)}",
                (destination, source, *ids))
        # Last, since all of the above can still fail.
        for row in documents.values():
            self.copy(*(self.location(uow, project, row["path"]) for project in (source, destination)), bare(row["content_hash"]))
        return {"moved": [{"id": identity, "project_id": destination} for identity in ids],
                "counts": {name: inspection.counts.get(name, 0) for name in COUNTS}}

    @staticmethod
    def copy(origin: Path, target: Path, expected):
        data = origin.read_bytes()
        require(sha256(data) == expected, "A document's file changed during the move; preview it again", "revision_conflict")
        if file_digest(target) == expected:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        staged = target.with_name(f".{target.name}.{uuid.uuid4().hex}.moving")
        try:
            with open(staged, "xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            # Unlike a rename, a link never replaces a file.
            private_files.link_entry(staged.parent, staged.name, target.name, follow_symlinks=True)
        except FileExistsError as exc:
            raise DomainError("revision_conflict", "A file appeared at the destination path; preview it again") from exc
        finally:
            staged.unlink(missing_ok=True)

    def sweep(self, uow):
        """Removes the source file of each document's latest move while no document has its path and it is the same as the moved
        file. Returns how many it removed."""
        if "document_moves" not in existing_tables(uow):
            return 0
        removed = 0
        for left, old_path, project_id, path in uow.connection.execute(
                "SELECT m.source_project_id, m.source_path, d.project_id, d.path FROM document_moves m "
                "JOIN documents d ON d.id=m.document_id AND d.project_id=m.destination_project_id "
                "WHERE m.seq=(SELECT MAX(seq) FROM document_moves WHERE document_id=m.document_id) "
                "AND NOT EXISTS (SELECT 1 FROM documents WHERE namespace=m.source_project_id AND path=m.source_path)").fetchall():
            origin = self.location(uow, left, old_path)
            if (content := file_digest(origin)) is not None and content == file_digest(self.location(uow, project_id, path)):
                origin.unlink()
                removed += 1
        return removed
