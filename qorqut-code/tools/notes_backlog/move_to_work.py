#!/usr/bin/env python3
"""Preview or apply an owner-approved move from project notes/ to work/.

Planning reads the instance only and writes the named plan file. Apply uses the
plan's hashes, rechecks the read-only document registry under the service's
recovery lock, and records each completed move in the instance redirect map.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import datetime, timezone

_REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(_REPO / p) for p in ("qorqut-code/qorqut-operations", "qorqut-system/src")]

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage import moved_files, safe_io
from qorqut_operations.storage.admission import InstallationRecoveryLock
from qorqut_system import private_files

# Links and records written by an installation that has since moved may still spell its former folder. Set it to that folder.
LEGACY_ROOT = "/srv/qorqut-legacy/operations"
TABLES = {"tasks": None, "thread_messages": "item_type='task'", "timeline_entries": None,
          "signoffs": None, "signoff_notes": None, "agent_messages": None, "documents": None}
SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
HASH = re.compile(r"[0-9a-f]{64}\Z")


def connection(root):
    if Path("/dev/shm").is_dir():
        os.environ["SQLITE_TMPDIR"] = "/dev/shm"
    db = sqlite3.connect((root / ".runtime" / "operations.sqlite3").as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def project_folder(row):
    folder = row["folder"] or row["slug"]
    parts = folder.split("/")
    if (len(parts) % 2 == 0 or any(part != "subprojects" for part in parts[1::2])
            or any(not SEGMENT.fullmatch(part) for part in parts[::2])):
        raise ValueError("invalid registered project folder")
    return "projects/" + folder


def projects(db):
    return {row["id"]: {"base": project_folder(row), "active": row["archived_at"] is None}
            for row in db.execute("SELECT id, slug, folder, archived_at FROM projects")}


def registry(db, known):
    """All registered paths, including archived documents and projects."""
    paths = set()
    for row in db.execute("SELECT project_id, path FROM documents"):
        path = row["path"]
        if not isinstance(path, str) or not path or PurePosixPath(path).is_absolute() or any(
                part in ("", ".", "..") for part in path.split("/")) or "\\" in path:
            raise ValueError("invalid registered document path")
        if row["project_id"] is None:
            paths.add(path)
        else:
            project = known.get(row["project_id"])
            if project is None:
                raise ValueError("document names an unknown project")
            paths.add(project["base"] + "/" + path)
    return paths


def owner_of(relative, known):
    for project_id, project in known.items():
        prefix = project["base"] + "/notes/"
        if project["active"] and relative.startswith(prefix) and relative != prefix:
            return project_id, relative[len(prefix):]
    return None


def hash_file(path):
    return safe_io.file_hash(path)


def inspect_entry(root, relative):
    """One ordinary file or symlink without following links anywhere on its path."""
    try:
        with safe_io.parent(root / relative) as (parent, name):
            info = private_files.stat_entry(parent, name)
            if stat.S_ISLNK(info.st_mode):
                link = private_files.read_link(parent, name)
                return {"kind": "symlink", "sha256": hashlib.sha256(os.fsencode(link)).hexdigest(), "link": link}
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("source or destination is not a regular file or symlink")
            with safe_io._file(parent, name) as stream:
                return {"kind": "file", "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}
    except FileNotFoundError:
        return None


def link_target(instance, link, known):
    """Map an absolute service- or instance-spelled notes target to work, preserving its spelling."""
    root = instance / "operations"
    for prefix in (LEGACY_ROOT, str(root)):
        if link.startswith(prefix + "/"):
            relative = link[len(prefix) + 1:]
            moved_files._path(relative)
            owner = owner_of(relative, known)
            if owner is None:
                break
            target = known[owner[0]]["base"] + "/work/" + owner[1]
            return relative, target, prefix + "/" + target
    raise ValueError("symlink target is outside an active project's own notes tree")


def target_members(root, relative):
    """The file or directory's leaves, refusing links in the target tree."""
    with safe_io.parent(root / relative) as (parent, name):
        info = private_files.stat_entry(parent, name)
    if stat.S_ISREG(info.st_mode):
        return {relative}
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("symlink target is not an ordinary file or directory")
    leaves = set()
    with safe_io.directory(root / relative):
        for directory, folders, names in os.walk(root / relative, followlinks=False):
            for name in folders + names:
                path = Path(directory) / name
                if path.is_symlink():
                    raise ValueError("symlink target tree contains another symlink")
            for name in names:
                leaves.add((Path(directory) / name).relative_to(root).as_posix())
    if not leaves:
        raise ValueError("symlink target directory has no files to move")
    return leaves


