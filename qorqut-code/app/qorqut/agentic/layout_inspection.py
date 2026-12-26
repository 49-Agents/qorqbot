"""Read-only evidence of an installed layout and its mapping to the current one. A legacy layout (inventory schema 1) keeps
every package at ``packages/<id>``; ``legacy_destination`` says where a file of it belongs now."""
from copy import deepcopy
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import time
from types import SimpleNamespace

from qorqut import native_paths
from qorqut.posix_files import immutable_database_uri
from qorqut_agentic.catalog import load_catalog
from qorqut_agentic.errors import AgenticError
from qorqut_agentic.files import FileEntry
from qorqut_agentic.layout import AREAS
from qorqut_agentic.store import _verify_layout
from qorqut_agentic.util import dump_yaml, load_yaml
from qorqut_system import private_files, programs

from .inventory import is_preferences
from .support import (MAX_FILE_BYTES, ImportFailure, crosses_link, digest, identifier, open_path, read_chunks, read_output,
                      relative, signature)

MAX_AREA_BYTES = 96 * 1024 * 1024
MAX_DATABASE_BYTES = 1024 * 1024 * 1024
# What Git leaves in its directory while an operation is unfinished.
GIT_OPERATIONS = (
    "index.lock", "HEAD.lock", "packed-refs.lock", "config.lock", "shallow.lock", "ORIG_HEAD.lock", "FETCH_HEAD.lock", "MERGE_HEAD",
    "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "rebase-merge", "rebase-apply", "sequencer", "BISECT_LOG")
_ROWS = 10000
# (tables that must exist, conflict code, query); each row found is one conflict with the query's columns.
_UNFINISHED = (
    ({"pending_changes"}, "unfinished_authoring", "SELECT change_id FROM pending_changes ORDER BY change_id"),
    ({"pending_files"}, "unfinished_authoring_files", "SELECT DISTINCT change_id FROM pending_files ORDER BY change_id"),
    ({"overseer_publications"}, "unfinished_publication",
     "SELECT change_id,operation_id,stage FROM overseer_publications "
     "WHERE stage NOT IN ('prepared','merged','complete','superseded') ORDER BY operation_id"),
    ({"delta_applications"}, "unsettled_merged_application",
     """SELECT substr(id,1,256) AS application_id, substr(delta_id,1,256) AS delta_id, substr(phase,1,256) AS phase,
               merge IS NOT NULL AS merge_recorded,
               CASE WHEN json_valid(checks) THEN substr(json_extract(checks,'$.state'),1,256) END AS check_state,
               CASE WHEN json_valid(checks) THEN substr(json_extract(checks,'$.phase'),1,256) END AS check_phase,
               json_valid(checks) AS checks_valid
        FROM delta_applications WHERE phase!='complete' AND (phase='merged' OR merge IS NOT NULL) ORDER BY id"""),
    ({"invocations"}, "in_flight_invocation",
     "SELECT invocation_id,status,runner FROM invocations WHERE status='in_flight' ORDER BY invocation_id"),
    ({"run_attempts", "invocations"}, "unresolved_verification",
     """SELECT a.run_id,a.step_id,a.operation_id,a.invocation_id,a.status AS attempt_status,i.status AS receipt_status
        FROM run_attempts a LEFT JOIN invocations i ON i.invocation_id=a.invocation_id
        WHERE a.status='verifying' ORDER BY a.run_id,a.operation_id"""))
# SQLite judges the saved results, so that a large valid one is never loaded.
_OPERATIONS = """SELECT operation_id, json_valid(result) AS valid,
    CASE WHEN json_valid(result) AND json_type(result)='object' AND json_type(result,'$._state')='text'
         THEN substr(json_extract(result,'$._state'),1,256) END AS state
    FROM overseer_operations ORDER BY operation_id"""


def unfinished_work(connection):
    """A conflict for each unfinished receipt or reservation in the runtime database; a run's own state is none."""
    connection.row_factory = sqlite3.Row
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conflicts = []

    def bounded(query):
        rows = connection.execute(f"{query} LIMIT {_ROWS + 1}").fetchall()
        if len(rows) > _ROWS:
            conflicts.append({"code": "runtime_evidence_limit"})
        return map(dict, rows[:_ROWS])

    for required, code, query in _UNFINISHED:
        if required <= tables:
            conflicts.extend({"code": code, **row} for row in bounded(query))
    if "overseer_operations" in tables:
        for row in bounded(_OPERATIONS):
            if not row.pop("valid"):
                conflicts.append({"code": "malformed_operation", "operation_id": row["operation_id"]})
            elif row["state"] in ("check_running", "candidate_reserved"):
                conflicts.append({"code": "unfinished_check", **row})
    return conflicts


def container_of(path):
    """The package folder of a file in the current layout."""
    return "user-preferences" if path.startswith("user-preferences/") else "/".join(path.split("/")[:2])


def _package_of(path):
    return container_of(path).rsplit("/", 1)[-1]


def legacy_destination(package_id, path):
    identifier(package_id)
    relative(path)
    area = "plugins/"
    if package_id == "imported-roles":
        if path.startswith("native/skills/learning-application/"):
            area, package_id = "overseer/", "overseer-role-skills"
        elif path.startswith("native/skills/"):
            area, package_id = "operations/", "imported-role-skills"
        else:
            area = "roles/"
    elif package_id == "overseer":
        area = "overseer/"
    elif package_id == "user-preferences":
        area = ""
    elif package_id in ("agentic-management", "imported-host-builtins", "imported-host-builtins-templates",
                        "runtime-instructions", "tool-instructions"):
        area = "operations/"
    return f"{area}{package_id}/{path}"


def _read_unchanged(parent, name, info, limit):
    """The bytes and mode of the regular file that ``info`` describes."""
    stream = private_files.open_read(parent, name)
    try:
        before = private_files.stat_folder(stream)
        if not stat.S_ISREG(before.st_mode) or (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino):
            raise OSError("file changed during inspection")
        body = b"".join(read_chunks(stream, limit, OSError("file exceeds inspection bound")))
        after = private_files.stat_folder(stream)
        if len(body) != before.st_size or (signature(after), after.st_mode) != (signature(before), before.st_mode):
            raise OSError("file changed during inspection")
        return body, private_files.mode_of(before, mask=0o7777)
    finally:
        os.close(stream)


def read_legacy_tree(root, area="packages", *, metadata=None):
    """``(files, conflicts)`` of one authored area; every file that cannot be taken in is a conflict.

    ``metadata``, when given, receives ``{sha256, bytes, mode}`` by path."""
    root, files, conflicts = Path(root), {}, []
    if not root.is_absolute() or ".." in root.parts:
        return files, [{"code": "unsafe_root", "path": str(root)}]
    total = seen = 0

    def walk(folder, prefix):
        nonlocal total, seen
        names = []
        for name in private_files.walk_entries(folder):
            seen += 1
            if seen > 100000:
                conflicts.append({"code": "file_count_limit_exceeded", "path": prefix})
                return
            names.append(name)
        for name in sorted(names):
            path = f"{prefix}/{name}"
            try:
                if relative(path).count("/") >= 64:
                    conflicts.append({"code": "path_depth_limit_exceeded", "path": path})
                    continue
                info = private_files.stat_entry(folder, name)
                if stat.S_ISDIR(info.st_mode):
                    child = private_files.open_child_folder(folder, name)
                    try:
                        walk(child, path)
                    finally:
                        child.close()
                elif not stat.S_ISREG(info.st_mode):
                    conflicts.append({"code": "unsafe_authored_file", "path": path})
                elif info.st_size > (limit := min(MAX_FILE_BYTES, MAX_AREA_BYTES - total)):
                    conflicts.append({"code": "file_limit_exceeded", "path": path})
                else:
                    files[path], mode = _read_unchanged(folder, name, info, limit)
                    total += len(files[path])
                    if metadata is not None:
                        metadata[path] = {"sha256": digest(files[path]), "bytes": len(files[path]), "mode": mode}
            except (OSError, ImportFailure) as exc:
                conflicts.append({"code": "unsafe_authored_file", "path": path, "reason": type(exc).__name__})

    try:
        if area not in ("packages", *AREAS):
            raise OSError("invalid authored area")
        with open_path(root, (area,)) as folder:
            walk(folder, area)
    except OSError as exc:
        return files, [*conflicts, {"code": "unsafe_or_missing_area", "path": area, "reason": type(exc).__name__}]
    return files, conflicts


def inspect_runtime(state_dir, root, instance_id):
    """Inspect the stopped host's runtime database through one descriptor, without a sidecar file or a checkpoint."""
    result = {"inspected": False, "schema_version": None, "migration_required": None, "database_fingerprint": None, "conflicts": []}
    conflicts, state_dir = result["conflicts"], Path(state_dir)
    if not state_dir.is_absolute() or ".." in state_dir.parts:
        conflicts.append({"code": "unsafe_state_path", "path": str(state_dir)})
        return result
    try:
        with open_path(state_dir) as folder:
            def states():
                found = {}
                for name in ("state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm"):
                    try:
                        info = private_files.stat_entry(folder, name)
                    except FileNotFoundError:
                        found[name] = None
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        raise OSError("runtime path is not a regular file")
                    found[name] = signature(info)
                return found

            before = states()
            if before["state.sqlite3"] is None:
                raise OSError("runtime database missing")
            if before["state.sqlite3-wal"] and before["state.sqlite3-wal"][2]:
                conflicts.append({
                    "code": "runtime_wal_present", "path": "state.sqlite3-wal",
                    "instruction": "Complete normal offline shutdown, checkpoint or recovery outside preparation before replanning."})
                return result
            database = private_files.open_read(folder, "state.sqlite3")
            try:
                if signature(os.fstat(database)) != before["state.sqlite3"]:
                    raise OSError("runtime database changed before inspection")
                size = before["state.sqlite3"][2]
                if size > MAX_DATABASE_BYTES:
                    conflicts.append({"code": "runtime_database_limit_exceeded"})
                    return result
                hasher, read = hashlib.sha256(), 0
                for chunk in read_chunks(database, MAX_DATABASE_BYTES, OSError("runtime database exceeded inspection bound")):
                    hasher.update(chunk)
                    read += len(chunk)
                if read != size:
                    raise OSError("runtime database changed during hashing")
                result["database_fingerprint"] = {"sha256": hasher.hexdigest(), "bytes": size}
                connection = sqlite3.connect(immutable_database_uri(database), uri=True)
                try:
                    _inspect_database(connection, result, root, instance_id)
                finally:
                    connection.close()
                if states() != before or signature(os.fstat(database)) != before["state.sqlite3"]:
                    result["inspected"] = False
                    conflicts.append({"code": "runtime_changed_during_inspection"})
            finally:
                os.close(database)
    except (OSError, sqlite3.Error, ValueError) as exc:
        result["inspected"] = False
        conflicts.append({"code": "runtime_inspection_failed", "reason": str(exc)})
    return result


def _inspect_database(connection, result, root, instance_id):
    connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16 * 1024 * 1024)
    conflicts, meta = result["conflicts"], dict(connection.execute("SELECT key,value FROM meta"))
    version = result["schema_version"] = meta.get("schema_version")
    if version not in ("1", "2", "3"):
        conflicts.append({"code": "unsupported_runtime_schema", "schema_version": version})
    else:
        try:
            _verify_layout(connection, version)
        except AgenticError:
            conflicts.append({"code": "invalid_runtime_schema"})
    if (meta.get("root_path"), meta.get("instance_id")) != (str(root), instance_id):
        conflicts.append({"code": "runtime_identity_mismatch"})
    if not meta.get("initialized_at"):
        conflicts.append({"code": "invalid_runtime_metadata"})
    result["migration_required"] = version in ("1", "2")
    conflicts.extend(unfinished_work(connection))
    result["inspected"] = True


