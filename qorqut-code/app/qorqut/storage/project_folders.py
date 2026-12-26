import logging

from qorqut.composition.locations import project_root
from qorqut.instance_paths import PROJECTS_DIRECTORY
from qorqut_operations.contracts import DomainError
from qorqut_operations.projects.hierarchy import folder_of
from qorqut_operations.storage import safe_io

LOGGER = logging.getLogger(__name__)


def ensure_work_folders(database, paths, *, log=LOGGER) -> dict:
    with database.read() as uow:
        projects = [dict(row) for row in uow.connection.execute("SELECT * FROM projects ORDER BY id")]
    created = 0
    for project in projects:
        work = paths.operations / PROJECTS_DIRECTORY / folder_of(project) / "work"
        try:
            if project_root(paths, project).is_dir():
                missing = not work.exists()
                safe_io.mkdir(work)
                created += missing
        except (DomainError, OSError) as reason:  # concerns this project alone, so the start goes on
            log.warning("project %s was skipped, its work folder could not be made at %s: %s. The project's folder and "
                        "work must both be real folders Qorqbot can write to; correct that, then start Qorqbot again.",
                        project["slug"], work, reason)
    log.info("project work folders: %d of %d projects needed one", created, len(projects))
    return {"projects": len(projects), "created": created}