def _scan_text(data, pattern, forms, counts, table):
    for match in pattern.finditer(data):
        source = forms[match.group()]
        counts[source][table] = counts[source].get(table, 0) + 1


def references(db, root, known, moves):
    counts = {item["from"]: {} for item in moves}
    if not moves:
        return counts, []
    # Every requested form contains the same operations-relative projects/ path.
    # Matching it once counts absolute and relative mentions without double-counting.
    forms = {source.encode("utf-8"): source for source in counts}
    tails = [form[len(b"projects/"):] for form in sorted(forms, key=len, reverse=True)]
    pattern = re.compile(b"projects/(?:" + b"|".join(re.escape(tail) for tail in tails) + b")")
    overlap = max(map(len, forms)) - 1
    existing = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, where in TABLES.items():
        if table not in existing:
            continue
        columns = [row["name"] for row in db.execute(f'PRAGMA table_info("{table}")')
                   if "TEXT" in (row["type"] or "").upper()]
        if not columns:
            continue
        fields = ", ".join('"' + column.replace('"', '""') + '"' for column in columns)
        query = f'SELECT {fields} FROM "{table}"' + (" WHERE " + where if where else "")
        for row in db.execute(query):
            for value in row:
                if isinstance(value, str):
                    _scan_text(value.encode("utf-8"), pattern, forms, counts, table)
    errors = []
    for row in db.execute("SELECT project_id, path FROM documents"):
        project = known.get(row["project_id"])
        relative = (project["base"] + "/" if project else "") + row["path"]
        try:
            with safe_io.parent(root / relative) as (parent, name):
                with safe_io._file(parent, name) as stream:
                    pending = b""
                    while True:
                        chunk = stream.read(256 * 1024)
                        if not chunk:
                            _scan_text(pending, pattern, forms, counts, "documents_files")
                            break
                        data = pending + chunk
                        limit = max(0, len(data) - overlap)
                        for match in pattern.finditer(data):
                            if match.start() >= limit:
                                break
                            source = forms[match.group()]
                            counts[source]["documents_files"] = counts[source].get("documents_files", 0) + 1
                        pending = data[limit:]
        except (OSError, DomainError) as exc:
            errors.append({"path": relative, "error": str(exc)})
    return counts, errors