def transform_legacy(files):
    """Map the installed files of the legacy layout to the current one, changing only what names a moved path or entry.

    ``path_map`` lists the new paths of an old one: a package that is divided gives its manifest to every part."""
    conflicts, outputs, path_map, ref_map, rewrites, manifests = [], {}, {}, {}, [], {}
    resources = {}  # Legacy path -> (package, path in the package).
    for path in files:
        parts = path.split("/", 2)
        if len(parts) < 3 or parts[0] != "packages":
            conflicts.append({"code": "unclassifiable_resource", "path": path})
        else:
            resources[path] = parts[1], parts[2]
    for package in sorted({package for package, _ in resources.values()}):
        path = f"packages/{package}/agentic.yaml"
        try:
            identifier(package)
            if path not in files:
                conflicts.append({"code": "missing_manifest", "path": path})
                continue
            manifest = load_yaml(files[path].decode("utf-8"))
            if not isinstance(manifest, dict) or manifest.get("id") != package or not isinstance(manifest.get("entries"), list):
                raise ValueError("manifest ID or entries invalid")
            if package == "user-preferences" and not is_preferences(manifest["entries"]):
                raise ValueError("malformed preferences singleton")
            seen = set()
            for entry in manifest["entries"]:
                if not isinstance(entry, dict):
                    raise ValueError("invalid entry")
                entry_id, source = identifier(entry.get("id")), relative(entry.get("path"))
                if entry_id in seen:
                    raise ValueError("duplicate entry ID")
                seen.add(entry_id)
                ref_map[f"{package}/{entry_id}"] = f"{_package_of(legacy_destination(package, source))}/{entry_id}"
                if f"packages/{package}/{source}" not in files:
                    conflicts.append({"code": "missing_installed_entry", "path": f"packages/{package}/{source}"})
            manifests[package] = manifest
        except (ValueError, TypeError) as exc:
            conflicts.append({"code": "malformed_manifest", "path": path, "reason": str(exc)})

    def put(old, new, body):
        if body != files[old]:
            rewrites.append({"old_path": old, "new_path": new, "old_sha256": digest(files[old]), "new_sha256": digest(body)})
        if new in outputs:
            conflicts.append({"code": "destination_conflict", "path": new, "source": old})
            return
        outputs[new] = body
        path_map.setdefault(old, []).append(new)

    def moved_role(body):
        role = load_yaml(body.decode("utf-8"))
        if not isinstance(role, dict) or not isinstance(role.get("brief"), str) or not isinstance(role.get("skills", []), list):
            raise ValueError("malformed native role manifest")
        for holder, field in ((role, "brief"), *((skill, "path") for skill in role.get("skills", []))):
            if not isinstance(holder, dict):
                raise ValueError("malformed native role skill")
            source = "native/" + relative(holder.get(field))
            if "packages/imported-roles/" + source not in files:
                conflicts.append({"code": "missing_installed_asset", "path": "packages/imported-roles/" + source})
            holder[field] = legacy_destination("imported-roles", source)
        return dump_yaml(role).encode("utf-8")

    for path, (package, name) in sorted(resources.items()):
        if package not in manifests:
            conflicts.append({"code": "unmappable_resource", "path": path})
        elif name != "agentic.yaml":
            try:
                target, body = legacy_destination(package, name), files[path]
                if package == "imported-roles" and name.startswith("native/roles/") and name.endswith("/role.yaml"):
                    body = moved_role(body)
                put(path, target, body)
            except (ValueError, TypeError) as exc:
                conflicts.append({"code": "unmappable_resource", "path": path, "reason": str(exc)})
    for package, original in sorted(manifests.items()):
        path, grouped = f"packages/{package}/agentic.yaml", {}
        for entry in original["entries"]:
            try:
                container, entry = container_of(legacy_destination(package, entry["path"])), deepcopy(entry)
                if "requires" in entry:
                    entry["requires"] = [ref_map.get(ref, ref) for ref in entry["requires"]]
                grouped.setdefault(container, []).append(entry)
            except (KeyError, TypeError, ValueError) as exc:
                conflicts.append({"code": "unmappable_entry", "path": path, "reason": str(exc)})
        if package == "imported-roles":
            for container in map(container_of, outputs):
                if container in ("roles/imported-roles", "operations/imported-role-skills", "overseer/overseer-role-skills"):
                    grouped.setdefault(container, [])
        for container, entries in sorted(grouped.items()) or [(container_of(legacy_destination(package, "agentic.yaml")), [])]:
            manifest = {**original, "id": container.rsplit("/", 1)[-1], "entries": entries}
            put(path, container + "/agentic.yaml", files[path] if manifest == original else dump_yaml(manifest).encode("utf-8"))
    containers = {}
    for path in sorted(outputs):
        container, _, name = path.rpartition("/")
        if name == "agentic.yaml":
            package_id = container.rsplit("/", 1)[-1]
            if containers.get(package_id, container) != container:
                conflicts.append({"code": "duplicate_package_id", "package_id": package_id, "paths": [containers[package_id], container]})
            containers[package_id] = container
    return {"files": outputs, "path_map": path_map, "ref_map": ref_map, "rewrites": rewrites, "conflicts": conflicts}


