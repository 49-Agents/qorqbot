"""Read-only folder listings and file-name search for the owner, bounded in entries and time.

A folder without an active accessible project gets no badge rather than zero counts.
"""
from __future__ import annotations

import base64
from collections import deque
import heapq
import json
import re
import stat
import time

from qorqut_operations.contracts import DomainError
from qorqut_operations.projects.hierarchy import SUBPROJECTS, folder_of
from qorqut_operations.signoffs import ABSENT
from qorqut_operations.tasks.schema import CLOSED_STATES
from qorqut_system import private_files

from . import files
from .paths import normalize_path
from .service import positive

PAGE_SIZE = 100
MAX_ENTRIES = 50_000
SEARCH_LETTERS = (2, 200)
SEARCH_RESULTS = 100
SEARCH_KEPT = 2_000  # matches held for ranking
SEARCH_ENTRIES = 200_000  # names looked at
SEARCH_SECONDS = 3.0
SYSTEM_ANYWHERE = frozenset({"CLAUDE.md", "AGENTS.md"})
SYSTEM_IN_PROJECT = frozenset({"agents", "browser", "context", "tables"})
OWNER_FOLDERS = frozenset({"projects", "notes"})
PROJECT_FOLDER = re.compile(rf"projects/[^/]+(?:/{re.escape(SUBPROJECTS)}/[^/]+)*")
_PROJECT_ROWS = "SELECT id,slug,name,config_json,folder FROM projects WHERE archived_at IS NULL"


def _refused(message):
    return DomainError("validation_error", message)


def _fields(items, allowed, kind):
    values = {}
    for key, value in items:
        if key not in allowed or key in values:
            raise _refused(f"Unknown or duplicate {kind} query field")
        values[key] = value
    return values


def _hidden(values):
    if values.get("hidden", "0") not in ("0", "1"):
        raise _refused("hidden must be 0 or 1")
    return values.get("hidden") == "1"


def query(items, roots):
    """(path, limit, hidden, sort key to continue after or None)."""
    values = _fields(items, ("path", "limit", "cursor", "hidden"), "directory")
    path = normalize_path(values.get("path", ""), roots, directory=True)
    raw_limit = values.get("limit", str(PAGE_SIZE))
    if len(raw_limit) > 3:
        raise _refused("limit must be between 1 and 100")
    limit = positive(raw_limit, "limit", maximum=PAGE_SIZE)
    hidden, after = _hidden(values), None
    if "cursor" in values:
        try:
            token = values["cursor"]
            if not 1 <= len(token) <= 12000:
                raise ValueError
            binding, after = json.loads(base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_",
                                                         validate=True))
            if (binding != [path, hidden] or not isinstance(after, list) or len(after) != 3
                    or type(after[0]) is not int or after[0] not in (0, 1)
                    or not all(isinstance(part, str) for part in after[1:])):
                raise ValueError
            after = tuple(after)
        except (ValueError, TypeError) as exc:
            raise _refused("Cursor does not match this folder or visibility") from exc
    return path, limit, hidden, after


def order(entry):
    return int(entry["kind"] != "directory"), entry["name"].casefold(), entry["name"]


def _entry(name, path, kind, info):
    return {"name": name, "path": path, "kind": kind, "size": info.st_size if kind == "file" else None,
            "modified_at": files.iso(info.st_mtime)}


def _shown(relative):
    normalize_path(relative, ())
    relative.encode("utf-8")


def listing(root, path, limit, hidden, after):
    total = skipped = 0

    def entries(folder):
        nonlocal total, skipped
        with private_files.scan_folder(folder) as children:
            for scanned, child in enumerate(children, 1):
                if scanned > MAX_ENTRIES:
                    raise DomainError("directory_too_large",
                                      "This folder has too many entries to browse (limit: 50,000)")
                if not hidden and child.name.startswith("."):
                    continue
                relative = f"{path}/{child.name}" if path else child.name
                try:
                    _shown(relative)
                except (DomainError, UnicodeError):
                    skipped += 1
                    continue
                try:
                    info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                mode = info.st_mode
                kind = ("directory" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode)
                        else "symlink" if stat.S_ISLNK(mode) else "special")
                entry = _entry(child.name, relative, kind, info)
                total += 1
                if after is None or order(entry) > after:
                    yield entry

    try:
        with files.open_directory(root, path) as folder:
            page = heapq.nsmallest(limit + 1, entries(folder), key=order)
    except PermissionError:
        raise files.unreadable() from None
    cursor = None
    if len(page) > limit:
        page = page[:limit]
        token = json.dumps([[path, hidden], order(page[-1])]).encode()
        cursor = base64.urlsafe_b64encode(token).decode().rstrip("=")
    return {"path": path, "entries": page, "total": total, "next_cursor": cursor, "skipped": skipped}


