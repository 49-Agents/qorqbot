"""Owner-only, read-only folder listings and file search beneath the file viewer's operations root.

A listing reads one directory per request; a search walks the folders by name, within a fixed
number of entries and seconds. Both are bounded in response and memory, never follow a symlink
and open every folder from the root. Project badges use the same owner visibility as Signoffs.
Folders without an active accessible project have unknown counts, never zero.
"""
from __future__ import annotations

import base64
import heapq
import json
import re
import stat
import time
from collections import deque

from qorqut_system import private_files
from qorqut_operations.contracts import DomainError
from qorqut_operations.projects.hierarchy import SUBPROJECTS, folder_of
from qorqut_operations.signoffs import ABSENT
from qorqut_operations.tasks.schema import CLOSED_STATES

from . import files
from .paths import normalize_path
from .service import positive

PAGE_SIZE = 100
MAX_ENTRIES = 50_000
SEARCH_LETTERS = (2, 200)
SEARCH_RESULTS = 100
SEARCH_KEPT = 2_000          # matches held for ranking
SEARCH_ENTRIES = 200_000     # names looked at
SEARCH_SECONDS = 3.0
# What the Files tab calls system files (``agentFilesIsSystem`` in dashboard/js/agent-files.js): shown and searched only on request.
SYSTEM_ANYWHERE = frozenset({"CLAUDE.md", "AGENTS.md"})
SYSTEM_IN_PROJECT = frozenset({"agents", "browser", "context", "tables"})
OWNER_FOLDERS = frozenset({"projects", "notes"})
PROJECT_FOLDER = re.compile(rf"projects/[^/]+(?:/{re.escape(SUBPROJECTS)}/[^/]+)*")


def query(items, roots):
    values = {}
    for key, value in items:
        if key not in {"path", "limit", "cursor", "hidden"} or key in values:
            raise DomainError("validation_error", "Unknown or duplicate directory query field")
        values[key] = value
    path = normalize_path(values.get("path", ""), roots, directory=True)
    raw_limit = values.get("limit", str(PAGE_SIZE))
    if len(raw_limit) > 3:
        raise DomainError("validation_error", "limit must be between 1 and 100")
    limit = positive(raw_limit, "limit", maximum=PAGE_SIZE)
    if values.get("hidden", "0") not in {"0", "1"}:
        raise DomainError("validation_error", "hidden must be 0 or 1")
    hidden, after = values.get("hidden") == "1", None
    if "cursor" in values:
        try:
            token = values["cursor"]
            if not 1 <= len(token) <= 12000:
                raise ValueError
            binding, after = json.loads(base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True))
            if binding != [path, hidden] or not isinstance(after, list) or len(after) != 3:
                raise ValueError
            if type(after[0]) is not int or after[0] not in (0, 1) or not all(isinstance(x, str) for x in after[1:]):
                raise ValueError
            after = tuple(after)
        except (ValueError, TypeError, UnicodeError) as exc:
            raise DomainError("validation_error", "Cursor does not match this folder or visibility") from exc
    return path, limit, hidden, after


def order(entry):
    return (0 if entry["kind"] == "directory" else 1, entry["name"].casefold(), entry["name"])


def listing(root, path, limit, hidden, after):
    total = skipped = scanned = 0

    def entries(folder):
        nonlocal total, skipped, scanned
        with private_files.scan_folder(folder) as children:
            for child in children:
                scanned += 1
                if scanned > MAX_ENTRIES:
                    raise DomainError("directory_too_large", "This folder has too many entries to browse (limit: 50,000)")
                if not hidden and child.name.startswith("."):
                    continue
                relative = path + "/" + child.name if path else child.name
                try:
                    normalize_path(relative, ())
                    # Surrogate-escaped POSIX names cannot be represented in JSON.
                    relative.encode("utf-8")
                except (DomainError, UnicodeError):
                    skipped += 1
                    continue
                try:
                    info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue  # A concurrent rename/deletion; refresh reads the new directory.
                mode = info.st_mode
                kind = ("directory" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode)
                        else "symlink" if stat.S_ISLNK(mode) else "special")
                entry = {"name": child.name, "path": relative, "kind": kind,
                         "size": info.st_size if kind == "file" else None, "modified_at": files.iso(info.st_mtime)}
                total += 1
                if after is None or order(entry) > after:
                    yield entry

    try:
        with files.open_directory(root, path) as descriptor:
            page = heapq.nsmallest(limit + 1, entries(descriptor), key=order)
    except PermissionError:
        raise files.unreadable() from None
    next_cursor = None
    if len(page) > limit:
        page = page[:limit]
        next_cursor = base64.urlsafe_b64encode(json.dumps([[path, hidden], order(page[-1])]).encode()).decode().rstrip("=")
    return {"path": path, "entries": page, "total": total, "next_cursor": next_cursor, "skipped": skipped}


