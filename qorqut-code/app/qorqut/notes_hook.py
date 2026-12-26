from datetime import datetime, timedelta, timezone

from qorqut_operations.application.plans import timestamp
from qorqut_operations.contracts import DomainError
from qorqut.composition.locations import project_root

MAX_PATHS = 20
PATH_LIMIT = 4096
FLARE_INTERVAL = timedelta(hours=1)
NOTE_KINDS = ('project_note', 'agent_note', 'journal', 'project_owned_note')


def _invalid(message):
    return DomainError('validation_error', message)


def _project(runtime, uow, folder):
    missing = _invalid('A notes report requires its project folder')
    if not isinstance(folder, str) or not folder or len(folder) > PATH_LIMIT or '\\' in folder or '\0' in folder:
        raise missing
    parts = folder.split('/')
    if len(parts) < 2 or parts[0] != 'projects' or {'', '.', '..'} & set(parts):
        raise missing
    refused = _invalid('The notes report folder is not a registered project')
    try:
        root = runtime.paths.project_root('/'.join(parts[1:]))  # refuses unsafe and symlinked folders
    except (ValueError, OSError) as error:
        raise refused from error
    rows = uow.connection.execute('SELECT * FROM projects WHERE workspace=?', (str(root),)).fetchall()
    if len(rows) != 1 or project_root(runtime.paths, rows[0]) != root:
        raise refused
    return rows[0], root


def _inside_notes(root, path):
    parts = path.split('/')
    if (len(path) > PATH_LIMIT or '\0' in path or '\\' in path or len(parts) < 2 or parts[0] != 'notes'
            or {'', '.', '..'} & set(parts)):
        return False
    try:
        return root / 'notes' in (root / path).resolve().parents
    except (OSError, RuntimeError, ValueError):
        return False


def _unregistered(project, root, paths, uow):
    """(sorted unregistered note files, dropped paths with their reason)."""
    if not isinstance(paths, list) or not 0 < len(paths) <= MAX_PATHS:
        raise _invalid(f"A notes report carries 1 to {MAX_PATHS} paths")
    notes = root / 'notes'
    try:
        if notes.resolve() != notes:
            raise _invalid('The project notes folder cannot be a symlink')
    except (OSError, RuntimeError, ValueError) as error:
        raise _invalid('The project notes folder is unavailable') from error
    kept, dropped = set(), []
    for path in paths:
        if not isinstance(path, str) or not path.strip():
            raise _invalid("A notes report path is blank")
        if not _inside_notes(root, path):
            dropped.append({"path": path, "reason": "not a notes path"})
        elif uow.connection.execute(
                f"SELECT 1 FROM documents WHERE project_id=? AND path=? "
                f"AND kind IN ({','.join('?' * len(NOTE_KINDS))}) LIMIT 1",
                (project['id'], path, *NOTE_KINDS)).fetchone() is not None:
            dropped.append({"path": path, "reason": "registered"})
        else:
            kept.add(path)
    return sorted(kept), dropped


def report(runtime, context, session_id, project_folder, paths, *, now=None):
    """{"raised": bool, ...}; at most one flare per agent, project and hour."""
    if runtime.paths is None:
        raise DomainError("invalid_configuration", "The notes report requires the instance paths")
    if not isinstance(session_id, str) or not 0 < len(session_id) <= 128 or "\0" in session_id:
        raise _invalid("A notes report requires its session id")
    from qorqut.experience.flares import Flares, HOOK_NOTE
    moment = now or datetime.now(timezone.utc)
    since = timestamp(lambda: moment - FLARE_INTERVAL)  # the text format of `raised_at`
    # one writer transaction for check and flare, so concurrent reports cannot both pass the limit
    with runtime.database.transaction(operation='notes_hook.report') as uow:
        project, root = _project(runtime, uow, project_folder)
        kept, dropped = _unregistered(project, root, paths, uow)
        if not kept:
            return {"raised": False, "dropped": dropped}
        prefix = HOOK_NOTE + ': '
        recent = uow.connection.execute(
            "SELECT f.id FROM flares f JOIN flare_items i ON i.flare_id=f.id "
            "WHERE f.agent_id=? AND i.kind='project' AND i.item_id=? AND f.raised_at>? "
            "AND substr(f.note,1,?)=? ORDER BY f.raised_at DESC LIMIT 1",
            (context.principal_id, project["id"], since, len(prefix), prefix)).fetchone()
        if recent is not None:
            return {"raised": False, "reason": "rate_limited", "flare_id": recent[0], "dropped": dropped}
        flare = Flares(runtime.experience).raise_for_hook(context, project, kept, session_id, uow)
        return {"raised": True, "flare": flare, "dropped": dropped}