def make_plan(instance, md_list, all_non_md):
    root = instance / "operations"
    with closing(connection(root)) as db:
        known = projects(db)
        registered = registry(db, known)
        candidates = set()
        if md_list:
            for line in md_list.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                path = Path(line)
                if not path.is_absolute() or ".." in path.parts:
                    raise ValueError("each md-list entry must be an absolute path without traversal")
                try:
                    relative = path.relative_to(root).as_posix()
                except ValueError:
                    raise ValueError("an md-list entry is outside this operations root") from None
                if not relative.lower().endswith(".md") or owner_of(relative, known) is None:
                    raise ValueError("an md-list entry is not an active project's own notes .md file")
                candidates.add(relative)
        if all_non_md:
            for project in known.values():
                if not project["active"]:
                    continue
                notes = root / project["base"] / "notes"
                if notes.is_symlink():
                    raise ValueError("a project notes folder is a symbolic link")
                for directory, folders, names in os.walk(notes, followlinks=False):
                    for name in folders[:]:
                        if (Path(directory) / name).is_symlink():
                            folders.remove(name)
                            if not name.lower().endswith(".md"):
                                candidates.add((Path(directory) / name).relative_to(root).as_posix())
                    for name in names:
                        if not name.lower().endswith(".md"):
                            candidates.add((Path(directory) / name).relative_to(root).as_posix())
        moves, conflicts = [], []
        for source in sorted(candidates):
            project_id, tail = owner_of(source, known)
            target = known[project_id]["base"] + "/work/" + tail
            item = {"from": source, "to": target, "project_id": project_id}
            try:
                if source in registered:
                    raise ValueError("source is a registered document")
                current = inspect_entry(root, source)
                if current is None:
                    raise ValueError("source is missing")
                item.update(sha256=current["sha256"], kind=current["kind"])
                if current["kind"] == "symlink":
                    target_from, target_to, rewritten = link_target(instance, current["link"], known)
                    item.update(link_target=current["link"], rewritten_target=rewritten,
                                target_from=target_from, target_to=target_to)
                destination = inspect_entry(root, target)
                if destination is not None:
                    identical = (destination["kind"] == current["kind"] and
                                 (destination["link"] == item["rewritten_target"] if current["kind"] == "symlink"
                                  else destination["sha256"] == current["sha256"]))
                    if not identical:
                        raise ValueError("destination has different bytes or link target")
                item["action"] = "move" if destination is None else "identical"
                moves.append(item)
            except (OSError, DomainError, ValueError) as exc:
                conflicts.append({**item, "reason": str(exc)})
        sources = {item["from"] for item in moves}
        for item in moves[:]:
            if item["kind"] != "symlink":
                continue
            try:
                members = target_members(root, item["target_from"])
                if not members <= sources:
                    raise ValueError("symlink target contains files not included in the move")
                item["target_members"] = sorted(members)
            except (OSError, DomainError, ValueError) as exc:
                moves.remove(item)
                conflicts.append({**item, "reason": str(exc)})
        counts, errors = references(db, root, known, moves + conflicts)
    totals = {table: sum(refs.get(table, 0) for refs in counts.values()) for table in (*TABLES, "documents_files")}
    return {"schema_version": 1, "instance_root": str(instance), "moves": moves, "conflicts": conflicts,
            "references": {"per_path": counts, "per_table": totals, "scan_errors": errors}}


def validate_plan(instance, plan, known):
    if (not isinstance(plan, dict) or plan.get("schema_version") != 1 or plan.get("instance_root") != str(instance)
            or not isinstance(plan.get("moves"), list) or not isinstance(plan.get("conflicts"), list)):
        raise ValueError("invalid plan or wrong instance")
    if plan["conflicts"]:
        raise ValueError("the plan contains conflicts; nothing was moved")
    if plan.get("references", {}).get("scan_errors"):
        raise ValueError("the reference scan was incomplete; nothing was moved")
    seen = set()
    for item in plan["moves"]:
        if not isinstance(item, dict):
            raise ValueError("invalid planned move")
        source, target, project_id, digest = (item.get(key) for key in ("from", "to", "project_id", "sha256"))
        moved_files._path(source)
        moved_files._path(target)
        project = known.get(project_id)
        owner = owner_of(source, known)
        if (source in seen or project is None or owner is None or owner[0] != project_id
                or target != project["base"] + "/work/" + owner[1] or not isinstance(digest, str)
                or not HASH.fullmatch(digest) or item.get("action") not in ("move", "identical")
                or item.get("kind") not in ("file", "symlink")):
            raise ValueError("invalid planned move")
        seen.add(source)
    for item in plan["moves"]:
        if item["kind"] != "symlink":
            continue
        link = item.get("link_target")
        if not isinstance(link, str) or hashlib.sha256(os.fsencode(link)).hexdigest() != item["sha256"]:
            raise ValueError("invalid planned symlink")
        original, target, rewritten = link_target(instance, link, known)
        members = item.get("target_members")
        if (item.get("target_from") != original or item.get("target_to") != target
                or item.get("rewritten_target") != rewritten or not isinstance(members, list) or not members
                or any(not isinstance(member, str) or member not in seen or
                       not (member == original or member.startswith(original + "/")) for member in members)):
            raise ValueError("invalid planned symlink target")


def cleanup(root, source, notes):
    """Remove emptied descendants, never the project's notes/ folder."""
    folder = (root / source).parent
    stop = root / notes
    while folder != stop:
        try:
            with safe_io.parent(folder) as (parent, name):
                private_files.remove_folder(parent, name)
        except OSError:
            break
        folder = folder.parent