def project_metadata(runtime, scope, folders):
    """Badges keyed by project folder (below ``projects``: a slug, or ``<parent folder>/subprojects/<slug>``)."""
    if not folders:
        return {}
    result = {}
    with runtime.database.read() as uow:
        signoffs = runtime.signoffs
        context = signoffs._context(scope(None), uow)
        allowed = context.allowed_project_ids
        projects = [row for row in uow.connection.execute(
            "SELECT id,slug,name,config_json,folder FROM projects WHERE archived_at IS NULL")
            if row["id"] in allowed and folder_of(row) in folders]
        if not projects:
            return result
        ids = [row["id"] for row in projects]
        marks = ",".join("?" for _ in ids)
        closed_marks = ",".join("?" for _ in CLOSED_STATES)
        tasks = {row["project_id"]: row["n"] for row in uow.connection.execute(
            f"SELECT project_id,COUNT(*) n FROM tasks WHERE project_id IN ({marks}) AND archived=0 "
            f"AND status NOT IN ({closed_marks}) "
            "AND COALESCE(json_extract(fields_json,'$.\"$task\".task_type'),'task')='task' GROUP BY project_id",
            [*ids, *CLOSED_STATES])}
        clause, params = signoffs._visibility(context, uow)
        if signoffs.ports.management is not ABSENT:
            clause += " AND NOT (" + signoffs.ports.management.managed_input_sql + ")"
        pending = {row["review_project_id"]: row["n"] for row in uow.connection.execute(
            f"SELECT s.review_project_id,COUNT(*) n FROM signoffs s WHERE {clause} "
            f"AND s.review_project_id IN ({marks}) AND s.state='pending' "
            "AND s.superseded_by_id IS NULL GROUP BY s.review_project_id", [*params, *ids])}
        children = {row["parent_id"]: row["n"] for row in uow.connection.execute(
            f"SELECT parent_id,COUNT(*) n FROM projects WHERE parent_id IN ({marks}) AND archived_at IS NULL GROUP BY parent_id",
            ids)}
        for row in projects:
            config = json.loads(row["config_json"])
            description = config.get("one_liner", config.get("description", ""))
            result[folder_of(row)] = {"id": row["id"], "name": row["name"],
                "description": description if isinstance(description, str) else "",
                "open_tasks": tasks.get(row["id"], 0), "signoffs": pending.get(row["id"], 0),
                # Its active direct subprojects; other folders inside a project are not subprojects.
                "subprojects": children.get(row["id"], 0)}
    return result


def project_folder_of(path):
    """The deepest project folder (below ``projects``) a path is in, or ``None``: ``projects/a/...`` is in ``a`` and
    ``projects/a/subprojects/b/...`` in ``a/subprojects/b``."""
    parts = path.split("/")
    if len(parts) < 2 or parts[0] != "projects":
        return None
    depth = 2
    while len(parts) >= depth + 2 and parts[depth] == SUBPROJECTS:
        depth += 2
    return "/".join(parts[1:depth])


def directory(viewer, items):
    result = listing(viewer.root, *query(items, viewer.roots))
    path, entries = result["path"], result["entries"]
    project_folder = project_folder_of(path)
    folders = {project_folder} if project_folder else set()
    # The projects folder and a project's subprojects folder list project folders; each gets its badge.
    parts = path.split("/")
    listing_parent = (path + "/")[len("projects/"):] if path == "projects" or (
        len(parts) >= 3 and parts[-1] == SUBPROJECTS and project_folder_of("/".join(parts[:-1])) == "/".join(parts[1:-1])) else None
    if listing_parent is not None:
        folders.update(listing_parent + row["name"] for row in entries if row["kind"] == "directory")
    projects = project_metadata(viewer.runtime, viewer.scope, folders)
    result["project"] = projects.get(project_folder)
    if listing_parent is not None:
        for row in entries:
            if row["kind"] == "directory":
                row["project"] = projects.get(listing_parent + row["name"])
    return result


