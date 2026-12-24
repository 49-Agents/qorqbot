"""The activity hook's report of files written as plain files into a project's notes folder: the service raises the
flare for that agent.

The PostToolUse scan of the projects' notes folders (``bootstrap/activity_hook.py``) finds files a shell command wrote and
posts the operations-relative project folder and the paths to ``/api/agent/attention-hook``. This resolves the folder to
its registered project, validates each path against that project's own `notes/` folder and the document registry, applies
the hourly limit, and raises one flare as the reporting agent (``experience/flares.py``).
"""

from datetime import datetime, timedelta, timezone

from qorqut_operations.application.plans import timestamp
from qorqut_operations.contracts import DomainError
from qorqut.composition.locations import project_root

MAX_PATHS = 20
PATH_LIMIT = 4096
FLARE_INTERVAL = timedelta(hours=1)
NOTE_KINDS = ('project_note', 'agent_note', 'journal', 'project_owned_note')


def _folder_parts(folder):
    """The ``projects/<slug>(/subprojects/<slug>)*`` segments of one reported project folder, or its refusal."""
    message = 'A notes report requires its project folder'
    if not isinstance(folder, str) or not folder or len(folder) > PATH_LIMIT or '\\' in folder or '\0' in folder:
        raise DomainError('validation_error', message)
    parts = folder.split('/')
    if len(parts) < 2 or parts[0] != 'projects' or any(part in ('', '.', '..') for part in parts):
        raise DomainError('validation_error', message)
    return parts


def _project(runtime, uow, folder):
    """The registered project whose own folder the report names, and that folder; anything below or beside a project
    folder (``.../notes``, ``.../code``) is not a project and is refused."""
    parts = _folder_parts(folder)
    try:
        # The one resolution of a project's folder: its slug, or a subproject's nested folder, and never a path
        # through a symlink.
        root = runtime.paths.project_root('/'.join(parts[1:]))
    except (ValueError, OSError) as exc:  # InstancePathError: an unsafe or symlinked project folder
        raise DomainError('validation_error', 'The notes report folder is not a registered project') from exc
    rows = uow.connection.execute('SELECT * FROM projects WHERE workspace=?', (str(root),)).fetchall()
    if len(rows) != 1 or project_root(runtime.paths, rows[0]) != root:
        raise DomainError('validation_error', 'The notes report folder is not a registered project')
    return rows[0], root


def _paths(project, root, paths, uow):
    """The reported paths that name an unregistered file under the project's own notes, and the dropped ones."""
    if not isinstance(paths, list) or not 0 < len(paths) <= MAX_PATHS:
        raise DomainError("validation_error", f"A notes report carries 1 to {MAX_PATHS} paths")
    notes = root / 'notes'
    try:
        if notes.resolve() != notes:
            raise DomainError('validation_error', 'The project notes folder cannot be a symlink')
    except (OSError, RuntimeError, ValueError) as exc:
        raise DomainError('validation_error', 'The project notes folder is unavailable') from exc
    kept, dropped, seen = [], [], set()
    for value in paths:
        if not isinstance(value, str) or not value.strip():
            raise DomainError("validation_error", "A notes report path is blank")
        parts = value.split("/")
        if (len(value) > PATH_LIMIT or "\0" in value or "\\" in value or not parts[0] == "notes" or "" in parts
                or "." in parts or ".." in parts or len(parts) < 2):
            dropped.append({"path": value, "reason": "not a notes path"})
            continue
        try:
            resolved = (root / value).resolve()
            if notes not in resolved.parents:
                dropped.append({"path": value, "reason": "not a notes path"})
                continue
        except (OSError, RuntimeError, ValueError):
            dropped.append({"path": value, "reason": "not a notes path"})
            continue
        if uow.connection.execute(
                f"SELECT 1 FROM documents WHERE project_id=? AND path=? "
                f"AND kind IN ({','.join('?' * len(NOTE_KINDS))}) LIMIT 1",
                (project['id'], value, *NOTE_KINDS)).fetchone() is not None:
            dropped.append({"path": value, "reason": "registered"})
            continue
        if value not in seen:
            kept.append(value)
            seen.add(value)
    return sorted(kept), dropped


def report(runtime, context, session_id, project_folder, paths, *, now=None):
    """``{"raised": bool, ...}`` for one hook report, with validation, the rate limit and the flare itself."""
    if runtime.paths is None:
        raise DomainError("invalid_configuration", "The notes report requires the instance paths")
    if not isinstance(session_id, str) or not 0 < len(session_id) <= 128 or "\0" in session_id:
        raise DomainError("validation_error", "A notes report requires its session id")
    from qorqut.experience.flares import Flares, HOOK_NOTE
    moment = now or datetime.now(timezone.utc)
    # A flare's own ``raised_at`` is the registry's timestamp format; the limit compares the same text.
    since = timestamp(lambda: moment - FLARE_INTERVAL)
    # Validation, the hourly check and the ordinary flare_raise handlers share the writer transaction.
    # Concurrent hook calls cannot both pass the limit.
    with runtime.database.transaction(operation='notes_hook.report') as uow:
        project, root = _project(runtime, uow, project_folder)
        kept, dropped = _paths(project, root, paths, uow)
        if not kept:
            return {"raised": False, "dropped": dropped}
        # One flare per agent per project per hour: the same report or a different one within the hour is the
        # same moment for the Learning Applier, and the note carries the path set it was raised with.
        recent = uow.connection.execute(
            "SELECT f.id FROM flares f JOIN flare_items i ON i.flare_id=f.id "
            "WHERE f.agent_id=? AND i.kind='project' AND i.item_id=? AND f.raised_at>? "
            "AND substr(f.note,1,?)=? ORDER BY f.raised_at DESC LIMIT 1",
            (context.principal_id, project["id"], since, len(HOOK_NOTE) + 2, HOOK_NOTE + ': ')).fetchone()
        if recent is not None:
            return {"raised": False, "reason": "rate_limited", "flare_id": recent[0], "dropped": dropped}
        flare = Flares(runtime.experience).raise_for_hook(context, project, kept, session_id, uow)
        return {"raised": True, "flare": flare, "dropped": dropped}