def _rename(source, target):
    with safe_io.parent(source) as (source_parent, source_name):
        with safe_io.parent(target, create=True) as (target_parent, target_name):
            private_files.rename_entry_exclusive(source_parent, source_name, target_name, target_folder=target_parent)
            private_files.sync_folder(target_parent)
            private_files.sync_folder(source_parent)


def _move_symlink(root, item):
    source, target = item["from"], item["to"]
    current, destination = inspect_entry(root, source), inspect_entry(root, target)
    if current is None:
        if destination is None or destination["kind"] != "symlink" or destination["link"] != item["rewritten_target"]:
            raise ValueError("source is missing and destination does not match the plan")
        return "resumed"
    if current["kind"] != "symlink" or current["sha256"] != item["sha256"] or current["link"] != item["link_target"]:
        raise ValueError("source symlink changed since planning")
    if destination is None:
        try:
            with safe_io.parent(root / target, create=True) as (parent, name):
                private_files.make_link(item["rewritten_target"], name, folder=parent)
                private_files.sync_folder(parent)
            outcome = "moved"
        except FileExistsError:
            destination = inspect_entry(root, target)
            if destination is None:
                raise ValueError("destination disappeared during the move") from None
            outcome = "identical"
    else:
        outcome = "identical"
    if destination is not None and (destination["kind"] != "symlink" or destination["link"] != item["rewritten_target"]):
        raise ValueError("destination has a different file or symlink")
    with safe_io.parent(root / source) as (parent, name):
        info = private_files.stat_entry(parent, name)
        if not stat.S_ISLNK(info.st_mode) or private_files.read_link(parent, name) != item["link_target"]:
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
    ordered = [item for item in plan["moves"] if item["kind"] == "file"] + [
        item for item in plan["moves"] if item["kind"] == "symlink"]
    for item in ordered:
        source, target, expected = item["from"], item["to"], item["sha256"]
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
                entry = {"from": source, "to": target,
                         "moved_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                         "by": getpass.getuser()}
                moved_files.check_append(root, [entry])
                if item["kind"] == "symlink":
                    if not set(item["target_members"]) <= completed:
                        raise ValueError("symlink target files have not all moved")
                    with safe_io.parent(root / item["target_to"]) as (parent, name):
                        info = private_files.stat_entry(parent, name)
                        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                            raise ValueError("moved symlink target is unavailable")
                    outcome = _move_symlink(root, item)
                else:
                    current = hash_file(root / source)
                    destination = hash_file(root / target)
                    if current is None:
                        if destination != expected:
                            raise ValueError("source is missing and destination does not match the plan")
                        outcome = "resumed"
                    else:
                        if current != expected:
                            raise ValueError("source hash changed since planning")
                        if destination is not None and destination != expected:
                            raise ValueError("destination now has different bytes")
                        if destination is not None:
                            safe_io.unlink(root / source, expected_hash=expected)
                            outcome = "identical"
                        else:
                            try:
                                _rename(root / source, root / target)
                                outcome = "moved"
                            except FileExistsError:
                                # Another process created the destination after the check.
                                if hash_file(root / target) != expected or hash_file(root / source) != expected:
                                    raise ValueError("destination appeared with different bytes") from None
                                safe_io.unlink(root / source, expected_hash=expected)
                                outcome = "identical"
                moved_files.append(root, [entry])
                cleanup(root, source, known[item["project_id"]]["base"] + "/notes")
                report[outcome].append(source)
                completed.add(source)
        except (OSError, DomainError, ValueError, TimeoutError, sqlite3.Error) as exc:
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
        print(json.dumps({"moves": len(plan["moves"]), "conflicts": len(plan["conflicts"]),
                          "references": plan["references"]["per_table"],
                          "reference_scan_errors": len(plan["references"]["scan_errors"])}))
        return 1 if plan["conflicts"] or plan["references"]["scan_errors"] else 0
    if args.md_list or args.all_non_md:
        parser.error("--apply takes its candidates from the plan")
    report = apply_plan(args.instance_root, json.loads(args.apply.read_text(encoding="utf-8")))
    print(json.dumps(report))
    return 1 if report["conflicts"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, DomainError, sqlite3.Error) as exc:
        print(f"move_to_work: {exc}", file=sys.stderr)
        sys.exit(1)