def _check_repository(root, conflicts):
    if not root.is_absolute() or crosses_link(root):
        raise OSError("unsafe repository root")
    folder = root / ".git"
    if folder.is_symlink() or not folder.is_dir():
        raise OSError("repository .git must be a real directory")
    for name in GIT_OPERATIONS:
        if os.path.lexists(folder / name):
            conflicts.append({"code": "unfinished_git_operation", "path": ".git/" + name})
    if (folder / "refs").is_symlink():
        raise OSError("Git refs directory is a symlink")

    def inaccessible(_error):
        raise OSError("Cannot inspect Git refs")

    for parent, folders, files in os.walk(folder / "refs", onerror=inaccessible):
        if any((Path(parent) / name).is_symlink() for name in folders):
            raise OSError("Git refs contains a symlink")
        for path in (Path(parent) / name for name in files):
            if not stat.S_ISREG(private_files.stat_folder(path).st_mode):
                raise OSError("Git ref is not a regular file")
            if path.name.endswith(".lock"):
                conflicts.append({"code": "unfinished_git_operation", "path": str(path.relative_to(root))})


def _git_runner(root):
    """``run(arguments, allow_missing=False)`` gives stdout; ``allow_missing`` accepts exit status 1."""
    environment = native_paths.environment({
        "PATH": programs.system_path(), "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0",
        "GIT_ATTR_NOSYSTEM": "1", "LC_ALL": "C"})
    command = [native_paths.executable("git"), "--no-optional-locks"]
    for setting in ("core.hooksPath=/dev/null", "core.fsmonitor=false", "core.untrackedCache=false", "gc.auto=0",
                    "maintenance.auto=false"):
        command += ["-c", setting]
    command += ["-C", str(root)]

    def run(arguments, *, allow_missing=False):
        deadline = time.monotonic() + 30
        process = subprocess.Popen([*command, *arguments], env=environment, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            output = read_output(process, deadline, OSError("Git inspection timed out"),
                                 OSError("Git inspection output exceeds limit"))
            status = process.wait(timeout=max(0.01, deadline - time.monotonic()))
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
        if status != 0 and not (allow_missing and status == 1):
            raise OSError("Git inspection failed")
        return output

    return run


def inspect_git(root, *, entire_worktree=False):
    """HEAD, index and changed files, without refreshing the index.

    ``entire_worktree`` adds ``branch`` and reports changes outside the authored areas too."""
    from .layout_preflight import check

    root = Path(root)
    result = {"head": None, "index_sha256": None, "index_entries": [], "dirty": [], "conflicts": []}
    conflicts = result["conflicts"]
    try:
        _check_repository(root, conflicts)
        if conflicts:
            return result
        index = private_files.open_read(root / ".git", "index", nonblock=True)
        try:
            before = os.fstat(index)
            if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_AREA_BYTES:
                raise OSError("unsafe or oversized Git index")
            hasher = hashlib.sha256()
            for chunk in read_chunks(index, MAX_AREA_BYTES, OSError("oversized Git index")):
                hasher.update(chunk)
            result["index_sha256"] = hasher.hexdigest()
            run = _git_runner(root)

            def position():
                found = {"head": run(["rev-parse", "--verify", "HEAD"]).decode("ascii").strip()}
                if entire_worktree:
                    found["branch"] = run(["symbolic-ref", "-q", "--no-recurse", "HEAD"], allow_missing=True).decode("utf-8").strip() or None
                return found

            def listed(*arguments):
                return [item.decode("utf-8") for item in run(list(arguments)).split(b"\0") if item]

            conflicts.extend(check(root, run))
            if conflicts:
                return result
            start = position()
            result.update(start)
            authored = ("--", "packages", *AREAS)
            result["index_entries"] = listed("ls-files", "--stage", "-z", *authored)
            result["dirty"] = listed("status", "--porcelain=v1", "-z", "--untracked-files=all", *(() if entire_worktree else authored))
            if position() != start:
                conflicts.append({"code": "git_changed_during_inspection"})
            if (signature(os.fstat(index)) != signature(before)
                    or private_files.stat_folder(root / ".git" / "index").st_ino != before.st_ino):
                conflicts.append({"code": "git_changed_during_inspection"})
        finally:
            os.close(index)
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        conflicts.append({"code": "git_inspection_failed", "reason": str(exc)})
    return result


def retained_layout_inventory(inventory, mapping):
    """The inventory without the retired ``learning-work`` entry, when neither its file nor its ref is installed."""
    ref = "imported-host-builtins/learning-work"
    names = {f"native/app/{host}/agentic/assets/learning-work.md" for host in ("bazarlyk", "qorqut")}
    paths = {"packages/imported-host-builtins/" + name for name in names}
    if ref in mapping["ref_map"] or paths.intersection(mapping["path_map"]):
        return inventory
    result = deepcopy(inventory)
    for package in result.get("packages", []):
        if package["id"] == "imported-host-builtins":
            package["entries"] = [entry for entry in package["entries"]
                                  if entry["id"] != "learning-work" or entry["path"] not in names]
            for name in names:
                package["files"].pop(name, None)
    result["assets"] = [asset for asset in result["assets"] if asset["destination"] not in paths]
    for binding in result["bindings"]:
        binding["entry_refs"] = [item for item in binding["entry_refs"] if item != ref]
        if "skills" in binding:
            binding["skills"] = [skill for skill in binding["skills"] if skill["canonical_entry"] != ref]
    result["coverage"]["asset_count"] = len(result["assets"])
    return result


def transform_inventory(inventory, mapping):
    """``(inventory, conflicts)``: the schema 1 inventory with the current destinations and its supplier records unchanged."""
    inventory = retained_layout_inventory(inventory, mapping)
    result, conflicts, packages, refs = deepcopy(inventory), [], {}, mapping["ref_map"]

    def known(ref, code):
        if ref not in refs:
            conflicts.append({"code": code, "ref": ref})
        return refs.get(ref, ref)

    def group(original, path):
        container = container_of(legacy_destination(original["id"], path))
        new_id = container.rsplit("/", 1)[-1]
        if new_id not in packages:
            packages[new_id] = original["id"], {**deepcopy({**original, "entries": [], "files": {}}), "id": new_id, "path": container}
        owner, package = packages[new_id]
        if (owner, package["path"]) != (original["id"], container):
            raise ValueError("duplicate package ID " + new_id)
        return package

    try:
        if result.get("schema_version") != 1:
            raise ValueError("expected legacy inventory schema 1")
        for original in inventory["packages"]:
            for path, item in original["files"].items():
                group(original, path)["files"][path] = deepcopy(item)
            for entry in original["entries"]:
                moved = deepcopy(entry)
                if "requires" in entry:
                    moved["requires"] = [refs.get(ref, ref) for ref in entry["requires"]]
                known(f"{original['id']}/{entry['id']}", "missing_inventory_entry")
                group(original, entry["path"])["entries"].append(moved)
            if not original["files"] and not original["entries"]:
                group(original, "agentic.yaml")
        result["packages"] = [package for _, (_, package) in sorted(packages.items())]
        for asset in result["assets"]:
            prefix = f"packages/{asset['package_id']}/"
            if not asset["destination"].startswith(prefix):
                raise ValueError("asset destination does not match package")
            asset["destination"] = legacy_destination(asset["package_id"], asset["destination"][len(prefix):])
            asset["package_id"] = _package_of(asset["destination"])
            if not all(isinstance(binding, dict) for binding in asset.get("native_bindings", [])):
                raise ValueError("invalid native binding")
        for binding in result["bindings"]:
            code = "missing_inventory_binding_ref"
            binding["entry_refs"] = [known(ref, code) for ref in binding["entry_refs"]]
            for skill in binding.get("skills", []):
                skill["canonical_entry"] = known(skill["canonical_entry"], code)
            if binding["package_id"] == "imported-roles" and binding["kind"] != "role":
                owners = {ref.split("/")[0] for ref in binding["entry_refs"]}
                if len(owners) == 1:
                    binding["package_id"] = owners.pop()
                else:
                    conflicts.append({"code": "ambiguous_binding_package", "native_id": binding["native_id"]})
        result["schema_version"] = 2
        result["coverage"]["package_count"] = len(result["packages"])
    except (KeyError, TypeError, ValueError) as exc:
        conflicts.append({"code": "invalid_legacy_inventory", "reason": str(exc)})
    return result, conflicts


def load_memory_catalog(files):
    """The catalogue of ``{path: bytes}``, read without a scan of any folder."""
    entries = {path: FileEntry(digest(body), len(body)) for path, body in files.items()}
    return load_catalog(SimpleNamespace(prefix=None, special={}, legacy_nonempty=False, files=entries, read=files.__getitem__))


def validate_catalog(files, *, required_refs=None):
    return catalog_issues(load_memory_catalog(files), files, required_refs=required_refs)


def catalog_issues(catalogue, files, *, required_refs=None):
    """The catalogue's errors and those of ``required_refs``: ``{ref: (kind, path below the root or None for any)}``."""
    issues = [issue.to_dict() for issue in catalogue.issues if issue.severity == "error"]

    def report(code, ref, path, message):
        issues.append({"code": code, "severity": "error", "entry_ref": ref, "path": path, "message": message})

    for ref, (kind, path) in (required_refs or {}).items():
        entry = catalogue.entries.get(ref)
        if entry is None or entry.kind != kind or path not in (None, entry.root_path):
            report("missing_canonical_entry", ref, path, "Required canonical entry is missing or invalid")
        elif ref == "user-preferences/preferences":
            try:
                empty = not files[entry.root_path].decode("utf-8").strip()
            except (KeyError, UnicodeError):
                continue  # The catalogue itself reports missing or invalid content.
            if empty:
                report("empty_canonical_preferences", ref, entry.root_path, "Canonical preferences must not be empty")
    return issues