def system_entry(parent, name, is_folder):
    """Whether an entry of the folder ``parent`` is a system file or folder, by its name and place."""
    if name.startswith("."):
        return True
    if not parent:
        return not (is_folder and name in OWNER_FOLDERS)
    return name in SYSTEM_ANYWHERE or bool(name in SYSTEM_IN_PROJECT and PROJECT_FOLDER.fullmatch(parent))


def search_query(items):
    values = {}
    for key, value in items:
        if key not in {"q", "hidden"} or key in values:
            raise DomainError("validation_error", "Unknown or duplicate search query field")
        values[key] = value
    text = values.get("q", "").strip()
    if not SEARCH_LETTERS[0] <= len(text) <= SEARCH_LETTERS[1]:
        raise DomainError("validation_error", "Search needs 2 to 200 letters")
    if values.get("hidden", "0") not in {"0", "1"}:
        raise DomainError("validation_error", "hidden must be 0 or 1")
    return text, values.get("hidden") == "1"


def find(root, text, hidden, names=None):
    """Files and folders whose name holds every word of ``text`` (their path, when ``text`` has a slash), shallow folders first.

    ``names`` gives a project folder's own name (path to name), which counts as part of the folder's. ``truncated`` says that
    the walk stopped at a limit or that more matched than are returned."""
    names, wanted, by_path = names or {}, text.casefold().split(), "/" in text
    found, folders, scanned, deadline, truncated = [], deque([""]), 0, time.monotonic() + SEARCH_SECONDS, False
    while folders and not truncated:
        parent = folders.popleft()
        try:
            with files.open_directory(root, parent) as descriptor, private_files.scan_folder(descriptor) as children:
                for child in children:
                    scanned += 1
                    if scanned > SEARCH_ENTRIES or len(found) >= SEARCH_KEPT or time.monotonic() > deadline:
                        truncated = True
                        break
                    relative = f"{parent}/{child.name}" if parent else child.name
                    try:
                        info = child.stat(follow_symlinks=False)
                        is_folder = stat.S_ISDIR(info.st_mode)
                        if not is_folder and not stat.S_ISREG(info.st_mode):
                            continue
                        if not hidden and system_entry(parent, child.name, is_folder):
                            continue
                        normalize_path(relative, ())
                        relative.encode("utf-8")
                    except (DomainError, UnicodeError, OSError):
                        continue      # a name the viewer cannot show, or an entry that has just gone
                    if is_folder:
                        folders.append(relative)
                    searched = (relative if by_path else f"{child.name} {names.get(relative, '')}").casefold()
                    if all(word in searched for word in wanted):
                        found.append({"name": child.name, "path": relative, "kind": "directory" if is_folder else "file",
                                      "size": None if is_folder else info.st_size, "modified_at": files.iso(info.st_mtime)})
        except (DomainError, OSError):
            continue      # a folder that has gone, became a link or cannot be read holds nothing to show
    first = wanted[0]
    found.sort(key=lambda entry: (not entry["name"].casefold().startswith(first), entry["path"].count("/"), order(entry)))
    return {"query": text, "entries": found[:SEARCH_RESULTS], "truncated": truncated or len(found) > SEARCH_RESULTS}


def search(viewer, items):
    text, hidden = search_query(items)
    with viewer.runtime.database.read() as uow:
        allowed = viewer.runtime.signoffs._context(viewer.scope(None), uow).allowed_project_ids
        names = {"projects/" + folder_of(row): row["name"] for row in uow.connection.execute(
            "SELECT id,slug,name,config_json,folder FROM projects WHERE archived_at IS NULL") if row["id"] in allowed}
    result = find(viewer.root, text, hidden, names)
    folders = {entry["path"][len("projects/"):] for entry in result["entries"]
               if entry["kind"] == "directory" and PROJECT_FOLDER.fullmatch(entry["path"])}
    projects = project_metadata(viewer.runtime, viewer.scope, folders)
    for entry in result["entries"]:
        if entry["kind"] == "directory" and PROJECT_FOLDER.fullmatch(entry["path"]):
            entry["project"] = projects.get(entry["path"][len("projects/"):])
    return result
