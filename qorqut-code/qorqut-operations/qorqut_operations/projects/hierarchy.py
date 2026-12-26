"""A subproject is a row of ``projects`` with a ``parent_id``. Its ``folder``, relative to the projects directory, is inside its
parent's; that of a top-level project is its slug, and the column is NULL. ``archived_with`` names the project with which it was
archived. Every walk ends also in a damaged store."""

from __future__ import annotations

from qorqut_operations.errors import require

MAX_DEPTH = 50
SUBPROJECTS = "subprojects"


def folder_of(row) -> str:
    return "folder" in row.keys() and row["folder"] or row["slug"]


def stored_folder(parent_row, slug):
    """The ``folder`` of a project below ``parent_row``, which is None at the top level."""
    return None if parent_row is None else f"{folder_of(parent_row)}/{SUBPROJECTS}/{slug}"


def _row(connection, project_id):
    return connection.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()


def ancestors(connection, project_id) -> list:
    """From the root down to the parent."""
    chain, seen, row = [], {project_id}, _row(connection, project_id)
    while row is not None and row["parent_id"] and row["parent_id"] not in seen and len(seen) <= MAX_DEPTH:
        seen.add(row["parent_id"])
        row = _row(connection, row["parent_id"])
        if row is not None:
            chain.insert(0, row)
    return chain


def lineage(connection, project_id) -> list:
    own = _row(connection, project_id)
    return [*ancestors(connection, project_id), *([] if own is None else [own])]


def children(connection, project_id, *, include_archived=True) -> list:
    active = "" if include_archived else " AND archived_at IS NULL"
    return connection.execute(f"SELECT * FROM projects WHERE parent_id=?{active} ORDER BY name, id", (project_id,)).fetchall()


def descendants(connection, project_id) -> list:
    """All below it, level by level."""
    found, seen, level = [], {project_id}, [project_id]
    for _ in range(MAX_DEPTH):
        below = connection.execute(f"SELECT * FROM projects WHERE parent_id IN ({','.join('?' * len(level))}) ORDER BY name, id", level)
        rows = [row for row in below if row["id"] not in seen]
        level = [row["id"] for row in rows]
        if not level:
            break
        seen.update(level)
        found += rows
    return found


def path_view(connection, project_id) -> list:
    return [{name: row[name] for name in ("id", "name", "slug")} for row in lineage(connection, project_id)]


def require_parent(connection, parent_id, *, moving=None):
    """The row of a project that can take a new subproject, or the existing project ``moving``."""
    row = _row(connection, parent_id)
    require(row is not None, "The parent project does not exist", "not_found")
    require(row["archived_at"] is None, "The parent project is archived; restore it first", "project_archived")
    above = ancestors(connection, parent_id)
    require(moving is None or moving not in (parent_id, *(ancestor["id"] for ancestor in above)),
            "A project cannot be placed under itself or one of its own subprojects")
    require(len(above) + 1 < MAX_DEPTH, "Projects cannot be nested this deep")
    return row