def project_metadata(runtime, scope, folders):
    """Badges by project folder below ``projects`` (``<slug>[/subprojects/<slug>]``)."""
    if not folders:
        return {}
    with runtime.database.read() as uow:
        signoffs, execute = runtime.signoffs, uow.connection.execute
        context = signoffs._context(scope(None), uow)
        projects = [row for row in execute(_PROJECT_ROWS)
                    if row["id"] in context.allowed_project_ids and folder_of(row) in folders]
        if not projects:
            return {}
        ids = [row["id"] for row in projects]
        marks = ",".join("?" for _ in ids)
        closed_marks = ",".join("?" for _ in CLOSED_STATES)
        tasks = {row["project_id"]: row["n"] for row in execute(
            f"SELECT project_id,COUNT(*) n FROM tasks WHERE project_id IN ({marks}) AND archived=0 "
            f"AND status NOT IN ({closed_marks}) "
            "AND COALESCE(json_extract(fields_json,'$.\"$task\".task_type'),'task')='task' GROUP BY project_id",
            [*ids, *CLOSED_STATES])}
        clause, params = signoffs._visibility(context, uow)
        if signoffs.ports.management is not ABSENT:
            clause += " AND NOT (" + signoffs.ports.management.managed_input_sql + ")"
        pending = {row["review_project_id"]: row["n"] for row in execute(
            f"SELECT s.review_project_id,COUNT(*) n FROM signoffs s WHERE {clause} "
            f"AND s.review_project_id IN ({marks}) AND s.state='pending' "
            "AND s.superseded_by_id IS NULL GROUP BY s.review_project_id", [*params, *ids])}
        children = {row["parent_id"]: row["n"] for row in execute(
            f"SELECT parent_id,COUNT(*) n FROM projects WHERE parent_id IN ({marks}) AND archived_at IS NULL "
            "GROUP BY parent_id", ids)}
        result = {}
        for row in projects:
            config = json.loads(row["config_json"])
            description = config.get("one_liner", config.get("description", ""))
            result[folder_of(row)] = {
                "id": row["id"], "name": row["name"],
                "description": description if isinstance(description, str) else "",
                "open_tasks": tasks.get(row["id"], 0), "signoffs": pending.get(row["id"], 0),
                "subprojects": children.get(row["id"], 0)}
    return result


def project_folder_of(path):
    parts = path.split("/")
    if len(parts) < 2 or parts[0] != "projects":
        return None
    depth = 2
    while len(parts) >= depth + 2 and parts[depth] == SUBPROJECTS:
        depth += 2
    return "/".join(parts[1:depth])


def directory(viewer, items):
    result = listing(viewer.root, *query(items, viewer.roots))
    path = result["path"]
    own = project_folder_of(path)
    parent, _, last = path.rpartition("/")
    # ``projects`` and a project's ``subprojects`` folder list project folders, which get badges too.
    lists_projects = path == "projects" or (last == SUBPROJECTS and parent.count("/") >= 1
                                            and project_folder_of(parent) == parent.partition("/")[2])
    prefix = (path + "/").removeprefix("projects/")
    rows = [row for row in result["entries"] if row["kind"] == "directory"] if lists_projects else []
    folders = {prefix + row["name"] for row in rows} | ({own} if own else set())
    projects = project_metadata(viewer.runtime, viewer.scope, folders)
    result["project"] = projects.get(own)
    for row in rows:
        row["project"] = projects.get(prefix + row["name"])
    return result


def system_entry(parent, name, is_folder):
    if name.startswith("."):
        return True
    if not parent:
        return not (is_folder and name in OWNER_FOLDERS)
    return name in SYSTEM_ANYWHERE or bool(name in SYSTEM_IN_PROJECT and PROJECT_FOLDER.fullmatch(parent))


def search_query(items):
    values = _fields(items, ("q", "hidden"), "search")
    text = values.get("q", "").strip()
    if not SEARCH_LETTERS[0] <= len(text) <= SEARCH_LETTERS[1]:
        raise _refused("Search needs 2 to 200 letters")
    return text, _hidden(values)


def find(root, text, hidden, names=None):
    """Entries whose name (path, if ``text`` has a slash) holds every word; shallow folders are walked first.

    ``names`` maps a project folder's path to the project's name, which counts as part of the folder's.
    """
    names, wanted, by_path = names or {}, text.casefold().split(), "/" in text
    found, folders, scanned, truncated = [], deque([""]), 0, False
    deadline = time.monotonic() + SEARCH_SECONDS
    while folders and not truncated:
        parent = folders.popleft()
        try:
            with files.open_directory(root, parent) as folder, private_files.scan_folder(folder) as children:
                for child in children:
                    scanned += 1
                    if scanned > SEARCH_ENTRIES or len(found) >= SEARCH_KEPT or time.monotonic() > deadline:
                        truncated = True
                        break
                    relative = f"{parent}/{child.name}" if parent else child.name
                    try:
                        info = child.stat(follow_symlinks=False)
                        is_folder = stat.S_ISDIR(info.st_mode)
                        if (not is_folder and not stat.S_ISREG(info.st_mode)
                                or not hidden and system_entry(parent, child.name, is_folder)):
                            continue
                        _shown(relative)
                    except (DomainError, UnicodeError, OSError):
                        continue
                    if is_folder:
                        folders.append(relative)
                    searched = (relative if by_path else f"{child.name} {names.get(relative, '')}").casefold()
                    if all(word in searched for word in wanted):
                        found.append(_entry(child.name, relative, "directory" if is_folder else "file", info))
        except (DomainError, OSError):
            continue
    found.sort(key=lambda entry: (not entry["name"].casefold().startswith(wanted[0]), entry["path"].count("/"),
                                  order(entry)))
    return {"query": text, "entries": found[:SEARCH_RESULTS], "truncated": truncated or len(found) > SEARCH_RESULTS}


def search(viewer, items):
    text, hidden = search_query(items)
    with viewer.runtime.database.read() as uow:
        allowed = viewer.runtime.signoffs._context(viewer.scope(None), uow).allowed_project_ids
        names = {"projects/" + folder_of(row): row["name"] for row in uow.connection.execute(_PROJECT_ROWS)
                 if row["id"] in allowed}
    result = find(viewer.root, text, hidden, names)
    matched = [entry for entry in result["entries"]
               if entry["kind"] == "directory" and PROJECT_FOLDER.fullmatch(entry["path"])]
    projects = project_metadata(viewer.runtime, viewer.scope,
                                {entry["path"].removeprefix("projects/") for entry in matched})
    for entry in matched:
        entry["project"] = projects.get(entry["path"].removeprefix("projects/"))
    return result
