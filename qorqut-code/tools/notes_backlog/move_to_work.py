#!/usr/bin/env python3
"""Preview or apply an owner-approved move from project notes/ to work/.

Planning reads the instance only and writes the named plan file. Apply uses the
plan's hashes, rechecks the read-only document registry under the service's
recovery lock, and records each completed move in the instance redirect map.
"""
import argparse
import getpass
import hashlib
import itertools
import json
import os
import re
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(_REPO / p) for p in ("qorqut-code/qorqut-operations", "qorqut-system/src")]

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage import moved_files, safe_io
from qorqut_operations.storage.admission import InstallationRecoveryLock
from qorqut_system import private_files

# Links and records written by an installation that has since moved may still spell its former folder. Set it to that folder.
LEGACY_ROOT = "/srv/qorqut-legacy/operations"
# Tables whose text columns are searched for moved paths, each with its row filter.
TABLES = {"tasks": None, "thread_messages": "item_type='task'", "timeline_entries": None,
          "signoffs": None, "signoff_notes": None, "agent_messages": None, "documents": None}
SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
HASH = re.compile(r"[0-9a-f]{64}\Z")
_REFUSALS = (OSError, DomainError, ValueError)


def connection(root):
    if Path("/dev/shm").is_dir():
        os.environ["SQLITE_TMPDIR"] = "/dev/shm"
    db = sqlite3.connect((root / ".runtime" / "operations.sqlite3").as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def project_folder(row):
    folder = row["folder"] or row["slug"]
    parts = folder.split("/")
    if len(parts) % 2 == 0 or set(parts[1::2]) - {"subprojects"} or not all(map(SEGMENT.fullmatch, parts[::2])):
        raise ValueError("invalid registered project folder")
    return "projects/" + folder


def projects(db):
    rows = db.execute("SELECT id, slug, folder, archived_at FROM projects")
    return {row["id"]: {"base": project_folder(row), "active": row["archived_at"] is None} for row in rows}


def registry(db, known):
    """Operations-relative paths of all documents, archived ones and those of archived projects included."""
    paths = set()
    for row in db.execute("SELECT project_id, path FROM documents"):
        path = row["path"]
        if not isinstance(path, str) or "\\" in path or {"", ".", ".."} & set(path.split("/")):
            raise ValueError("invalid registered document path")
        if row["project_id"] is not None:
            if row["project_id"] not in known:
                raise ValueError("document names an unknown project")
            path = known[row["project_id"]]["base"] + "/" + path
        paths.add(path)
    return paths


def owner_of(relative, known):
    """(project id, path below its notes/) for an entry of an active project's notes, else None."""
    for project_id, project in known.items():
        prefix = project["base"] + "/notes/"
        if project["active"] and relative.startswith(prefix) and relative != prefix:
            return project_id, relative[len(prefix):]
    return None


def _work_path(known, owner):
    return known[owner[0]]["base"] + "/work/" + owner[1]


def hash_file(path):
    return safe_io.file_hash(path)


def _digest(link):
    return hashlib.sha256(os.fsencode(link)).hexdigest()


def inspect_entry(root, relative):
    """Kind and sha256 (of a symlink: of its target text) of an entry, None if missing; follows no link."""
    try:
        with safe_io.parent(root / relative) as (parent, name):
            mode = private_files.stat_entry(parent, name).st_mode
            if stat.S_ISLNK(mode):
                link = private_files.read_link(parent, name)
                return {"kind": "symlink", "sha256": _digest(link), "link": link}
            if not stat.S_ISREG(mode):
                raise ValueError("source or destination is not a regular file or symlink")
            with safe_io._file(parent, name) as stream:
                return {"kind": "file", "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}
    except FileNotFoundError:
        return None


def link_target(instance, link, known):
    """(notes path, work path, rewritten link) of an absolute link; the rewrite keeps its spelling of the root."""
    for prefix in (LEGACY_ROOT, str(instance / "operations")):
        if link.startswith(prefix + "/"):
            relative = link[len(prefix) + 1:]
            moved_files._path(relative)
            owner = owner_of(relative, known)
            if owner is None:
                break
            target = _work_path(known, owner)
            return relative, target, f"{prefix}/{target}"
    raise ValueError("symlink target is outside an active project's own notes tree")


def target_members(root, relative):
    with safe_io.parent(root / relative) as (parent, name):
        mode = private_files.stat_entry(parent, name).st_mode
    if stat.S_ISREG(mode):
        return {relative}
    if not stat.S_ISDIR(mode):
        raise ValueError("symlink target is not an ordinary file or directory")
    leaves = set()
    with safe_io.directory(root / relative):
        for directory, folders, names in os.walk(root / relative, followlinks=False):
            if any((Path(directory) / name).is_symlink() for name in folders + names):
                raise ValueError("symlink target tree contains another symlink")
            leaves.update((Path(directory) / name).relative_to(root).as_posix() for name in names)
    if not leaves:
        raise ValueError("symlink target directory has no files to move")
    return leaves


def _matches(stream, pattern, overlap):
    pending = b""
    while chunk := stream.read(256 * 1024):
        data = pending + chunk
        # A match starting in the last `overlap` bytes may be cut off: it is left to the next round.
        limit = max(0, len(data) - overlap)
        yield from itertools.takewhile(lambda match: match.start() < limit, pattern.finditer(data))
        pending = data[limit:]
    yield from pattern.finditer(pending)


def references(db, root, known, moves):
    """({source: {table: mentions}}, scan errors) over the TABLES text and the registered documents' files."""
    counts = {item["from"]: {} for item in moves}
    if not moves:
        return counts, []
    forms = {source.encode(): source for source in counts}
    # Longest first; matching only from "projects/" on counts absolute and relative mentions once each.
    pattern = re.compile(b"projects/(?:" + b"|".join(
        re.escape(form.removeprefix(b"projects/")) for form in sorted(forms, key=len, reverse=True)) + b")")

    def tally(table, matches):
        for match in matches:
            found = counts[forms[match.group()]]
            found[table] = found.get(table, 0) + 1

    existing = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, where in TABLES.items():
        if table not in existing:
            continue
        columns = ['"' + row["name"].replace('"', '""') + '"' for row in db.execute(f'PRAGMA table_info("{table}")')
                   if "TEXT" in (row["type"] or "").upper()]
        if not columns:
            continue
        query = f'SELECT {", ".join(columns)} FROM "{table}"' + (f" WHERE {where}" if where else "")
        for row in db.execute(query):
            for value in row:
                if isinstance(value, str):
                    tally(table, pattern.finditer(value.encode()))
    errors, overlap = [], max(map(len, forms)) - 1
    for row in db.execute("SELECT project_id, path FROM documents"):
        project = known.get(row["project_id"])
        relative = (project["base"] + "/" if project else "") + row["path"]
        try:
            with safe_io.parent(root / relative) as (parent, name), safe_io._file(parent, name) as stream:
                tally("documents_files", _matches(stream, pattern, overlap))
        except (OSError, DomainError) as exc:
            errors.append({"path": relative, "error": str(exc)})
    return counts, errors


def _candidates(root, known, md_list, all_non_md):
    found = set()
    if md_list:
        for line in md_list.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            path = Path(line)
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError("each md-list entry must be an absolute path without traversal")
            if not path.is_relative_to(root):
                raise ValueError("an md-list entry is outside this operations root")
            relative = path.relative_to(root).as_posix()
            if not relative.lower().endswith(".md") or owner_of(relative, known) is None:
                raise ValueError("an md-list entry is not an active project's own notes .md file")
            found.add(relative)
    for project in known.values() if all_non_md else ():
        if not project["active"]:
            continue
        notes = root / project["base"] / "notes"
        if notes.is_symlink():
            raise ValueError("a project notes folder is a symbolic link")
        for directory, folders, names in os.walk(notes, followlinks=False):
            # A linked folder is moved as a link; the walk does not enter it.
            links = [name for name in folders if (Path(directory) / name).is_symlink()]
            found.update((Path(directory) / name).relative_to(root).as_posix()
                         for name in links + names if not name.lower().endswith(".md"))
    return found


def _describe(instance, known, registered, item):
    root = instance / "operations"
    if item["from"] in registered:
        raise ValueError("source is a registered document")
    current = inspect_entry(root, item["from"])
    if current is None:
        raise ValueError("source is missing")
    item.update(sha256=current["sha256"], kind=current["kind"])
    if current["kind"] == "symlink":
        original, moved, rewritten = link_target(instance, current["link"], known)
        item.update(link_target=current["link"], rewritten_target=rewritten, target_from=original, target_to=moved)
    destination = inspect_entry(root, item["to"])
    if destination is not None and (destination["kind"], destination.get("link", destination["sha256"])) != (
            current["kind"], item.get("rewritten_target", current["sha256"])):
        raise ValueError("destination has different bytes or link target")
    item["action"] = "move" if destination is None else "identical"


def make_plan(instance, md_list, all_non_md):
    root = instance / "operations"
    with closing(connection(root)) as db:
        known = projects(db)
        registered = registry(db, known)
        moves, conflicts = [], []
        for source in sorted(_candidates(root, known, md_list, all_non_md)):
            owner = owner_of(source, known)
            item = {"from": source, "to": _work_path(known, owner), "project_id": owner[0]}
            try:
                _describe(instance, known, registered, item)
                moves.append(item)
            except _REFUSALS as exc:
                conflicts.append({**item, "reason": str(exc)})
        sources = {item["from"] for item in moves}
        for item in [item for item in moves if item["kind"] == "symlink"]:
            try:
                members = target_members(root, item["target_from"])
                if not members <= sources:
                    raise ValueError("symlink target contains files not included in the move")
                item["target_members"] = sorted(members)
            except _REFUSALS as exc:
                moves.remove(item)
                conflicts.append({**item, "reason": str(exc)})
        counts, errors = references(db, root, known, moves + conflicts)
    totals = {table: sum(found.get(table, 0) for found in counts.values()) for table in (*TABLES, "documents_files")}
    return {"schema_version": 1, "instance_root": str(instance), "moves": moves, "conflicts": conflicts,
            "references": {"per_path": counts, "per_table": totals, "scan_errors": errors}}


def validate_plan(instance, plan, known):
    if (not isinstance(plan, dict) or plan.get("schema_version") != 1 or plan.get("instance_root") != str(instance)
            or not all(isinstance(plan.get(key), list) for key in ("moves", "conflicts"))):
        raise ValueError("invalid plan or wrong instance")
    if plan["conflicts"]:
        raise ValueError("the plan contains conflicts; nothing was moved")
    if plan.get("references", {}).get("scan_errors"):
        raise ValueError("the reference scan was incomplete; nothing was moved")
    seen = set()
    for item in plan["moves"]:
        if not isinstance(item, dict):
            raise ValueError("invalid planned move")
        source, target, digest = item.get("from"), item.get("to"), item.get("sha256")
        moved_files._path(source)
        moved_files._path(target)
        owner = owner_of(source, known)
        if (source in seen or owner is None or owner[0] != item.get("project_id")
                or target != _work_path(known, owner) or not isinstance(digest, str) or not HASH.fullmatch(digest)
                or item.get("action") not in ("move", "identical") or item.get("kind") not in ("file", "symlink")):
            raise ValueError("invalid planned move")
        seen.add(source)
    for item in plan["moves"]:
        if item["kind"] != "symlink":
            continue
        link = item.get("link_target")
        if not isinstance(link, str) or _digest(link) != item["sha256"]:
            raise ValueError("invalid planned symlink")
        original, target, rewritten = link_target(instance, link, known)
        members = item.get("target_members")
        if (item.get("target_from") != original or item.get("target_to") != target
                or item.get("rewritten_target") != rewritten or not isinstance(members, list) or not members
                or not all(isinstance(member, str) and member in seen and (member + "/").startswith(original + "/")
                           for member in members)):
            raise ValueError("invalid planned symlink target")


def cleanup(root, source, notes):
    folder = (root / source).parent
    while folder != root / notes:
        try:
            with safe_io.parent(folder) as (parent, name):
                private_files.remove_folder(parent, name)
        except OSError:
            break
        folder = folder.parent


def _rename(source, target):
    """Raises FileExistsError instead of replacing `target`."""
    with safe_io.parent(source) as (old_parent, old_name), safe_io.parent(target, create=True) as (parent, name):
        private_files.rename_entry_exclusive(old_parent, old_name, name, target_folder=parent)
        private_files.sync_folder(parent)
        private_files.sync_folder(old_parent)


def _move_file(root, item):
    source, target, expected = root / item["from"], root / item["to"], item["sha256"]
    current, destination = hash_file(source), hash_file(target)
    if current is None:
        if destination != expected:
            raise ValueError("source is missing and destination does not match the plan")
        return "resumed"
    if current != expected:
        raise ValueError("source hash changed since planning")
    if destination is None:
        try:
            _rename(source, target)
            return "moved"
        except FileExistsError:
            # Another process created the destination after the check.
            if hash_file(target) != expected or hash_file(source) != expected:
                raise ValueError("destination appeared with different bytes") from None
    elif destination != expected:
        raise ValueError("destination now has different bytes")
    safe_io.unlink(source, expected_hash=expected)
    return "identical"


def _links_to(entry, link):
    return entry is not None and entry["kind"] == "symlink" and entry["link"] == link


def _move_symlink(root, item):
    source, target, rewritten = item["from"], item["to"], item["rewritten_target"]
    current, destination = inspect_entry(root, source), inspect_entry(root, target)
    if current is None:
        if not _links_to(destination, rewritten):
            raise ValueError("source is missing and destination does not match the plan")
        return "resumed"
    if not _links_to(current, item["link_target"]) or current["sha256"] != item["sha256"]:
        raise ValueError("source symlink changed since planning")
    outcome = "identical"
    if destination is None:
        try:
            with safe_io.parent(root / target, create=True) as (parent, name):
                private_files.make_link(rewritten, name, folder=parent)
                private_files.sync_folder(parent)
            outcome = "moved"
        except FileExistsError:
            destination = inspect_entry(root, target)
            if destination is None:
                raise ValueError("destination disappeared during the move") from None
    if destination is not None and not _links_to(destination, rewritten):
        raise ValueError("destination has a different file or symlink")
    with safe_io.parent(root / source) as (parent, name):
        if (not stat.S_ISLNK(private_files.stat_entry(parent, name).st_mode)
                or private_files.read_link(parent, name) != item["link_target"]):
            raise ValueError("source symlink changed during the move")
        private_files.remove_entry(parent, name)
        private_files.sync_folder(parent)
    return outcome


def apply_plan(instance, plan):
    if not private_files.is_mine(instance.stat()):
        raise ValueError("apply must run as the instance owner")
    root = instance / "operations"
    with closing(connection(root)) as db:
        validate_plan(instance, plan, projects(db))
    recovery = InstallationRecoveryLock(root / ".runtime" / "locks" / "recovery.lock")
    report = {"moved": [], "identical": [], "resumed": [], "conflicts": []}
    completed = set()
    # Files first: a symlink moves only after everything it points at.
    for item in sorted(plan["moves"], key=lambda item: item["kind"] == "symlink"):
        source = item["from"]
        try:
            with recovery.exclusive(timeout=30):
                # A fresh connection sees registrations committed before this lock was acquired.
                with closing(connection(root)) as db:
                    known = projects(db)
                    owner = owner_of(source, known)
                    if owner is None or owner[0] != item["project_id"]:
                        raise ValueError("project is no longer active at the planned location")
                    if source in registry(db, known):
                        raise ValueError("source is now a registered document")
                entry = {"from": source, "to": item["to"],
                         "moved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                         "by": getpass.getuser()}
                moved_files.check_append(root, [entry])
                if item["kind"] == "symlink":
                    if not set(item["target_members"]) <= completed:
                        raise ValueError("symlink target files have not all moved")
                    with safe_io.parent(root / item["target_to"]) as (parent, name):
                        mode = private_files.stat_entry(parent, name).st_mode
                        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                            raise ValueError("moved symlink target is unavailable")
                    outcome = _move_symlink(root, item)
                else:
                    outcome = _move_file(root, item)
                moved_files.append(root, [entry])
                cleanup(root, source, known[item["project_id"]]["base"] + "/notes")
                report[outcome].append(source)
                completed.add(source)
        except (*_REFUSALS, sqlite3.Error) as exc:
            report["conflicts"].append({"from": source, "reason": str(exc)})
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance-root", required=True, type=Path)
    parser.add_argument("--md-list", type=Path)
    parser.add_argument("--all-non-md", action="store_true")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", type=Path)
    mode.add_argument("--apply", type=Path)
    args = parser.parse_args(argv)
    if not args.instance_root.is_absolute() or ".." in args.instance_root.parts:
        parser.error("--instance-root must be an absolute path without traversal")
    if args.plan:
        if not args.md_list and not args.all_non_md:
            parser.error("--plan needs --md-list and/or --all-non-md")
        plan = make_plan(args.instance_root, args.md_list, args.all_non_md)
        args.plan.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = plan["references"]["scan_errors"]
        print(json.dumps({"moves": len(plan["moves"]), "conflicts": len(plan["conflicts"]),
                          "references": plan["references"]["per_table"], "reference_scan_errors": len(errors)}))
        return 1 if plan["conflicts"] or errors else 0
    if args.md_list or args.all_non_md:
        parser.error("--apply takes its candidates from the plan")
    report = apply_plan(args.instance_root, json.loads(args.apply.read_text(encoding="utf-8")))
    print(json.dumps(report))
    return 1 if report["conflicts"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (*_REFUSALS, sqlite3.Error) as exc:
        print(f"move_to_work: {exc}", file=sys.stderr)
        sys.exit(1)
