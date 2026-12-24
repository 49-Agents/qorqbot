"""The project ``work`` folder a service start ensures for every registered project.

A new project's creation makes its ``work`` folder with the ``code`` one (``qorqut_operations.projects.creation``, the
creation layout). A store that already held projects before that layout, or whose projects were created without it,
gets each one its folder here: one idempotent ``mkdir`` per registered project, the same safe effect an agent's own
preparation uses for its ``notes`` and ``work`` folders (``bootstrap/preparation.py``). Nothing is moved, replaced or
adopted; a folder that already exists is left exactly as it is. Whatever goes wrong with one project's folder (a file
or a symbolic link in its place, a missing permission, a read-only disk) concerns that project alone: it is skipped, a
warning in the log names it, the path and the reason, and the start goes on with the other projects. A failure to read
the store still stops the start. A registered project whose folder is missing is skipped too: this step never creates a
project folder. It runs as a service-start prepare step, after the instance is owned and writable and before any
service serves, so a second start changes nothing."""

from __future__ import annotations

import logging

from qorqut.composition.locations import project_root
from qorqut.instance_paths import PROJECTS_DIRECTORY
from qorqut_operations.contracts import DomainError
from qorqut_operations.projects.hierarchy import folder_of
from qorqut_operations.storage import safe_io

LOGGER = logging.getLogger(__name__)
WORK = "work"


def ensure_work_folders(database, paths, *, log=LOGGER) -> dict:
    """Give every registered project whose folder exists its ``work`` folder; the counts of what happened now.

    ``database`` is the runtime's store (one read-only unit lists the projects; creating, archiving and moving
    projects are their own operations and are not touched here) and ``paths`` the instance's ``InstancePaths``.
    Returns ``{"projects": <registered projects>, "created": <folders made now>}``."""
    with database.read() as uow:
        rows = [dict(row) for row in uow.connection.execute("SELECT * FROM projects ORDER BY id")]
    projects = paths.operations / PROJECTS_DIRECTORY
    created = 0
    for row in rows:
        folder = projects / folder_of(row) / WORK
        try:
            if not project_root(paths, row).is_dir():
                continue
            existed = folder.exists()
            safe_io.mkdir(folder)
        except (DomainError, OSError) as reason:
            log.warning("project %s was skipped, its work folder could not be made at %s: %s. The project's folder and "
                        "work must both be real folders Qorqbot can write to; correct that, then start Qorqbot again.",
                        row["slug"], folder, reason)
            continue
        if not existed:
            created += 1
    log.info("project work folders: %d of %d projects needed one", created, len(rows))
    return {"projects": len(rows), "created": created}
